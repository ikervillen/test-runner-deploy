"""Autonomous lane workers. Neither worker opens the other lane's mutable stores."""

import argparse
import json
import os
import signal
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import portalocker

from .ar_storage import ar_document_pin, ar_reference_controls, ar_silver_pin
from .catalog_storage import historical_mp9
from .common import LIVE_SLOT_FAMILIES, IntegrityError, canonical, digest, now
from .config import load_config
from .contracts import CONTRACTS
from .exchange_storage import compact_bronze, compact_silver
from .live_epoch import BOOTSTRAP, epoch
from .pipeline_archive import Archive
from .pipeline_archive_queue import ArchiveQueue
from .pipeline_coverage import SCAN_KEY, journal_rows
from .pipeline_handoff import BronzeHandoff
from .pipeline_intake import Intake, discover_lanes
from .pipeline_lots import maintain_lots
from .pipeline_policy import LANES, STORES, IndependentPipelines
from .pipeline_publications import SilverSnapshot, publish_coverage, publish_family
from .pipeline_retirement_queue import RetirementQueue
from .pipeline_view import ArchiveSnapshot
from .reviews import pending_families
from .runtime import atomic_json
from .sources import SILVER_EXPORTS
from .workers import PHASES, run_phase

# Reserve one overdue source batch after three ordinary dispatches.
_LIVE_BACKLOG_CREDIT = 3
_LIVE_BACKLOG_SETTING = "live_dispatch_backlog_v1"
_LIVE_FIRST = (*LIVE_SLOT_FAMILIES, "LISTA_AR")

# Exact contract registry of fea4e490, before the additive MIA catalog change.
_PRE_MIA_CONTRACTS = "c11c125685a7c2f6e21701d458461d19050dfe96562f15568002fa87b67992e2"


class _LiveBacklog:
    def __init__(self, intake):
        self.intake = intake
        stored = json.loads(intake.setting(_LIVE_BACKLOG_SETTING) or "{}")
        self.credit = stored.get("credit", 0)
        self.served = stored.get("served", [])
        self.active = None

    def choose(self, candidates):
        if self.active or self.credit < _LIVE_BACKLOG_CREDIT or not candidates:
            return None
        order = {family: position for position, family in enumerate(self.served)}
        return min(
            candidates,
            key=lambda cfg: (order.get(cfg.family, -1), cfg.processing_window[0], cfg.family),
        )

    def dispatched(self, config, *, reserved):
        if not config.intake_ids:
            return
        if reserved:
            self.active = config.family
            self.credit = 0
            self.served = [family for family in self.served if family != config.family]
            self.served.append(config.family)
        elif self.credit < _LIVE_BACKLOG_CREDIT:
            self.credit += 1
        else:
            return
        self.intake.set(
            _LIVE_BACKLOG_SETTING, canonical({"credit": self.credit, "served": self.served})
        )

    def completed(self, family):
        if self.active == family:
            self.active = None


def prospective(lanes, policy, t0):
    bootstrap, operational = {}, []
    for item in (*lanes["live"], *lanes["history"]):
        if item.family in BOOTSTRAP:
            key = (item.origin, item.family)
            previous = bootstrap.get(key)
            if previous is None or (item.producer_time or "", item.path.name) > (
                previous.producer_time or "",
                previous.path.name,
            ):
                bootstrap[key] = item
        elif item.producer_time and "T" in item.producer_time and item.clock >= t0:
            operational.append(item)
    window = policy.source_window(max(c.clock for c in operational)) if operational else None
    context = [replace(c, producer_time=None) for c in bootstrap.values()]
    return context, {"live": operational, "history": []}, window


class PipelineWorker:
    def __init__(self, pipelines, lane, source, *, stop=None):
        self.pipelines, self.lane = pipelines, lane
        self.storage, self.policy = pipelines.lane(lane), pipelines.policy
        self.parallel = getattr(self.policy, f"{lane}_workers")
        self.t0 = epoch() if lane == "live" else None
        self.history_enabled = os.environ.get("FENIX_HISTORY_ENABLED") != "0"
        self.source = replace(
            source,
            bronze_root=self.storage.bronze,
            silver_root=self.storage.silver,
            control_root=self.storage.control,
            association_decisions=(
                self.storage.control / source.association_decisions.relative_to(source.control_root)
                if source.association_decisions
                else None
            ),
            runtime_root=self.storage.checkpoint / "units",
            intake_path=self.storage.checkpoint / "intake.sqlite",
            intake_ids=(),
            max_parallel_workers=self.parallel,
            arrow_threads=self.policy.arrow_threads,
            change_data_feed=True,
            pipeline_lane=lane,
            read_batch_rows=self.policy.read_batch_rows,
            read_max_rows=self.policy.read_max_rows,
            archive_root=None,
            archive_manifest=None,
            stable_wait_seconds=self.policy.stable_wait_seconds,
            capture_attempts=self.policy.capture_attempts,
            max_file_bytes=self.policy.max_file_bytes,
            reviews_only=False,
            publication_root=self.storage.exchange,
            retirement_job=None,
            history_exchange=pipelines.history.exchange if lane == "live" and not self.t0 else None,
            history_silver=pipelines.history.silver if lane == "live" and not self.t0 else None,
        )
        self.source.validate()
        self.stop = stop if stop is not None else threading.Event()
        self.marker = self.storage.checkpoint / "identity.json"
        self.identity = self.resolve_identity()
        self.status_path = self.storage.checkpoint / "worker.json"
        self.status = {"lane": lane, "identity": self.identity, "phase": "STARTING"}
        self.guard = threading.Lock()
        self.archive_context = {}
        self.discovery_cache = {}
        self.ar_discovery = None
        self.ar_result = (None, None)
        self.exchange_maintenance = {}
        self.lot_maintenance = {}
        self.maintenance_phase = 0

    def resolve_identity(self):
        context = [
            self.pipelines.identity(self.lane),
            self.source.plant,
            [(origin, str(folder)) for origin, folder in self.source.sources],
        ]
        frontier = [self.t0.isoformat()] if self.t0 else []
        contracts = {family: c.name for family, c in CONTRACTS.items()}
        current = digest([*context, contracts, *frontier])
        if not self.marker.exists():
            return current
        previous = json.loads(self.marker.read_text())
        if previous == {"lane": self.lane, "identity": current}:
            return current
        added = contracts.pop("SIP_MP9_DEFECTO_MIA", None)
        if self.lane == "live" and self.t0 and added == "sip_mp9_defecto_mia_aiala_v1":
            # Recompute the old hash with today's storage, plant, sources and T0.
            if digest(contracts) == _PRE_MIA_CONTRACTS:
                legacy = digest([*context, contracts, *frontier])
                if previous == {"lane": self.lane, "identity": legacy}:
                    return legacy
        raise IntegrityError("Lane storage identity differs from the worker")

    def prepare(self):
        if self.marker.exists():
            if self.resolve_identity() != self.identity:
                raise IntegrityError("Lane storage identity differs from the worker")
        else:
            for name in (store for store in STORES if store != "gold"):
                path = getattr(self.storage, name)
                if path.exists() and any(path.iterdir()):
                    raise IntegrityError("Cannot implicitly adopt a nonempty lane store")
            for name in (store for store in STORES if store != "gold"):
                getattr(self.storage, name).mkdir(parents=True, exist_ok=True)
            atomic_json(self.marker, {"lane": self.lane, "identity": self.identity})
        self.source.runtime_root.mkdir(parents=True, exist_ok=True)

    def update(self, **values):
        with self.guard:
            self.status.update(values, time=now())
            atomic_json(self.status_path, self.status)

    def event(self, value):
        value = {"lane": self.lane, "time": now(), **value}
        path = self.storage.checkpoint / "events"
        path.mkdir(exist_ok=True)
        with (path / (value["time"][:10] + ".jsonl")).open("a", encoding="utf-8") as stream:
            stream.write(canonical(value) + "\n")
            stream.flush()
        print(canonical(value), flush=True)

    def capture(self, intake, *, active_ids=()):
        recovered = intake.recover_captures(
            self.source, limit=getattr(self.policy, f"{self.lane}_batch_files")
        )
        if recovered:
            self.event({"event": "BRONZE_CAPTURE_RECOVERED", "captures": recovered})
        self.update(phase="DISCOVERING")
        began_discovery = time.monotonic()
        lanes, window, failures = discover_lanes(
            self.source.sources, self.policy, cache=self.discovery_cache
        )
        bootstrap = []
        if self.t0:
            bootstrap, lanes, window = prospective(lanes, self.policy, self.t0)
        discovery_seconds = round(time.monotonic() - began_discovery, 3)
        stamp = datetime.now(UTC)
        intake.set("lot_policy", canonical(asdict(self.policy)))
        if self.t0:
            floor = self.t0.isoformat()
            existing_floor = intake.setting("initial_frontier")
            if existing_floor is None:
                intake.set("initial_frontier", floor)
            elif existing_floor != floor:
                raise IntegrityError("Live frontier differs from its configured T0")
        frontier = intake.lots.frontier(self.pipelines, window)
        intake.lots.advance(
            self.pipelines, stamp, active_ids=active_ids, archive_enabled=self.history_enabled
        )
        earlier = lanes["history"]
        if self.lane == "live":
            # Older daily snapshots are backfill. Preserve live ownership of timed
            # lots that were still pending when a newer Fenix block arrived.
            earlier = [c for c in earlier if c.producer_time and "T" in c.producer_time]
        candidates = intake.lots.owned_candidates(
            [*lanes["live"], *earlier], self.policy, window, frontier
        )
        candidates.extend(bootstrap)
        if self.lane == "live":
            intake.lots.publish(self.storage)
        for failure in failures:
            intake.failure(failure["path"], failure["error"])
            self.event({"event": "DISCOVERY_FAILED", **failure})
        bounds = (window.start.isoformat(), window.end.isoformat()) if window else None
        self.update(phase="CAPTURING", source_window=bounds)
        self.event(
            {
                "event": "BRONZE_CAPTURE_STARTED",
                "candidates": len(candidates),
                "discovery_seconds": discovery_seconds,
            }
        )
        if self.lane == "history":
            try:
                handoff = BronzeHandoff(intake, self.pipelines.live).turn(
                    self.source, self.policy, window=window
                )
                self.event({"event": "BRONZE_HANDOFF", **handoff})
            except Exception as exc:
                self.event({"event": "BRONZE_HANDOFF_FAILED", "error": str(exc)})
            requests = intake.lots.refresh_reviews(self.pipelines, stamp)
            review_candidates = [
                item
                for item in [*lanes["live"], *lanes["history"]]
                if item.producer_time
                and "T" in item.producer_time
                and any(
                    item.origin == r["origin"]
                    and r["start"] <= item.producer_time < r["end"]
                    and not any(
                        u["source_path"] == str(item.path) and u["state"] == "HANDLED"
                        for u in r["inputs"]
                    )
                    for r in requests
                )
            ]
            review_capture = intake.capture_turn(self.source, self.policy, review_candidates)
            budget = max(0, self.policy.history_batch_files - review_capture["captured"])
            mp9 = [item for item in candidates if item.family == "MP9_CAMBIO_MODELO"]
            priority = None
            turn_seconds = self.policy.history_turn_seconds
            if mp9 and budget > 1:
                # Reserve a bounded turn for reference corrections, independent of backlog order.
                quota = budget // 2
                priority = intake.capture_turn(
                    self.source,
                    replace(
                        self.policy,
                        history_batch_files=quota,
                        history_turn_seconds=turn_seconds / 2,
                    ),
                    mp9,
                    cursor_key="mp9_history_cursor",
                )
                candidates = [item for item in candidates if item.family != "MP9_CAMBIO_MODELO"]
                budget -= quota
                turn_seconds /= 2
            captured = (
                intake.capture_turn(
                    self.source,
                    replace(
                        self.policy, history_batch_files=budget, history_turn_seconds=turn_seconds
                    ),
                    candidates,
                )
                if budget
                else {"captured": 0, "failed": 0, "unchanged": 0, "lane": self.lane}
            )
            for key in ("captured", "failed", "unchanged"):
                captured[key] += review_capture[key] + (priority[key] if priority else 0)
        else:
            captured = intake.capture_live(self.source, self.policy, candidates, window=window)
        try:
            intake.publish_captures(
                self.storage.exchange, limit=getattr(self.policy, f"{self.lane}_batch_files")
            )
        except Exception as exc:
            self.event({"event": "BRONZE_PUBLICATION_FAILED", "error": str(exc)})
        if self.lane == "live":
            if (self.storage.exchange / "silver" / "current.json").is_file():
                head = int(intake.setting("published_capture_sequence") or 0)
                cursor = int(intake.setting(SCAN_KEY) or 0)
                through = min(head, cursor + 256)
                latest = max(0, head - self.policy.live_batch_files)
                try:
                    publish_coverage(
                        self.storage,
                        self.identity,
                        [
                            *journal_rows(intake, self.storage, after=cursor, through=through),
                            *journal_rows(
                                intake, self.storage, after=max(latest, through), through=head
                            ),
                        ],
                    )
                    if through > cursor:
                        intake.set(SCAN_KEY, str(through))
                except (IntegrityError, OSError, ValueError) as exc:
                    self.event({"event": "SILVER_COVERAGE_FAILED", "error": str(exc)})
            blocked = set(captured.get("ar_capture_pending", ()))
            for failure in failures:
                origin = failure["origin"]
                if Path(failure["path"]) == dict(self.source.sources)[origin]:
                    blocked.add(origin)
            self.ar_discovery = (stamp.isoformat(), blocked, window)
            self.publish_ar_intake(intake)
        intake.lots.publish(self.storage)
        self.event({"event": "BRONZE_CAPTURE", **captured})
        return window, captured

    def publish_ar_intake(self, intake):
        if self.lane != "live" or self.ar_discovery is None:
            return
        stamp, blocked, window = self.ar_discovery
        times = (
            (window.start.date().isoformat(), window.start.isoformat(), window.end.isoformat())
            if window
            else (None, None, None)
        )
        pending = intake.db.execute(
            "SELECT DISTINCT origin FROM inputs AS i WHERE family='LISTA_AR' AND "
            "state IN ('CAPTURED','WAITING_REVIEW','WAITING_RETRY','LOT_WAIT','TRANSFERRED') "
            "AND (producer_time IS NULL OR producer_time=? OR "
            "(producer_time>=? AND producer_time<?)) "
            "AND NOT EXISTS (SELECT 1 FROM inputs AS newer WHERE "
            "newer.source_path=i.source_path AND newer.family=i.family AND newer.rowid>i.rowid)",
            times,
        )
        unavailable = blocked | {row[0] for row in pending}
        pin, semantic_pin = self.ar_result
        path = self.storage.exchange / "ar-intake.json"
        through = {}
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
            if previous.get("identity") == self.identity and isinstance(
                previous.get("discovered_through"), dict
            ):
                through = previous.get("discovered_through", {})
        except (OSError, ValueError):
            pass
        if window is not None:
            cutoff = window.start.isoformat()
            for origin, _ in self.source.sources:
                if origin not in unavailable:
                    through[origin] = max(cutoff, through.get(origin, cutoff))
        atomic_json(
            path,
            {
                "identity": self.identity,
                "pin": pin,
                "semantic_pin": semantic_pin,
                "discovered_at": stamp,
                "producer_cut": window.start.isoformat() if window is not None else None,
                "discovered_through": through,
                "blocked_origins": sorted(unavailable),
            },
        )

    def selected_config(self, intake, family, window, *, reviews_only=False, backlog=False):
        limit = getattr(self.policy, f"{self.lane}_batch_files")
        before = window.start if backlog else None
        ids = intake.pending(family, 1 if backlog else limit, oldest_before=before)
        if self.lane == "history":
            ids = intake.lots.review_ids(ids)
        selected_window = (
            intake.lots.pending_window(ids, self.policy) if self.lane == "live" else None
        )
        if not backlog and family in _LIVE_FIRST and self.lane == "live" and window:
            current_ids = intake.pending(
                family, self.policy.live_batch_files, window=window, include_untimed=False
            )
            if current_ids:
                selected_window = window
        if selected_window:
            ids = intake.pending(
                family,
                self.policy.live_batch_files,
                window=selected_window,
                include_untimed=not backlog
                and family not in {"LISTA_DEFECTOS", "LISTA_RECH", "CONT_ZC"},
                oldest_before=before,
            )
        bounds = (
            (selected_window.start.isoformat(), selected_window.end.isoformat())
            if selected_window
            else (window.start.isoformat(), window.end.isoformat())
            if window
            else None
        )
        return replace(
            self.source,
            family=family,
            intake_ids=ids,
            scheduled_lot_attempt=intake.lots.managed(ids),
            processing_window=bounds if self.lane == "live" else None,
            reviews_only=reviews_only,
            **self.archive_context,
        )

    def refresh_archive(self):
        if self.lane != "live" or self.t0:
            return
        historical = self.pipelines.history
        root = historical.exchange / "archive"
        cached = self.storage.checkpoint / "archive-reference.json"

        def accept(manifest):
            if manifest.parent != root or manifest.name == "current.json":
                raise IntegrityError("Archive reference escapes its immutable exchange")
            snapshot = ArchiveSnapshot(historical, manifest_path=manifest)
            if manifest.name != snapshot.manifest["publication_id"] + ".json":
                raise IntegrityError("Archive reference identity differs")
            self.archive_context = {"archive_root": historical.silver, "archive_manifest": manifest}

        if not self.archive_context and cached.exists():
            try:
                accept(Path(json.loads(cached.read_text())["manifest"]))
            except (OSError, ValueError, KeyError, IntegrityError) as exc:
                self.event({"event": "ARCHIVE_REFERENCE_FAILED", "error": str(exc)})
        if not (root / "current.json").exists():
            return
        try:
            snapshot = ArchiveSnapshot(historical)
            manifest = root / (snapshot.manifest["publication_id"] + ".json")
            accept(manifest)
            value = {"manifest": str(manifest)}
            if not cached.exists() or json.loads(cached.read_text()) != value:
                atomic_json(cached, value)
        except (OSError, ValueError, KeyError, IntegrityError) as exc:
            self.event({"event": "ARCHIVE_REFERENCE_FAILED", "error": str(exc)})

    def archive_turn(self):
        if self.lane != "history":
            return
        try:
            with closing(Archive(self.storage, identity=self.identity)) as archive:
                result = ArchiveQueue(archive, self.pipelines.live).turn(
                    policy=self.policy, technical_now=datetime.now(UTC)
                )
            self.event(
                {
                    "event": "ARCHIVE_TURN",
                    **{
                        k: v
                        for k, v in result.items()
                        if k in {"status", "rows", "family", "complete", "discovered"}
                    },
                }
            )
        except Exception as exc:
            self.event({"event": "ARCHIVE_FAILED", "error": str(exc)})

    def record(self, intake, cfg, result, seconds, *, active_ids=()):
        ids, family = cfg.intake_ids, cfg.family
        manifest = None
        lot_recorded = False
        if (
            result.get("status") in {"RETRY_WAIT", "PAUSED_RETRY_EXHAUSTED"}
            and not cfg.scheduled_lot_attempt
        ):
            intake.defer(ids, result)
            if family == "LISTA_AR":
                self.publish_ar_intake(intake)
            self.event({"family": family, "result": result, "seconds": seconds})
            return
        if (
            result.get("status") != "FAILED"
            or (self.lane == "live" and family == "ASIGNACION_PRODUCCION_RAMAL")
        ) and not result.get("remaining_versions", 0):
            try:
                publish_at = time.monotonic()
                manifest = publish_family(
                    cfg,
                    self.storage,
                    lane=self.lane,
                    identity=self.identity,
                    family=family,
                    captured_ids=ids,
                    slot_receipts=(lambda: intake.slot_receipts(family, ids, result))
                    if self.lane == "live" and family in LIVE_SLOT_FAMILIES
                    else None,
                    coverage_rows=journal_rows(intake, self.storage, ids=ids, result=result)
                    if self.lane == "live" and family in LIVE_SLOT_FAMILIES and ids
                    else (),
                )
                if family == "CONT_ZC":
                    result.setdefault("timing_zc", {})["silver_publish_seconds"] = round(
                        time.monotonic() - publish_at, 6
                    )
                if result.get("status") == "APPLIED" and (
                    manifest is None or family not in manifest["tables"]
                ):
                    raise IntegrityError("Applied transformation has no confirmed Silver table")
                if ids:
                    # Persist the confirmed publication clock before acknowledging input
                    # progress. A restart must not replace it with a later retry timestamp.
                    intake.lots.record(ids, result, manifest, datetime.now(UTC), self.policy)
                    lot_recorded = True
                    intake.acknowledge(ids, result, published_at=now())
                    intake.defer(ids, result)
            except Exception as exc:
                result["publication_error"] = str(exc)
                self.event(
                    {"event": "SILVER_PUBLICATION_FAILED", "family": family, "error": str(exc)}
                )
        if cfg.retirement_job:
            RetirementQueue(intake, self.pipelines.history).acknowledge(result)
        if not lot_recorded or result.get("publication_error"):
            intake.lots.record(ids, result, manifest, datetime.now(UTC), self.policy)
        intake.lots.advance(
            self.pipelines,
            datetime.now(UTC),
            active_ids=active_ids,
            archive_enabled=self.history_enabled,
        )
        if self.lane == "history":
            intake.lots.finish_reviews(self.storage)
        else:
            intake.lots.publish(self.storage)
            if family == "LISTA_AR":
                if manifest is not None and not result.get("publication_error"):
                    self.ar_result = (ar_document_pin(manifest), ar_silver_pin(manifest))
                self.publish_ar_intake(intake)
        self.event({"family": family, "result": result, "seconds": seconds})

    def maintenance_config(self, intake, active, dirty, reviews):
        if (
            self.lane != "live"
            or not self.history_enabled
            or not self.archive_context
            or any(cfg.retirement_job for _, cfg in active.values())
        ):
            return None
        try:
            queue = RetirementQueue(intake, self.pipelines.history)
            queue.discover(
                ArchiveSnapshot(
                    self.pipelines.history, manifest_path=self.archive_context["archive_manifest"]
                ),
                policy=self.policy,
            )
            unavailable = set(active) | dirty | reviews
            for phase in PHASES:
                for family in phase:
                    if intake.pending(family, 1):
                        unavailable.add(family)
            return queue.next_config(
                replace(self.source, **self.archive_context),
                policy=self.policy,
                unavailable=unavailable,
            )
        except Exception as exc:
            self.event({"event": "RETIREMENT_DISCOVERY_FAILED", "error": str(exc)})
            return None

    def release_retries(self, intake, active):
        for row in intake.db.execute(
            "SELECT DISTINCT family FROM inputs WHERE state='WAITING_RETRY'"
        ).fetchall():
            family = row[0]
            if family in active:
                continue
            cfg = replace(self.source, family=family)
            try:
                with closing(
                    sqlite3.connect(cfg.control_path.as_uri() + "?mode=ro", uri=True, timeout=0)
                ) as db:
                    from .retry_control import may_revalidate

                    row = db.execute(
                        "SELECT value FROM settings WHERE key='retry_state'"
                    ).fetchone()
                    state = json.loads(row[0]) if row else None
                    released = may_revalidate(cfg, db, state)
                if (
                    released
                    or state is None
                    or (not state["paused"] and state["next_at"] <= time.time())
                ):
                    intake.release(family, "WAITING_RETRY")
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                self.event(
                    {"event": "RETRY_STATE_UNAVAILABLE", "family": family, "error": str(exc)}
                )

    def release_ar_references(self, intake):
        if not intake.db.execute(
            "SELECT 1 FROM inputs WHERE state='LOT_WAIT' AND family='LISTA_AR' LIMIT 1"
        ).fetchone():
            return
        from .ar_storage import CODE_FIELDS

        try:
            manifest = SilverSnapshot.open(self.storage).manifest
        except (OSError, ValueError, IntegrityError) as exc:
            self.event({"event": "AR_REFERENCE_PIN_UNAVAILABLE", "error": str(exc)})
            return
        controls = manifest["controls"]
        if not CODE_FIELDS.keys() <= controls.keys():
            return
        confirmed = ar_reference_controls(manifest)
        token = digest(["scoped-ar-dictionary-v1", {f: confirmed[f] for f in CODE_FIELDS}])
        count = intake.release_ar_lots(token, self.policy.live_batch_files)
        if count:
            self.event(
                {"event": "AR_DICTIONARY_RETRY", "captures": count, "reference_token": token}
            )

    def release_observation_reviews(self, intake, eligible):
        if self.lane != "live" or self.t0 is None:
            return
        waiting = (
            {
                row[0]
                for row in intake.db.execute(
                    "SELECT DISTINCT family FROM inputs "
                    "WHERE state IN ('LOT_WAIT','WAITING_REVIEW')"
                )
            }
            & set(LIVE_SLOT_FAMILIES)
            & set(eligible)
        )
        if not waiting:
            return
        try:
            snapshot = SilverSnapshot.open(self.storage)
            for family in sorted(waiting & snapshot.manifest["controls"].keys()):
                quality = snapshot.control(family)["meta"]["quality_hash"]
                token = digest(["exact-delivery-review-v1", quality])
                intake.release_review_lots(
                    family, token, self.policy.live_batch_files, floor=self.t0
                )
        except (OSError, ValueError, IntegrityError, KeyError) as exc:
            self.event({"event": "OBSERVATION_REVIEW_PIN_UNAVAILABLE", "error": str(exc)})

    def transform(self, cfg, executor):
        events = []
        timing = {}
        if self.lane == "live" and cfg.family == "CONT_ZC" and cfg.intake_ids:
            dispatched = datetime.now(UTC)
            with closing(sqlite3.connect(cfg.intake_path.as_uri() + "?mode=ro", uri=True)) as db:
                oldest, newest = db.execute(
                    "SELECT min(captured_at),max(captured_at) FROM inputs "
                    "WHERE input_id IN (SELECT value FROM json_each(?))",
                    (canonical(cfg.intake_ids),),
                ).fetchone()
            if oldest:
                timing["oldest_capture_to_dispatch_seconds"] = round(
                    (dispatched - datetime.fromisoformat(oldest)).total_seconds(), 6
                )
                timing["newest_capture_to_dispatch_seconds"] = round(
                    (dispatched - datetime.fromisoformat(newest)).total_seconds(), 6
                )
        executor(
            self.source,
            (cfg.family,),
            self.stop,
            self.source.runtime_root / "worker.stop",
            lambda *event: events.append(event),
            limit=1,
            lane="live" if self.lane == "live" else "all",
            configs={cfg.family: cfg},
        )
        if not events:
            return {"status": "FAILED", "error": "No unit result"}, 0
        _, result, seconds = events[0]
        if timing:
            result.setdefault("timing_zc", {}).update(timing)
        return result, seconds

    def maintain_exchange(self, intake, *, seconds):
        if self.lane != "live" or self.t0 is None or seconds <= 0:
            return
        deadline = time.monotonic() + min(seconds, 0.25)
        before = (datetime.now(UTC) - timedelta(days=1)).timestamp()
        phase = self.maintenance_phase % 3
        self.maintenance_phase += 1
        root = self.storage.exchange

        def check():
            return not self.stop.is_set() and time.monotonic() < deadline

        try:
            if phase == 0:
                physical = maintain_lots(
                    root / "lots", self.lot_maintenance, before=before, limit=4096, check=check
                )
            elif phase == 1:
                physical = compact_silver(
                    root / "silver", self.exchange_maintenance, before=before, limit=32, check=check
                )
            else:
                through = int(intake.setting(SCAN_KEY) or 0)
                physical = compact_bronze(root / "bronze", intake, before=before, through=through)
        except (OSError, ValueError, IntegrityError, KeyError, TypeError) as error:
            self.event({"event": "EXCHANGE_MAINTENANCE_ERROR", "phase": phase, "error": str(error)})
            return
        if physical:
            self.event(
                {"event": "EXCHANGE_MAINTENANCE", "phase": phase, "physical_bytes": physical}
            )

    def cycle(self, intake, *, phases=PHASES, executor=run_phase):
        """One-shot operation shares intake and confirmation with the continuous scheduler."""
        self.archive_turn()
        self.refresh_archive()
        window, captured = self.capture(intake)
        self.release_retries(intake, set())
        self.release_observation_reviews(intake, (family for phase in phases for family in phase))
        for family in pending_families(f for phase in phases for f in phase):
            intake.release(family, "WAITING_REVIEW")
        results = {}
        for phase in phases:
            if self.stop.is_set():
                break
            for family in phase:
                cfg = self.selected_config(intake, family, window)
                intake.lots.claim(cfg.intake_ids, self.policy, datetime.now(UTC))
                result, seconds = self.transform(cfg, executor)
                self.record(intake, cfg, result, seconds)
                results[family] = result
        self.update(
            phase="IDLE",
            workers=[],
            last_capture=captured,
            results={
                f: {k: r[k] for k in ("status", "delta_version", "remaining_versions") if k in r}
                for f, r in results.items()
            },
        )
        self.maintain_exchange(intake, seconds=0.25)
        return results

    def continuous(self, intake, *, phases=PHASES, executor=run_phase):
        families = tuple(f for phase in phases for f in phase)
        dirty, active, retry_at = set(families), {}, {}
        derived = set(CONTRACTS) - SILVER_EXPORTS
        dirty_since = {family: time.monotonic() for family in families}
        history_revision = None
        backlog = _LiveBacklog(intake) if self.lane == "live" else None
        with ThreadPoolExecutor(max_workers=self.parallel, thread_name_prefix=self.lane) as pool:
            while not self.stop.is_set():
                began = time.monotonic()
                self.archive_turn()
                self.refresh_archive()
                if "CATALOGO_PRODUCCIONES" in families:
                    try:
                        history = historical_mp9(self.source)
                        revision = (
                            history.manifest["controls"].get("MP9_CAMBIO_MODELO")
                            if history
                            else None
                        )
                        if revision != history_revision:
                            family = "CATALOGO_PRODUCCIONES"
                            dirty.add(family)
                            dirty_since.setdefault(family, began)
                            history_revision = revision
                    except (OSError, ValueError, IntegrityError) as exc:
                        self.event({"event": "HISTORICAL_MP9_REFERENCE_FAILED", "error": str(exc)})
                window, captured = self.capture(
                    intake,
                    active_ids=tuple(i for _, cfg in active.values() for i in cfg.intake_ids),
                )
                self.release_retries(intake, active)
                self.release_observation_reviews(intake, set(families) - active.keys())
                reviews = pending_families(families)
                for family in reviews - active.keys():
                    intake.release(family, "WAITING_REVIEW")
                    dirty.add(family)
                    dirty_since.setdefault(family, time.monotonic())
                for family, (future, cfg) in list(active.items()):
                    if not future.done():
                        continue
                    try:
                        result, seconds = future.result()
                    except Exception as exc:
                        result, seconds = {"status": "FAILED", "error": str(exc)}, 0
                    self.record(
                        intake,
                        cfg,
                        result,
                        seconds,
                        active_ids=tuple(
                            i
                            for f, (_, other) in active.items()
                            if f != family
                            for i in other.intake_ids
                        ),
                    )
                    del active[family]
                    if backlog is not None:
                        backlog.completed(family)
                    if result.get("remaining_versions", 0) or (
                        result.get("status") == "FAILED" and not cfg.scheduled_lot_attempt
                    ):
                        dirty.add(family)
                        dirty_since.setdefault(family, time.monotonic())
                        retry_at[family] = time.monotonic() + self.policy.poll_seconds
                    elif (
                        result.get("status")
                        in {
                            "APPLIED",
                            "NO_CHANGE",
                            "PARTIAL",
                            "BLOCKED",
                            "REVIEWS_CHECKED",
                            "RETIRED",
                        }
                        and not result.get("publication_error")
                        and (
                            cfg.intake_ids
                            or cfg.reviews_only
                            or result.get("status") in {"APPLIED", "RETIRED"}
                            or family == "CATALOGO_PRODUCCIONES"
                        )
                    ):
                        for dependent in families[families.index(family) + 1 :]:
                            if (
                                self.lane == "live"
                                and family in LIVE_SLOT_FAMILIES
                                and dependent in LIVE_SLOT_FAMILIES
                            ):
                                continue
                            intake.release(dependent, "WAITING_REVIEW")
                            dirty.add(dependent)
                            dirty_since.setdefault(dependent, time.monotonic())
                if self.lane == "live" and "LISTA_AR" in families and "LISTA_AR" not in active:
                    self.release_ar_references(intake)
                ready = []
                for family in families:
                    if family in active or retry_at.get(family, 0) > time.monotonic():
                        continue
                    cfg = self.selected_config(
                        intake, family, window, reviews_only=family in reviews
                    )
                    if cfg.intake_ids or family in dirty:
                        first_seen = dirty_since.setdefault(family, time.monotonic())
                        overdue = time.monotonic() - first_seen
                        current_operational = (
                            self.lane == "live"
                            and family in _LIVE_FIRST
                            and cfg.intake_ids
                            and window is not None
                            and cfg.processing_window
                            == (window.start.isoformat(), window.end.isoformat())
                        )
                        ready.append(
                            (
                                not (self.lane == "history" and cfg.scheduled_lot_attempt),
                                not bool(current_operational),
                                not (overdue >= self.policy.latency_seconds),
                                not bool(cfg.intake_ids),
                                first_seen,
                                families.index(family),
                                cfg,
                            )
                        )
                normal = [entry[-1] for entry in sorted(ready)]
                reserved = None
                if (
                    backlog is not None
                    and not backlog.active
                    and backlog.credit >= _LIVE_BACKLOG_CREDIT
                    and window is not None
                    and len(active) < self.parallel
                ):
                    eligible = set(active) | {cfg.family for cfg in normal if cfg.intake_ids}
                    delayed = [
                        self.selected_config(
                            intake, family, window, reviews_only=family in reviews, backlog=True
                        )
                        for family in families
                        if family in eligible and family in SILVER_EXPORTS
                    ]
                    chosen = backlog.choose([cfg for cfg in delayed if cfg.intake_ids])
                    # Keep the reservation for the next family while its ordinary
                    # batch runs. Other families continue using Live capacity.
                    if chosen is not None and chosen.family not in active:
                        reserved = chosen
                        normal = [
                            reserved,
                            *(cfg for cfg in normal if cfg.family != reserved.family),
                        ]
                for cfg in normal:
                    if len(active) >= self.parallel:
                        break
                    if (
                        self.lane == "live"
                        and cfg.family in derived
                        and (sum(f in derived for f in active) >= self.parallel - 1)
                    ):
                        continue
                    dirty.discard(cfg.family)
                    dirty_since.pop(cfg.family, None)
                    intake.lots.claim(cfg.intake_ids, self.policy, datetime.now(UTC))
                    if backlog is not None:
                        backlog.dispatched(cfg, reserved=cfg is reserved)
                    active[cfg.family] = pool.submit(self.transform, cfg, executor), cfg
                if len(active) < self.parallel:
                    cfg = self.maintenance_config(intake, active, dirty, reviews)
                    if cfg:
                        active[cfg.family] = pool.submit(self.transform, cfg, executor), cfg
                self.update(
                    phase="RUNNING" if active else "IDLE",
                    workers=[{"family": f} for f in active],
                    last_capture=captured,
                )
                if len(active) < self.parallel:
                    self.maintain_exchange(
                        intake, seconds=self.policy.poll_seconds - (time.monotonic() - began)
                    )
                self.stop.wait(max(0, self.policy.poll_seconds - (time.monotonic() - began)))
            for future, _ in active.values():
                future.result()

    def run(self, *, once=False, phases=PHASES, executor=run_phase):
        self.prepare()
        with portalocker.Lock(str(self.storage.checkpoint / "worker.lock"), mode="a", timeout=0):
            (self.source.runtime_root / "worker.stop").unlink(missing_ok=True)
            stop_heartbeat = threading.Event()

            def heartbeat():
                while not stop_heartbeat.wait(self.policy.poll_seconds):
                    self.update()

            thread = threading.Thread(target=heartbeat, daemon=True)
            thread.start()
            try:
                with closing(
                    Intake(self.source.intake_path, lane=self.lane, identity=self.identity)
                ) as intake:
                    if once:
                        self.cycle(intake, phases=phases, executor=executor)
                    else:
                        self.continuous(intake, phases=phases, executor=executor)
            finally:
                stop_heartbeat.set()
                thread.join()
                self.update(phase="STOPPED", workers=[])

    def health(self):
        value = json.loads(self.status_path.read_text())
        if value.get("identity") != self.identity or value.get("phase") in {"STOPPED", "STARTING"}:
            raise IntegrityError("Independent pipeline is not running")
        stamp = datetime.fromisoformat(value["time"])
        if (datetime.now(UTC) - stamp).total_seconds() >= self.policy.latency_seconds:
            raise IntegrityError("Independent pipeline heartbeat is stale")
        return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("worker", "health", "prepare"))
    parser.add_argument("--pipelines", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--lane", choices=LANES, required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    worker = PipelineWorker(
        IndependentPipelines.load(args.pipelines), args.lane, load_config(args.source)
    )
    if args.command == "worker":
        signal.signal(signal.SIGTERM, lambda *_: worker.stop.set())
        signal.signal(signal.SIGINT, lambda *_: worker.stop.set())
        worker.run(once=args.once)
    elif args.command == "prepare":
        worker.prepare()
    else:
        print(canonical(worker.health()))


if __name__ == "__main__":
    main()
