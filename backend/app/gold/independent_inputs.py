"""Gold's owner-local bridge over immutable Silver/Bronze publications only."""

from __future__ import annotations

from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import cache
from json import loads

import pyarrow as pa
from structlog import get_logger

from . import fragment_delta, scoped_reconciliation
from .ar_units import AR_UNIT_RULE
from .catalogs import MIA_DEFECT_FAMILY
from .common import IntegrityError, digest
from .evidence import (
    OPERATIONS,
    Evidence,
    EvidenceBytesMismatch,
    EvidenceFragmentMissing,
    _overlaps_fragment,
    attribution,
    operational_expression,
    registry,
    save,
)
from .lanes import hour_holding
from .metrics import Window
from .producer import FAMILIES, _apply_horizon, _apply_live, auxiliary
from .publications import has_publication
from .scoring import SCORE_RULE
from .series_handover import RELATION, apply_series_handover, recent_relations
from .silver_coverage import (
    COVERAGE_RULE,
    SLOT_FAMILIES,
    BlankReceipts,
    SlotCoverage,
    confirmed_blanks,
    required_slots,
    revised_components,
    slot_receipts,
)
from .silver_incremental import FullReadRequired, references

AUXILIARY = frozenset(
    {"MP9_PARAM_MODELO", "SIP_NUMERO_GOTAS_SIMULTANEAS", "SIP_MAQUINA_MOLDEO", "MP9_LISTA_RECH_ZC"}
)
PARAM_FAMILY = "MP9_PARAM_MODELO"


def _newest_closures(rows, *, after=None, scheduled=()):
    """One canonical hour per production, newest first and stable within an hour."""
    taken = {(row[1], row[0]) for row in scheduled}
    by_key = {
        (row[1], row[0]): row
        for row in rows
        if (row[1], row[0]) not in taken
        and (after is None or row[1] < after[0] or (row[1] == after[0] and row[0] > after[1]))
    }
    # Stable sort keeps identities ascending within each descending timestamp.
    return [by_key[key] for key in sorted(sorted(by_key), key=lambda k: k[0], reverse=True)]


def _recovery_page(candidates, limit, positions=None):
    limit = max(0, limit)
    if not positions or len(candidates) <= limit or not limit:
        page = candidates[:limit]
        cursor = [page[-1][1], page[-1][0]] if page and len(page) < len(candidates) else None
        return page, cursor
    unique = {}
    for row in candidates:
        unique.setdefault(positions.get(row[0], row[0]), row)
    page = list(unique.values())[:limit]
    chosen = {(row[1], row[0]) for row in page}
    for row in candidates:
        if len(page) == limit:
            break
        if (row[1], row[0]) not in chosen:
            chosen.add((row[1], row[0]))
            page.append(row)
    cursor = None
    for row in candidates:
        key = (row[1], row[0])
        if key not in chosen:
            break
        cursor = list(key)
    return page, cursor


def ar_review_intervals(cases, origin):
    spans = set()
    for case in cases:
        payload = case["payload"]
        evidence = payload.get("evidence", ())
        if isinstance(evidence, dict):
            evidence = [evidence]
        candidates = payload.get("candidates") or [payload.get("candidate", payload)]
        for row in candidates:
            source = row.get("origen_fenix")
            if source is not None and source != origin:
                continue
            origins = {item.get("origin") for item in evidence}
            if source is None and origins and None not in origins and origin not in origins:
                continue
            if row.get("FECHA_ON"):
                spans.add((row["FECHA_ON"], row.get("FECHA_OFF"), row.get("MODELO")))
    return sorted(spans, key=lambda span: tuple(value or "" for value in span))


def ar_reference_controls(manifest):
    controls = manifest.get("controls", {})
    return {
        name: controls.get(name, {}).get("hash")
        for name in ("LISTA_AR", "SIP_DEFECTO", "SIP_DEFECTO_STATUS", "SIP_DEFECTO_AR")
    }


def ar_blocked_origins(storage, manifest, config, latency, *, now=None, discovered=None):
    """Discovery health qualifies absence; Silver owns accepted AR and its references."""
    from .common import read_json

    origins = sorted(dict(config.sources))
    try:
        status = read_json(storage.exchange / "ar-intake.json")
        age = (now or datetime.now(UTC)) - datetime.fromisoformat(status["discovered_at"])
        blocked = status["blocked_origins"]
        if (
            status["identity"] != manifest["identity"]
            or not isinstance(blocked, list)
            or any(origin not in origins for origin in blocked)
        ):
            return None
        if discovered is not None:
            cut = status.get("producer_cut")
            for origin, until in status.get("discovered_through", {}).items():
                if origin in origins:
                    instant = datetime.fromisoformat(until)
                    if instant.tzinfo is None:
                        discovered[origin] = (
                            min(instant, datetime.fromisoformat(cut) - datetime.resolution)
                            if cut is not None and origin in blocked
                            else instant
                        )
        if 0 <= age.total_seconds() < latency:
            return sorted(set(blocked))
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def auxiliary_turn(pipelines, lane, *, encoding):
    from ingesta_delta_lake.pipeline_bronze import BronzeFeed

    from .evidence import Evidence

    storage, policy = getattr(pipelines, lane), pipelines.policy
    root = storage.gold / "checkpoint" / "auxiliary"
    previous = Evidence.open(root) if (root / "current.json").exists() else None
    cursor = previous.document["cursor"] if previous else 0
    initial_cursor = cursor
    # Parameter files can sit behind a long Bronze backlog. Keep their own cursor
    # so Gold can incorporate every pending revision without moving the general one.
    param_cursor = previous.document.get("param_cursor", cursor) if previous else 0
    initial_param_cursor = param_cursor
    relation_cursor = previous.document.get("relation_cursor", 0) if previous else 0
    # A new operational capture can invalidate a blank even before Silver moves.
    # Other Bronze traffic must not change the identity of the Gold evidence.
    slot_cursor = previous.document.get("slot_cursor", 0) if previous else 0
    initial = (
        {
            r["name"]: previous.table(r["name"], max_rows=policy.read_max_rows).to_pylist()
            for r in previous.document["tables"]
        }
        if previous
        else {}
    )
    try:
        feed = BronzeFeed(storage)
    except FileNotFoundError:
        return (
            auxiliary(root, (), captures=(), initial=initial, encoding=encoding),
            cursor,
            ([r["hash"] for r in previous.document["tables"]], relation_cursor, slot_cursor)
            if previous
            else ([], relation_cursor, slot_cursor),
        )
    if previous and previous.document["feed_identity"] != feed.identity:
        raise IntegrityError("Gold auxiliary checkpoint belongs to another Bronze owner")
    captures = []

    def take(capture):
        captures.append(
            (
                capture.snapshot.origin,
                capture.family,
                feed.read(capture, max_file_bytes=policy.max_file_bytes),
            )
        )

    limit = getattr(policy, f"{lane}_batch_files")
    for capture in feed.captures(after=cursor, limit=limit):
        if capture.family in AUXILIARY and not (
            capture.family == PARAM_FAMILY and capture.sequence <= param_cursor
        ):
            take(capture)
            if capture.family == PARAM_FAMILY:
                param_cursor = capture.sequence
        if capture.family == RELATION:
            relation_cursor = capture.sequence
        if capture.family in SLOT_FAMILIES and "T" in (capture.snapshot.producer_time or ""):
            slot_cursor = capture.sequence
        cursor = capture.sequence
    indexed = feed.family_through(PARAM_FAMILY)
    if indexed is not None and param_cursor < indexed:
        for capture in feed.family_captures(PARAM_FAMILY, after=param_cursor, through=indexed):
            take(capture)
        param_cursor = indexed
    tables = auxiliary(root, (), captures=captures, initial=initial, encoding=encoding)
    if sum(t.num_rows for t in tables.values()) > policy.read_max_rows:
        raise IntegrityError("Gold auxiliary state exceeds its explicit row budget")
    confirmed = previous
    if previous is None or cursor != initial_cursor or param_cursor != initial_param_cursor:
        confirmed = save(
            root,
            {
                "cursor": cursor,
                "param_cursor": param_cursor,
                "feed_identity": feed.identity,
                "relation_cursor": relation_cursor,
                "slot_cursor": slot_cursor,
            },
            tables,
            reuse=previous,
        )
    return (
        tables,
        cursor,
        ([r["hash"] for r in confirmed.document["tables"]], relation_cursor, slot_cursor),
    )


_RECOVERY_VERSION = "pending-v3:"

_OLDER_PROGRESS_KEYS = (
    "older_retry_before",
    "older_retry_after",
    "older_retry_scan",
    "older_retry_attribution_rule",
    "older_retry_vector",
)


_PROGRESS_KEYS = (
    "priority_recovery",
    "priority_retry_scan",
    *_OLDER_PROGRESS_KEYS,
    "silver_read",
)


def _progress_file(storage, publication_id):
    return storage.gold / "inputs" / "recovery-progress" / f"{publication_id}.json"


def _overlay_progress(storage, evidence) -> None:
    """Resume a cursor without treating that movement as a new score input."""
    if evidence is None:
        return
    path = _progress_file(storage, evidence.publication_id)
    legacy = storage.gold / "inputs" / "recovery-progress.json"
    if not path.exists():
        path = legacy
    if not path.exists():
        return
    from .common import read_json

    payload = read_json(path)
    if path == legacy and payload.get("publication_id") != evidence.publication_id:
        return
    evidence.document.update({key: payload[key] for key in _PROGRESS_KEYS if key in payload})


def _record_empty_older_page(storage, identity, progress):
    """Advance the published cursor only when the page produced no work to commit."""
    from .common import atomic_json, read_json

    path = _progress_file(storage, identity)
    payload = read_json(path) if path.exists() else {}
    if all(payload.get(key) == progress.get(key) for key in _OLDER_PROGRESS_KEYS):
        return
    for key in _OLDER_PROGRESS_KEYS:
        payload.pop(key, None)
        if key in progress:
            payload[key] = progress[key]
    atomic_json(path, payload)


def _incremental_table(previous, family, ref, policy, scopes):
    from ingesta_delta_lake.contracts import CONTRACTS

    view = Evidence(previous.root, previous.publication_id, {"tables": [ref]})
    view._fragments, view.read_stats = previous._fragments, previous.read_stats
    view.index = previous.index
    view.repair_fragment = previous.repair_fragment
    return pa.Table.from_batches(
        view.batches(family, max_rows=policy.read_max_rows, window=scopes) if scopes else [],
        schema=CONTRACTS[family].schema,
    )


def _materialize(previous, incremental, policy, window, doc, stats, tables, available):
    """Defer whole affected retries, never compute an hour with a missing fragment."""
    retries = doc.get("retry_closures", [])

    def periods():
        return (
            [
                window,
                *sorted(
                    {(datetime.fromisoformat(r[1]), datetime.fromisoformat(r[3])) for r in retries}
                ),
            ]
            if retries
            else window
        )

    scopes = periods()
    for family, (ref, _, _) in incremental.items():
        while True:
            try:
                table = _incremental_table(previous, family, ref, policy, scopes)
                break
            except (EvidenceBytesMismatch, EvidenceFragmentMissing) as error:
                part = error.ref
                # No time bounds means the gap cannot be separated from the current hour.
                if not retries or not part or _overlaps_fragment(family, part, window):
                    raise
                keep = [
                    r
                    for r in retries
                    if not _overlaps_fragment(
                        family, part, (datetime.fromisoformat(r[1]), datetime.fromisoformat(r[3]))
                    )
                ]
                if len(keep) == len(retries):
                    raise
                count = len(retries) - len(keep)
                key = (
                    "deferred_corrupt"
                    if isinstance(error, EvidenceBytesMismatch)
                    else "deferred_missing"
                )
                stats[key] = stats.get(key, 0) + count
                get_logger().warning(
                    "gold_history_fragment_deferred",
                    family=family,
                    fragment=error.uri,
                    closures=count,
                )
                retries = doc["retry_closures"] = keep
                scopes = periods()
        available -= table.num_rows
        if available < 0:
            raise IntegrityError("Gold attribution exceeds its materialization budget")
        tables[family] = table
    if stats.get("deferred_corrupt") or stats.get("deferred_missing"):
        # Earlier families may already contain the now-deferred periods.
        for family in incremental:
            tables[family] = tables[family].filter(operational_expression(family, scopes))
    return scopes


def export(pipelines, lane, config, *, ar_categories=None, score_config_id=None):
    """Never reads foreign SQLite, changes a foreign pointer, or acquires its locks."""
    from ingesta_delta_lake import associations as native
    from ingesta_delta_lake.contracts import CONTRACTS
    from ingesta_delta_lake.pipeline_publications import SilverSnapshot
    from ingesta_delta_lake.pipeline_rows import portable
    from ingesta_delta_lake.pipeline_view import ArchiveSnapshot, SilverView

    storage, policy = getattr(pipelines, lane), pipelines.policy
    own = SilverSnapshot.open(storage)
    ar_attribution_rule = getattr(native, "AR_ATTRIBUTION_RULE", None)
    mia_attribution_rule = getattr(native, "MIA_ATTRIBUTION_RULE", None)
    from ingesta_delta_lake.ar_storage import ar_silver_pin
    from ingesta_delta_lake.common import IntegrityError as NativeIntegrityError

    from .common import atomic_json, immutable_json, live_epoch, read_json
    from .evidence import Evidence

    reconciliation_root = storage.gold / "checkpoint" / "reconciliation"
    active_path = reconciliation_root / "active.json"
    input_pointer = storage.gold / "inputs" / "current.json"
    active = None
    if lane == "live" and active_path.exists() and input_pointer.exists():
        pinned = read_json(active_path)
        if read_json(input_pointer)["publication_id"] == pinned["base"] and (
            not pinned.get("blocked") or pinned["target"] == own.manifest["publication_id"]
        ):
            active = pinned
            own = SilverSnapshot.open(storage, publication_id=active["target"])
    ar_controls = ar_reference_controls(own.manifest)
    semantic_ar_pin = ar_silver_pin(own.manifest) if lane == "live" else None

    archive = None
    cached_archive = storage.gold / "checkpoint" / "archive-reference.json"
    if active is not None:
        if active.get("archive"):
            archive = ArchiveSnapshot(
                pipelines.history,
                manifest_path=reconciliation_root / f"archive-{active['archive']}.json",
            )
            if archive.manifest["publication_id"] != active["archive"]:
                raise IntegrityError("Frozen archive reference differs")
    elif not (lane == "live" and live_epoch()):
        try:
            archive = ArchiveSnapshot(pipelines.history)
            atomic_json(cached_archive, archive.manifest)
        except (OSError, NativeIntegrityError, ValueError):
            if cached_archive.exists():
                archive = ArchiveSnapshot(pipelines.history, manifest_path=cached_archive)
    # Live has no dependency on the history backfill's current Silver publication.
    reference = None
    if lane == "history" and (pipelines.live.exchange / "silver" / "current.json").exists():
        reference = SilverSnapshot.open(pipelines.live)
    snapshots = [own, *([reference] if reference else [])]
    auxiliary_tables, cursor, auxiliary_version = auxiliary_turn(
        pipelines, lane, encoding=config.encoding
    )
    slot_cursor = auxiliary_version[2]
    historical_gold = None
    try:
        historical_gold = read_json(pipelines.history.gold / "published" / "current.json")[
            "publication_id"
        ]
    except (OSError, ValueError, KeyError):
        historical_gold = None
    if lane == "live" and live_epoch():
        historical_gold = None
    if active is not None:
        historical_gold = active["history"]
    coverage_owner = None
    if lane == "live" and own.manifest.get("coverage_root"):
        from ingesta_delta_lake.pipeline_coverage import Coverage

        coverage_owner = Coverage(storage.exchange / "silver", own.manifest["coverage_root"])
    ar_discovered = {}
    ar_blocked = (
        ar_blocked_origins(
            storage,
            own.manifest,
            config,
            policy.latency_seconds,
            discovered=ar_discovered if active is None else None,
        )
        if lane == "live"
        else None
    )
    vector = [s.manifest["publication_id"] for s in snapshots]
    vector.extend(
        [
            archive.manifest["publication_id"] if archive else None,
            list(auxiliary_version) if lane == "live" else cursor,
            ar_blocked,
            historical_gold,
        ]
    )
    previous = None
    same_inputs = False
    advanced_discovery = False
    resume_legacy = False
    if (storage.gold / "inputs" / "current.json").exists():
        previous = Evidence.open(storage.gold / "inputs")
        if lane == "live":
            _overlay_progress(storage, previous)
        previous_horizon = _source_horizon(previous.manifest["coverage"])
        advanced_discovery = previous_horizon is not None and any(
            (until := ar_discovered.get(row.get("origin"))) is not None
            and row.get("ar_discovered_through") != min(until, previous_horizon).isoformat()
            for row in previous.document["coverage"]
            if row["source"] == "LISTA_AR"
        )
        same_inputs = (
            previous.document.get("source_vector") == vector
            and not advanced_discovery
            and previous.document.get("ar_attribution_rule") == ar_attribution_rule
            and previous.document.get("mia_attribution_rule") == mia_attribution_rule
            and previous.document.get("score_rule") == SCORE_RULE
            and previous.document.get("ar_reference_controls") == ar_controls
            and previous.document.get("ar_semantic_pin") == semantic_ar_pin
        ) and (
            lane != "live"
            or (
                previous.document.get("coverage_rule") == COVERAGE_RULE
                and previous.document.get("ar_unit_rule") == AR_UNIT_RULE
                and previous.document.get("score_config_id") == score_config_id
                and previous.document.get("receipt_cursor", slot_cursor) >= slot_cursor
                and bool(previous.document.get("receipt_frozen")) == (active is not None)
                and "series_handover_scopes" in previous.document
                and (
                    ar_categories is None or previous.document.get("ar_categories") == ar_categories
                )
                and (
                    active is not None
                    or live_epoch() is None
                    or _source_horizon(previous.manifest["coverage"]) is None
                    or "priority_recovery" in previous.document
                    or not has_publication(storage.gold / "published")
                )
            )
        )
        resume_legacy = (
            lane == "live"
            and "older_retry_vector" in previous.document
            and (
                not previous.document["older_retry_vector"].startswith(_RECOVERY_VERSION)
                or previous.document.get("mia_attribution_rule") != mia_attribution_rule
                or previous.document.get("score_rule") != SCORE_RULE
            )
        )
        from .force_recalc import pending as force_score_pending

        if (
            same_inputs
            and not resume_legacy
            and not force_score_pending(storage.exchange, storage.gold)
            and not any(
                previous.document.get(key)
                for key in ("more_hourly_revisions", "older_retry_scan", "priority_retry_scan")
            )
        ):
            release_stale_inputs(storage)
            return previous

    @cache
    def confirmed_control(snapshot, family):
        return snapshot.control(family)

    projections = {
        family: confirmed_control(own, family) for family in own.manifest.get("controls", {})
    }
    tables, lineages, coverage, rejections = {}, {}, [], {}
    views = {
        "operations": SilverView(**{lane: own}, archive=archive if lane == "history" else None),
        "references": SilverView(
            **{lane: own, **({"live": reference} if reference else {})}, archive=archive
        ),
    }
    silver_refs = references(own) if lane == "live" else {}
    archive_id = archive.manifest["publication_id"] if archive else None
    incremental = {}
    can_apply_cdf = (
        lane == "live"
        and previous is not None
        and "silver_refs" in previous.document
        and (
            not previous.document.get("retained_live")
            or (
                previous.document["archive"] == archive_id
                and previous.document.get("source_vector", [None])[-1] == historical_gold
            )
        )
    )
    migrating = (
        lane == "live"
        and previous is not None
        and "silver_refs" in previous.document
        and previous.document.get("fragment_lineage") != policy.window_seconds
    )
    if migrating:
        previous = fragment_delta.migrate_lineage(
            previous, policy.window_seconds, batch_size=policy.read_batch_rows
        )
    if previous and lane == "live":
        previous.repair_fragment = fragment_delta.silver_repair(
            previous, views["operations"], policy
        )
    if can_apply_cdf:
        for family in sorted(OPERATIONS):
            try:
                incremental[family] = fragment_delta.update(
                    own,
                    previous,
                    family,
                    silver_refs.get(family),
                    CONTRACTS[family].schema,
                    budget=policy.read_max_rows,
                    seconds=policy.window_seconds,
                )
            except FullReadRequired:
                continue
    reconciled = {}
    if (
        lane == "live"
        and previous is not None
        and previous.document.get("fragment_lineage") == policy.window_seconds
        and (pending_families := sorted(OPERATIONS - incremental.keys()))
    ):
        if archive:
            immutable_json(reconciliation_root / f"archive-{archive_id}.json", archive.manifest)
        pinned = {
            "base": previous.publication_id,
            "target": own.manifest["publication_id"],
            "history": historical_gold,
            "archive": archive_id,
        }
        atomic_json(active_path, pinned)

        @cache
        def historical_evidence():
            return (
                published_evidence(pipelines.history.gold / "published", historical_gold)
                if historical_gold
                else None
            )

        @cache
        def legacy_proofs(family):
            return historical_evidence().proofs(max_rows=policy.read_max_rows, families={family})

        def certified(family, scope, identity, sources):
            history = historical_evidence()
            if history is None or not sources:
                return False
            ref = next((r for r in history.document["tables"] if r["name"] == "__lineage"), {})
            if "family_roots" in ref:
                part = history.index.find(ref["family_roots"].get(family), (family, *scope))
                candidates = (
                    [
                        loads(r["proof"])
                        for r in history._read_part("__lineage", part).to_pylist()
                        if r["key"] == identity
                    ]
                    if part
                    else []
                )
                history._fragments.pop("__lineage", None)
            else:
                candidates = legacy_proofs(family).get(family, {}).get(identity, [])
            return all(
                any(
                    p["source_table"] == q["source_table"]
                    and p["row_hash"] == q["row_hash"]
                    and p["source_version"] <= q["source_version"]
                    for q in candidates
                )
                for p in sources
            )

        for family in pending_families:
            try:
                fact, lineage, state = scoped_reconciliation.run(
                    reconciliation_root,
                    previous,
                    own,
                    family,
                    CONTRACTS[family].schema,
                    origins=tuple(origin for origin, _ in config.sources),
                    seconds=policy.window_seconds,
                    budget=policy.read_max_rows,
                    batch_size=policy.read_batch_rows,
                    certified=certified,
                    historical_id=historical_gold,
                    archive_id=archive_id,
                    archive_rejections=archive.manifest.get("rejections", {}).get(family, ())
                    if archive
                    else (),
                )
            except (IntegrityError, NativeIntegrityError) as exc:
                atomic_json(active_path, {**pinned, "blocked": str(exc)})
                raise
            incremental[family] = fact, lineage, 0
            reconciled[family] = {k: state[k] for k in ("examined", "peak_rows", "retained")}
    cases, scanned, logical_rows, materialized = {}, 0, 0, 0
    reused_catalogues = []
    has_mia_catalog = lane == "live" and MIA_DEFECT_FAMILY in silver_refs
    families = (*FAMILIES, MIA_DEFECT_FAMILY) if has_mia_catalog else FAMILIES
    prior_proofs = (
        previous.proofs(max_rows=policy.read_max_rows, families=set(families) - incremental.keys())
        if lane == "live" and previous
        else None
    )
    incremental_families = set(incremental)
    previous_names = {r["name"] for r in previous.manifest["tables"]} if previous else set()
    for family in families:
        view = views["operations" if family in OPERATIONS else "references"]
        if family in incremental:
            _, _, scanned_rows = incremental[family]
            rows, proofs = [], {}
        elif (
            lane == "live"
            and family not in OPERATIONS
            and previous
            and family in previous_names
            and "silver_refs" in previous.document
            and previous.document["archive"] == archive_id
            and previous.document["silver_refs"].get(family) == silver_refs.get(family)
        ):
            rows = previous.rows(family, max_rows=policy.read_max_rows)
            proofs, scanned_rows = (prior_proofs or {}).get(family, {}), 0
            reused_catalogues.append(family)
        else:
            result = view.rows(
                family, max_rows=policy.read_max_rows, batch_size=policy.read_batch_rows
            )
            if result.conflicts:
                raise IntegrityError("Gold input requires explicit cross-lane review")
            rows, proofs, scanned_rows = result.rows, result.lineages, len(result.rows)
        scanned += scanned_rows
        logical_rows += incremental[family][0]["rows"] if family in incremental else len(rows)
        materialized += len(rows)
        if scanned > policy.read_max_rows or materialized > policy.read_max_rows:
            raise IntegrityError(f"Gold source work exceeds its row budget while reading {family}")
        if family not in incremental:
            tables[family] = pa.Table.from_pylist(rows, schema=CONTRACTS[family].schema)
            lineages[family] = proofs
        controls = [
            confirmed_control(s, family)
            for s in snapshots
            if family in s.manifest.get("controls", {}) and (family not in OPERATIONS or s is own)
        ]
        cases[family] = [case for c in controls for case in c["cases"]]
        hashes = {
            h
            for s in snapshots
            for h in s.manifest["tables"].get(family, {}).get("rejected_hashes", [])
        }
        if archive:
            hashes.update(archive.manifest.get("rejections", {}).get(family, []))
        rejections[family] = sorted(hashes)
        for origin, _path in config.sources:
            relevant = [
                c for c in cases[family] if c["payload"].get("origen_fenix") in {None, origin}
            ]
            ref = own.manifest["tables"].get(family, {})
            row = {
                "source": family,
                "origin": origin,
                "estado": "READY"
                if controls and any(c["version"] is not None for c in controls)
                else "WAITING_INPUT",
                "reason_code": "MANUAL_REVIEW" if relevant else None,
                "quality_hash": digest(cases[family]),
                "last_successful_discovery": ref.get("owner_confirmed_at"),
            }
            if family == "LISTA_AR" and lane == "live":
                row["ar_event_source"] = True
                row["ar_review_intervals"] = ar_review_intervals(cases[family], origin)
            instants = (
                ()
                if lane == "live"
                else (
                    [
                        datetime.fromisoformat(stamp)
                        for part in incremental[family][0].get("parts", [])
                        if part["partition"][0] == origin
                        for stamp in part["time_bounds"]
                    ]
                    if family in incremental and "FECHA" in CONTRACTS[family].schema.names
                    else [
                        r["FECHA"] for r in rows if r.get("origen_fenix") == origin and "FECHA" in r
                    ]
                )
            )
            if instants:
                row.update(
                    covered_from=min(instants) - timedelta(seconds=policy.window_seconds),
                    covered_until=max(instants),
                )
            for control in controls:
                _apply_horizon(row, family, origin, control["meta"].get("observed_until"))
                if control is projections.get(family) or control["control_id"] == projections.get(
                    family, {}
                ).get("control_id"):
                    _apply_live(row, family, origin, control["meta"].get("live_until"))
            if family == "LISTA_AR" and lane == "live":
                row["ar_absence_pending"] = ar_blocked is None or origin in ar_blocked
            coverage.append(portable(row))
    assoc = [
        confirmed_control(s, "ASIGNACION_PRODUCCION_RAMAL")
        for s in snapshots
        if "ASIGNACION_PRODUCCION_RAMAL" in s.manifest.get("controls", {})
    ]
    published = [p["extra"]["association"] for p in assoc if p["extra"].get("association")]
    accepted_registry = registry(published)
    catalogs = [
        confirmed_control(s, "CATALOGO_PRODUCCIONES")["extra"]
        for s in snapshots
        if "CATALOGO_PRODUCCIONES" in s.manifest.get("controls", {})
    ]
    composition = {}
    for catalog in catalogs:
        for key, value in catalog.get("composition", {}).items():
            prior_production = composition.get(key)
            composition[key] = (
                {**value, "coverage": "REVIEW"}
                if prior_production is not None and prior_production != value
                else value
            )
    diagnostics = catalogs[0].get("diagnostics", {}) if catalogs else {}
    historical_closures = [
        c["manifest"]["MP9_CAMBIO_MODELO"]["historical_closures"]
        for c in catalogs
        if c.get("manifest", {}).get("MP9_CAMBIO_MODELO", {}).get("historical_closures")
    ]
    doc = {
        "confirmed_at": max(
            (r["confirmed_at"] for r in own.manifest["tables"].values()), default=None
        ),
        "row_budget": policy.read_max_rows,
        "lane": lane,
        "environment": config.environment,
        "plant": config.plant,
        "sources": [s.manifest["publication_id"] for s in snapshots],
        "archive": archive_id,
        "lineages": lineages,
        "rejections": rejections,
        "registry": accepted_registry,
        "lines": dict(config.line_by_origin),
        "association_cases": [c for p in assoc for c in p["cases"]],
        "bundle": {
            "contract": native.CONTRACT,
            "rule": native.RULE,
            "plant": config.plant,
            "topology_enabled": config.topology_enabled,
            "line_codes": dict(config.line_code_by_origin),
            "cases": cases,
            "catalog_composition": composition,
            "catalog_diagnostics": diagnostics,
            **({"historical_mp9_closures": historical_closures} if historical_closures else {}),
        },
        "coverage": coverage,
        "ar_attribution_rule": ar_attribution_rule,
        "mia_attribution_rule": mia_attribution_rule,
        "score_rule": SCORE_RULE,
        "ar_reference_controls": ar_controls,
    }
    window = None
    scopes = None
    recovery_stats: dict = {}
    empty_older_input = None
    if lane == "live":
        doc["ar_semantic_pin"] = semantic_ar_pin
        if coverage_owner is not None:
            doc["silver_coverage_root"] = coverage_owner.ref
        doc["ar_unit_rule"] = AR_UNIT_RULE
        doc["score_config_id"] = score_config_id
        full_families = OPERATIONS - incremental_families
        retained = bool(
            incremental_families and previous and previous.document.get("retained_live")
        )
        if full_families:
            retained = (
                retain_live(
                    pipelines,
                    tables,
                    doc,
                    previous=previous,
                    families=full_families,
                    previous_proofs=prior_proofs,
                )
                or retained
            )
        doc["retained_live"] = retained or any(s["retained"] for s in reconciled.values())
        horizon = _source_horizon(coverage)
        doc["coverage_rule"] = COVERAGE_RULE
        if horizon:
            window = (hour_holding(horizon)[0], horizon)
            for row in coverage:
                if row["source"] == "LISTA_AR" and row["origin"] in ar_discovered:
                    row["ar_discovered_through"] = min(
                        horizon, ar_discovered[row["origin"]]
                    ).isoformat()
            receipts = BlankReceipts(
                storage.gold / "inputs" / "coverage-slots-v2" / digest(own.manifest["identity"]),
                policy.window_seconds,
                persist=active is None and coverage_owner is None,
                read_existing=active is None,
            )
            if coverage_owner is None:
                # Gold can recover an older reconciliation pin. Never regress a newer receipt
                # index with capture acknowledgements belonging to a frozen Silver input.
                after = (
                    previous.document.get("receipt_cursor")
                    if previous
                    and previous.document.get("coverage_rule") == COVERAGE_RULE
                    and not previous.document.get("receipt_frozen")
                    and active is None
                    else None
                )
                receipt_cursor = (
                    min(cursor, after + min(512, max(256, policy.live_batch_files)))
                    if after is not None
                    else cursor
                )
                receipt_vector = digest(
                    [
                        receipt_cursor,
                        [
                            [
                                family,
                                slot_receipts(own, family),
                            ]
                            for family in sorted(SLOT_FAMILIES)
                        ],
                    ]
                )
                if (
                    active is not None
                    or previous is None
                    or (
                        previous.document.get("receipt_frozen")
                        or previous.document.get("receipt_vector") != receipt_vector
                    )
                ):
                    receipts.update(
                        *confirmed_blanks(
                            storage,
                            own,
                            policy,
                            receipts=receipts,
                            after=after,
                            through=receipt_cursor if active is None else None,
                        )
                    )
                doc["receipt_cursor"] = receipt_cursor
                doc["receipt_frozen"] = active is not None
                doc["receipt_vector"] = (
                    previous.document.get("receipt_vector")
                    if active is not None and previous
                    else receipt_vector
                )
            else:
                # The last legacy Silver pin still contains exact empty attestations.
                for family in SLOT_FAMILIES:
                    receipts.add_attestations(family, slot_receipts(own, family))
            observed = SlotCoverage(
                coverage,
                seconds=policy.window_seconds,
                indexed=incremental,
                tables=tables,
                index=previous.index if previous else None,
                receipts=receipts,
                owner=coverage_owner,
            )
            inherited = (
                {
                    (r["source"], r["origin"]): set(r.get("confirmed_slots", ()))
                    for r in previous.document.get("coverage", ())
                    if r.get("slot_seconds") == policy.window_seconds
                    and previous.document.get("silver_refs", {}).get(r["source"]) is not None
                    and previous.document["silver_refs"][r["source"]]
                    == silver_refs.get(r["source"])
                }
                if previous
                and (
                    active is None or own.manifest["publication_id"] in previous.document["sources"]
                )
                else {}
            )
            observed.prepare(window[0] - timedelta(hours=1), horizon, inherited=inherited)
            published = storage.gold / "published"
            if ar_categories is not None:
                from .live_hours import ar_pin

                doc["ar_categories"] = ar_categories
                doc["ar_blocked_origins"] = ar_blocked
                doc["ar_pin"] = ar_pin(doc, silver_refs)
            if has_publication(published):
                from .live_hours import (
                    RECOVERY_BATCH,
                    RECOVERY_MIN,
                    ar_revisions,
                    mp9_interval,
                    mp9_ownership_changes,
                    priority_band,
                    reason_names,
                    recover_closures,
                    retry_closures,
                )
                from .publications import Snapshot

                visible = Snapshot.open(published, require_gold_contract=True, scoped=True)
                epoch = live_epoch() if active is None else None
                recovery = previous
                if (
                    epoch is not None
                    and previous is not None
                    and visible.manifest["input_publication_id"] != previous.publication_id
                ):
                    # The prior input may have been saved just before a crash.
                    # Only the published input can advance the recovery cursor.
                    try:
                        recovery = Evidence.open(
                            published / "evidence",
                            visible.manifest["input_publication_id"],
                        )
                    except FileNotFoundError:
                        recovery = None
                if recovery is not previous:
                    _overlay_progress(storage, recovery)

                basis = recovery if recovery is not None else previous
                before = {}
                if basis is not None:
                    prior = basis.document
                    before = {
                        "coverage_rule": prior.get("coverage_rule"),
                        "coverage": prior.get("coverage", ()),
                        "ar_pin": prior.get("ar_pin"),
                        "ar_categories": digest(prior.get("ar_categories")),
                        "ar_attribution_rule": prior.get("ar_attribution_rule"),
                        "mia_attribution_rule": prior.get("mia_attribution_rule"),
                        "score_rule": prior.get("score_rule"),
                        "owners": prior.get("bundle", {}).get("catalog_composition", {}),
                        "composition": digest(prior.get("bundle", {}).get("catalog_composition")),
                        "registry": digest(prior.get("registry")),
                        "silver_refs": prior.get("silver_refs", {}),
                        "source_vector": prior.get("source_vector", []),
                        "index": basis.index,
                        "roots": {
                            ref["name"]: ref["parts_root"]
                            for ref in prior.get("tables", ())
                            if ref["name"] in SLOT_FAMILIES and "parts_root" in ref
                        },
                    }

                current_roots = {
                    family: ref["parts_root"]
                    for family, (ref, _, _) in incremental.items()
                    if family in SLOT_FAMILIES and "parts_root" in ref
                }
                revision_warnings: dict[str, int] = {}

                def observed_changes(scope, production, hour):
                    origin = production["origen_fenix"]
                    inherited = {}
                    slots = required_slots(hour.start, hour.cutoff, policy.window_seconds)
                    for row in before.get("coverage", ()):
                        family = row["source"]
                        if (
                            row.get("origin") != origin
                            or row.get("slot_seconds") != policy.window_seconds
                        ):
                            continue
                        known = set(row.get("confirmed_slots", ())).intersection(slots)
                        if not known:
                            continue
                        if (
                            before["silver_refs"].get(family) != silver_refs.get(family)
                            or family not in silver_refs
                        ):
                            old, new = before["roots"].get(family), current_roots.get(family)
                            if not old or not new:
                                continue
                            unchanged = set()
                            with suppress(OSError, ValueError, IntegrityError):
                                for slot in known:
                                    part = before["index"].find(old, (origin, slot))
                                    current = previous.index.find(new, (origin, slot))
                                    if part and current and part["hash"] == current["hash"]:
                                        unchanged.add(slot)
                            known = unchanged
                        inherited[family, origin] = known
                    if inherited:
                        observed.prepare(
                            hour.start, hour.cutoff, origin=origin, inherited=inherited
                        )
                    owner = production["id_produccion"]
                    affected = set()
                    if before and mp9_interval(
                        before["owners"].get(owner, {}), hour
                    ) != mp9_interval(composition.get(owner, {}), hour):
                        affected.update(("MIA", "AR", "ZC"))
                    if before.get("roots") and previous is not None:
                        affected.update(
                            revised_components(
                                before["roots"],
                                current_roots,
                                before["index"],
                                previous.index,
                                origin,
                                hour,
                                policy.window_seconds,
                                warnings=revision_warnings,
                            )
                        )
                    elif before:
                        for component, families in (
                            ("MIA", ("LISTA_RECH", "LISTA_DEFECTOS")),
                            ("ZC", ("CONT_ZC",)),
                        ):
                            if any(
                                before.get("silver_refs", {}).get(family) != silver_refs.get(family)
                                for family in families
                            ):
                                affected.add(component)
                    return affected

                def ar_observed(hour):
                    revision = doc.get("ar_scope_changes", {}).get(hour.identity)
                    return bool(revision and revision["after"] != digest([]))

                registry_hash = digest(accepted_registry)
                categories_hash = digest(ar_categories)

                def dependency_changed(scope, component):
                    reasons = reason_names(scope.get("reason_code"))
                    if before and before["coverage_rule"] != COVERAGE_RULE:
                        return True
                    if before and before["score_rule"] != SCORE_RULE:
                        return True
                    if (
                        component == "MIA"
                        and before
                        and before["mia_attribution_rule"] != mia_attribution_rule
                    ):
                        return True
                    owner = scope.get("id_produccion")
                    owner_changed = bool(before) and before["owners"].get(owner) != composition.get(
                        owner
                    )
                    prior_vector = before.get("source_vector") or []
                    prior_auxiliary = (
                        prior_vector[2][0]
                        if len(prior_vector) > 2
                        and isinstance(prior_vector[2], list)
                        and prior_vector[2]
                        else None
                    )
                    if owner_changed or (before and before.get("registry") != registry_hash):
                        return True
                    if component in {"AR", "ZC"} and prior_auxiliary != auxiliary_version[0]:
                        return True
                    if component == "AR":
                        if scope["period_end"] <= horizon and reasons & {
                            "CAPACITY_COVERAGE_GAP",
                            "ASSIGNED_CAPACITY_PENDING",
                        }:
                            return True
                        return bool(before) and (
                            before.get("ar_pin") != doc.get("ar_pin")
                            or before.get("ar_categories") != categories_hash
                            or before.get("ar_attribution_rule") != ar_attribution_rule
                        )
                    families = {
                        "MIA": ("LISTA_RECH", "LISTA_DEFECTOS", "SIP_MP9_DEFECTO_MIA"),
                        "ZC": ("CONT_ZC", "MP9_PARAM_MODELO", "SIP_NUMERO_GOTAS_SIMULTANEAS"),
                    }[component]
                    return (
                        any(
                            before.get("silver_refs", {}).get(f) != silver_refs.get(f)
                            for f in families
                        )
                        or (
                            component == "MIA"
                            and scope["period_end"] <= horizon
                            and reasons & {"MIA_REFERENCE_PENDING", "LISTA_RECH_BASE_MISSING"}
                        )
                        or (
                            component == "ZC"
                            and "ZC_TRANSITION_SAMPLE_UNRESOLVED" in reasons
                            and scope["period_end"] <= horizon
                        )
                    )

                doc["closed_hours"] = []
                changed = None
                if ar_categories is not None:
                    review = previous.document if previous is not None else {}
                    if "legacy_ar_categories" in review:
                        doc["legacy_ar_categories"] = review["legacy_ar_categories"]
                    doc["ar_window_cache"] = review.get("ar_window_cache", {})
                    if (
                        review.get("ar_pin") != doc["ar_pin"]
                        or review.get("ar_categories") != ar_categories
                        or review.get("ar_unit_rule") != AR_UNIT_RULE
                        or review.get("ar_attribution_rule") != ar_attribution_rule
                        or review.get("coverage_rule") != COVERAGE_RULE
                        or review.get("more_hourly_revisions")
                        or review.get("older_retry_scan")
                        or review.get("ar_review_waiting")
                    ):

                        def current_ar(bounds):
                            family = "LISTA_AR"
                            if family in incremental:
                                ref, _, _ = incremental[family]
                                try:
                                    arrow = _incremental_table(
                                        previous, family, ref, policy, bounds
                                    )
                                except EvidenceBytesMismatch as error:
                                    if not error.ref or _overlaps_fragment(
                                        family, error.ref, window
                                    ):
                                        raise
                                    get_logger().warning(
                                        "gold_ar_comparison_deferred", fragment=error.uri
                                    )
                                    return None
                            else:
                                arrow = tables[family].filter(
                                    operational_expression(family, bounds)
                                )
                            context = {
                                name: table
                                for name, table in tables.items()
                                if name not in OPERATIONS
                            }
                            for name in OPERATIONS:
                                context[name] = (
                                    arrow
                                    if name == family
                                    else pa.Table.from_batches([], schema=CONTRACTS[name].schema)
                                )
                            decisions = attribution(doc, context)["observation_assignments"]
                            return arrow.to_pylist(), decisions.to_pylist()

                        changed = ar_revisions(
                            storage.gold, visible, doc, current_ar, horizon, policy.read_max_rows
                        )
                waiting = []
                invalidations = []
                # Once the T0 planner is enabled it owns all ordinary retries,
                # including legacy Silver pins. Only AR diffs have a separate path.
                event_revisions_only = epoch is not None
                same_cut = (
                    same_inputs
                    and recovery is previous
                    and horizon == window[0] + timedelta(hours=1)
                )
                retries = (
                    []
                    if event_revisions_only and changed is None and not same_cut
                    else retry_closures(
                        visible,
                        coverage,
                        horizon,
                        policy.read_max_rows,
                        closed=doc["closed_hours"],
                        ar_changed=changed,
                        waiting=waiting,
                        invalidate=invalidations,
                        prepare=observed.prepare,
                        ar_observed=ar_observed,
                        ar_only=event_revisions_only,
                        same_cut=same_cut,
                    )
                )
                positions: dict = {}
                from .force_recalc import load_progress, read_request, select_hours

                force_request = read_request(storage.exchange)
                force_progress = (
                    load_progress(storage.gold, force_request) if force_request else None
                )
                budget = (
                    RECOVERY_MIN
                    if force_progress and not force_progress["complete"]
                    else RECOVERY_BATCH
                )
                recovery_stats["budget"] = budget
                first_hour = None
                if epoch is not None:
                    first_hour = epoch.replace(minute=0, second=0, microsecond=0)
                    acknowledged = recovery.document if recovery else {}
                    state, bounds = priority_band(
                        None if resume_legacy else acknowledged.get("priority_recovery"),
                        first_hour=first_hour,
                        current_hour=window[0],
                        previous_cut=_source_horizon(acknowledged.get("coverage", [])),
                        cutoff=horizon,
                        slot_seconds=policy.window_seconds,
                        changed=acknowledged.get("source_vector") != vector,
                    )
                    diagnostic = recovery_stats["priority"] = {
                        "start": state["start"],
                        "end": state["end"],
                        "cursor": state.get("before", state["end"]),
                        "after": state.get("after"),
                        "selected": 0,
                    }

                    # The priority band and the T0 sweep can meet. Probe a shared
                    # slice once, then page the merged candidates with each cursor.
                    from . import boundaries
                    from . import context as production_context

                    catalog = tables["CATALOGO_PRODUCCIONES"].to_pylist()
                    hot = auxiliary_tables.get("hot_rejection_evidence")
                    starts, _ = boundaries.derive(
                        catalog,
                        hot.to_pylist() if hot is not None else [],
                        doc["bundle"].get("physical_links", []),
                    )
                    owners, _ = production_context.productions(
                        catalog,
                        production_context.catalog_mp9(
                            tables["MP9_CAMBIO_MODELO"].to_pylist(), doc["bundle"]
                        ),
                        tables["SIP_MODELO"].to_pylist(),
                        tables["SIP_MAQUINA_MOLDEO"].to_pylist(),
                        starts,
                    )
                    previous_composition = before.get("owners", {})
                    owner_invalidations, mp9_retries, mp9_after = mp9_ownership_changes(
                        visible,
                        owners,
                        previous_composition,
                        composition,
                        policy.read_max_rows,
                        after=(recovery.document.get("mp9_retry_after") if recovery else None),
                        until=window[1] if window else horizon,
                    )
                    probes = {}

                    def eligible_hours(interval, after, stats):
                        key = (interval, tuple(after or ()))
                        if key not in probes:
                            counts = {}
                            rows = recover_closures(
                                visible,
                                coverage,
                                interval,
                                policy.read_max_rows,
                                prepare=observed.prepare,
                                dependency_changed=dependency_changed,
                                observed_changes=observed_changes,
                                productions=owners,
                                has_observations=observed.observable_components,
                                after=after,
                                telemetry=counts,
                                positions=positions,
                                newest_first=True,
                            )
                            probes[key] = rows, counts
                        rows, counts = probes[key]
                        stats.update(counts)
                        return rows

                    recent_start = max(first_hour, window[0] - timedelta(hours=7))
                    # Live covers a bounded window. Only older work is paginated.
                    recent = recovery_stats["recent"] = {}
                    candidates = (
                        eligible_hours((recent_start, window[0]), None, recent)
                        if recent_start < window[0]
                        and (
                            not same_inputs
                            or resume_legacy
                            or recovery is not previous
                            or acknowledged.get("recent_retry_after")
                        )
                        else []
                    )
                    priority = _newest_closures([*candidates, *retries])
                    recent["selected"] = len(priority)
                    recent["deferred"] = max(0, len(priority) - budget)
                    if len(priority) > budget:
                        priority = priority[:budget]
                        doc["more_hourly_revisions"] = True
                    recovery_stats["budget"] = budget
                    previous_cut = (
                        _source_horizon(previous.manifest["coverage"])
                        if previous is not None
                        else None
                    )
                    live_first = bool(
                        window
                        and previous_cut is not None
                        and horizon - previous_cut
                        > timedelta(seconds=max(policy.window_seconds * 6, 1800))
                    )
                    if live_first:
                        current = [
                            row for row in priority if datetime.fromisoformat(row[1]) >= window[0]
                        ]
                        if len(current) < len(priority):
                            doc["deferred_closures"] = len(priority) - len(current)
                            priority = current
                            doc["more_hourly_revisions"] = True
                            doc["live_priority"] = "P1"
                        bounds = None
                    reserved = RECOVERY_MIN if first_hour < recent_start else 0
                    if bounds and bounds[1] > recent_start:
                        state.pop("after", None)
                        start = datetime.fromisoformat(state["start"])
                        upper = max(start, recent_start)
                        state["before"] = upper.isoformat()
                        bounds = (
                            (max(start, upper - timedelta(hours=4)), upper)
                            if start < upper
                            else None
                        )
                    room = budget - reserved - len(priority)
                    if bounds is not None and room > 0:
                        diagnostic["slice"] = [instant.isoformat() for instant in bounds]
                        candidates = eligible_hours(bounds, state.get("after"), diagnostic)
                        page, next_after = _recovery_page(candidates, room)
                        priority.extend(page)
                        diagnostic["selected"] = len(page)
                        diagnostic["deferred"] = len(candidates) - len(page)
                        blocked = diagnostic["discarded"]
                        state["blocked"] = bool(
                            state.get("blocked")
                            or diagnostic["silver"]
                            or blocked["DEPENDENCY_UNCHANGED"]
                            or blocked["AMBIGUOUS_PRODUCTION"]
                        )
                        if next_after is not None:
                            state["before"] = bounds[1].isoformat()
                            state["after"] = next_after
                        else:
                            state["before"] = bounds[0].isoformat()
                            state.pop("after", None)
                    doc["priority_retry_scan"] = bool(
                        state.get("before", state["end"]) > state["start"]
                    )
                    diagnostic["next_cursor"] = state.get("before", state["end"])
                    doc["priority_recovery"] = state
                    doc["recovery_scan"] = True
                else:
                    priority = _newest_closures(retries)
                    owner_invalidations, mp9_retries, mp9_after = [], [], None
                merged = _newest_closures([*priority, *mp9_retries])
                if window and len(merged) > budget:
                    merged = merged[:budget]
                    doc["more_hourly_revisions"] = True
                doc["retry_closures"] = merged
                doc["owner_invalidations"] = owner_invalidations
                if mp9_after:
                    doc["mp9_retry_after"] = mp9_after
                    doc["more_hourly_revisions"] = True
                doc["ar_invalidations"] = invalidations[:12]
                doc["ar_review_waiting"] = bool(
                    waiting
                    or (changed is None and previous and previous.document.get("ar_review_waiting"))
                )
                if len(invalidations) > 12:
                    doc["more_hourly_revisions"] = True
                if first_hour is not None:
                    fence = window[0] - timedelta(hours=7)
                    cursor = (
                        recovery.document.get("older_retry_before")
                        if recovery
                        and not resume_legacy
                        # Revisit slices already passed by the old ZC attribution rule.
                        and not (
                            ar_attribution_rule == "ar-reference-scope-v2"
                            and recovery.document.get(
                                "older_retry_attribution_rule",
                                recovery.document.get("ar_attribution_rule"),
                            )
                            == "ar-reference-scope-v1"
                        )
                        and (
                            coverage_owner is None
                            or recovery.document.get("coverage_rule") == COVERAGE_RULE
                        )
                        else None
                    )
                    upper = min(fence, datetime.fromisoformat(cursor)) if cursor else fence
                    # Retain the vector at the *start* of this pass. Later arrivals
                    # never rewind it, and cannot be mistaken for an already checked pass.
                    vector_hash = _RECOVERY_VERSION + digest(
                        [
                            vector,
                            ar_attribution_rule,
                            mia_attribution_rule,
                            SCORE_RULE,
                            ar_categories,
                            score_config_id,
                            COVERAGE_RULE,
                            [
                                (r["origin"], r.get("ar_discovered_through"))
                                for r in coverage
                                if r["source"] == "LISTA_AR"
                            ],
                        ]
                    )
                    pass_vector = acknowledged.get("older_retry_vector") if cursor else None
                    if upper <= first_hour:
                        if recovery and pass_vector == vector_hash:
                            doc.update(
                                (key, recovery.document[key])
                                for key in _OLDER_PROGRESS_KEYS
                                if key in recovery.document
                            )
                        else:
                            upper = fence
                            pass_vector = None
                    if not pass_vector or not pass_vector.startswith(_RECOVERY_VERSION):
                        pass_vector = vector_hash
                    lower = max(first_hour, upper - timedelta(hours=4))
                    historical = recovery_stats["historical"] = {"cursor": cursor}
                    if lower < upper:
                        historical["slice"] = [lower.isoformat(), upper.isoformat()]
                        older_changed = (
                            ar_revisions(
                                storage.gold,
                                visible,
                                doc,
                                current_ar,
                                horizon,
                                policy.read_max_rows,
                                bounds=(lower, upper),
                                warnings=revision_warnings,
                            )
                            if changed is not None
                            else None
                        )
                        old_invalidations = []
                        old = (
                            []
                            if older_changed is None
                            else retry_closures(
                                visible,
                                coverage,
                                horizon,
                                policy.read_max_rows,
                                older=(lower, upper),
                                ar_changed=older_changed,
                                prepare=observed.prepare,
                                invalidate=old_invalidations,
                                ar_only=True,
                                ar_observed=ar_observed,
                            )
                        )
                        # Old work has its own small allocation after the current hour.
                        after = None
                        if cursor == upper.isoformat() and recovery is not None:
                            after = recovery.document.get("older_retry_after")
                        discovered = eligible_hours((lower, upper), after, historical)
                        candidates = _newest_closures(
                            [*discovered, *old], after=after, scheduled=doc["retry_closures"]
                        )
                        old_limit = budget - len(doc["retry_closures"])
                        selected, next_after = _recovery_page(candidates, old_limit, positions)
                        doc["retry_closures"] = _newest_closures(
                            [*doc["retry_closures"], *selected]
                        )
                        doc["ar_invalidations"].extend(old_invalidations[:RECOVERY_BATCH])
                        more_old = next_after is not None or len(old_invalidations) > RECOVERY_BATCH
                        doc["older_retry_before"] = (upper if more_old else lower).isoformat()
                        historical.update(
                            eligible=len(candidates),
                            selected=len(selected),
                            deferred=len(candidates) - len(selected),
                            ar_invalidations=min(RECOVERY_BATCH, len(old_invalidations)),
                            next_cursor=doc["older_retry_before"],
                        )
                        if more_old:
                            if next_after is not None:
                                doc["older_retry_after"] = next_after
                            elif after is not None:
                                doc["older_retry_after"] = after
                        doc["older_retry_scan"] = (
                            more_old or lower > first_hour or pass_vector != vector_hash
                        )
                        doc["older_retry_attribution_rule"] = ar_attribution_rule
                        doc["older_retry_vector"] = pass_vector
                        if recovery is not None and not (
                            doc["retry_closures"] or doc["ar_invalidations"]
                        ):
                            empty_older_input = recovery.publication_id
                        if more_old:
                            doc["more_hourly_revisions"] = True
                    if revision_warnings:
                        recovery_stats["unavailable_revision_evidence"] = revision_warnings
                if force_request and force_progress and not force_progress["complete"]:
                    forced, page = select_hours(
                        visible,
                        coverage,
                        force_request,
                        force_progress,
                        prepare=observed.prepare,
                        dependency_changed=dependency_changed,
                        first_hour=first_hour,
                        horizon=horizon,
                        budget_rows=policy.read_max_rows,
                    )
                    # Append to the ordinary plan after paging it, never truncate a page
                    # whose resume cursor has already moved.
                    doc["retry_closures"] = _newest_closures([*doc["retry_closures"], *forced])
                    doc["force_score_recalc"] = page
                    doc["recovery_scan"] = True
                    recovery_stats["force_score_recalc"] = {
                        "selected": len(forced),
                        "deferred": len(page["blocked"]),
                        "slice_start": page.get("slice_start"),
                    }
                if doc["retry_closures"]:
                    recalculated = {
                        Window(
                            identity,
                            "HOUR",
                            datetime.fromisoformat(start),
                            datetime.fromisoformat(end),
                            datetime.fromisoformat(target),
                        ).identity
                        for identity, start, end, target in doc["retry_closures"]
                    }
                    doc["closed_hours"] = [
                        key for key in doc["closed_hours"] if key not in recalculated
                    ]
                    doc["ar_invalidations"] = [
                        row for row in doc["ar_invalidations"] if row[0] not in recalculated
                    ]
                # Empty pages move only the cursor of the committed evidence.
                # Never advance past work saved before a crash but not published.
                if (
                    same_inputs
                    and recovery is previous
                    and previous is not None
                    and visible.manifest["input_publication_id"] == previous.publication_id
                    and first_hour is not None
                    and not doc.get("force_score_recalc")
                    and not doc["retry_closures"]
                    and not doc["ar_invalidations"]
                    and not doc.get("more_hourly_revisions")
                    and not doc.get("ar_review_waiting")
                    and not doc.get("ar_scope_changes")
                    and not previous.document.get("more_hourly_revisions")
                ):
                    progress = {key: doc[key] for key in _PROGRESS_KEYS if key in doc}
                    if any(
                        previous.document.get(k) != doc.get(k)
                        for k in _PROGRESS_KEYS
                        if k != "silver_read"
                    ):
                        progress["silver_read"] = {
                            **previous.document.get("silver_read", {}),
                            "hour_recovery": recovery_stats,
                        }
                        atomic_json(_progress_file(storage, previous.publication_id), progress)
                        for key in _PROGRESS_KEYS:
                            previous.document.pop(key, None)
                        previous.document.update(progress)
                    release_stale_inputs(storage)
                    return previous
            observed.finalize(horizon)
        if incremental:
            scopes = _materialize(
                previous,
                incremental,
                policy,
                window,
                doc,
                recovery_stats,
                tables,
                policy.read_max_rows - materialized,
            )
            materialized += sum(tables[f].num_rows for f in incremental)
        evidence_decoded = (
            sum(
                counts["rows_decoded"] + counts["repair_rows"]
                for counts in previous.read_stats.values()
            )
            if previous
            else 0
        )
        if scanned + evidence_decoded > policy.read_max_rows:
            raise IntegrityError("Gold export exceeds its decoded work budget")
        if horizon:
            evidence = recent_relations(
                storage, policy, config.encoding, horizon, dict(config.sources)
            )
            if evidence:
                apply_series_handover(doc, tables, evidence, window, policy.window_seconds)
        doc["attribution_window"] = portable(window)
        doc.setdefault("series_handover_scopes", [])
        doc["silver_refs"] = silver_refs
        doc["fragment_lineage"] = policy.window_seconds
        doc["silver_read"] = {
            "hour_recovery": recovery_stats,
            "incremental": bool(incremental_families),
            "fragment_incremental_families": sorted(incremental),
            "lineage_bootstrap": bool(migrating),
            "full_read_families": sorted(full_families),
            "reconciliation": reconciled,
            "rows": scanned,
            "decoded_evidence_rows": evidence_decoded,
            "materialized_rows": materialized,
            "logical_rows": logical_rows,
            "index_pages_read": previous.index.pages_read if previous else 0,
            "index_pages_written": previous.index.pages_written if previous else 0,
            "referenced_operational_rows": sum(ref["rows"] for ref, _, _ in incremental.values()),
            "reused_catalogues": reused_catalogues,
            "previous_evidence_reads": dict(previous.read_stats) if previous else {},
        }
    tables.update(attribution(doc, tables, window=scopes or window))
    tables.update(auxiliary_tables)
    doc["bronze_cursor"] = cursor
    doc["source_vector"] = vector
    for family in incremental:
        del tables[family]
    progress = {key: doc.pop(key) for key in _PROGRESS_KEYS if key in doc} if lane == "live" else {}

    def publish_progress(identity):
        if progress:
            atomic_json(_progress_file(storage, identity), progress)
            if empty_older_input is not None and empty_older_input != identity:
                _record_empty_older_page(storage, empty_older_input, progress)

    evidence = save(
        storage.gold / "inputs",
        doc,
        tables,
        window_seconds=policy.window_seconds if lane == "live" else None,
        reuse=previous if lane == "live" else None,
        fact_refs=(ref for ref, _, _ in incremental.values()),
        lineage_refs=(part for _, parts, _ in incremental.values() for part in parts),
        before_pointer=publish_progress if lane == "live" else None,
    )
    if progress:
        evidence.document.update(progress)
    release_stale_inputs(storage)
    return evidence


def release_stale_inputs(storage) -> tuple[int, int, int]:
    """Remove input files no longer needed to calculate, publish, or recover.

    Keeps the current generation, the previous one, a reader pin, the published
    input, a pending operation and an open reconciliation base. A pin that
    cannot be read blocks deletion. Automatic cleanup stays off until
    FENIX_RELEASE=apply, and each pass unlinks at most 200 files.
    """
    from .common import IntegrityError, read_json
    from .evidence import automatic_release
    from .publications import envelope

    root = storage.gold
    published = root / "published"
    keep: set[str] = set()
    if has_publication(published):
        try:
            _, manifest = envelope(published)
        except (OSError, ValueError, IntegrityError):
            return (0, 0, 0)
        pinned = manifest.get("input_publication_id")
        if isinstance(pinned, str):
            keep.add(pinned)
    operations = published / "operations"
    if operations.is_dir():
        for path in sorted(operations.glob("*.json")):
            try:
                operation = read_json(path)
            except (OSError, ValueError, IntegrityError):
                return (0, 0, 0)
            if operation.get("state") == "ACKNOWLEDGED":
                continue
            pinned = operation.get("input_publication_id")
            if not isinstance(pinned, str):
                return (0, 0, 0)
            keep.add(pinned)
    active = root / "checkpoint" / "reconciliation" / "active.json"
    if active.is_file():
        try:
            pinned = read_json(active).get("base")
        except (OSError, ValueError, IntegrityError):
            return (0, 0, 0)
        if not isinstance(pinned, str):
            return (0, 0, 0)
        keep.add(pinned)
    if not (root / "inputs" / "current.json").is_file():
        return (0, 0, 0)
    try:
        return automatic_release(root / "inputs", keep)
    except IntegrityError:
        return (0, 0, 0)


def cutoff(evidence):
    """Industrial cutoff follows the latest confirmed Fenix block, even if stale."""
    horizon = _source_horizon(evidence.manifest["coverage"])
    if horizon is None:
        raise IntegrityError("Gold needs a confirmed source horizon")
    return horizon


def _source_horizon(coverage):
    """Newest stored data. A stale live cursor does not hide a later covered cursor."""
    instants = []
    for row in coverage:
        if row.get("source") not in OPERATIONS:
            continue
        stamps = [
            datetime.fromisoformat(row[name])
            for name in ("live_until", "covered_until")
            if row.get(name)
        ]
        if stamps:
            instants.append(max(stamps))
    return max(instants, default=None)


def published_evidence(root, publication_id=None):
    from .evidence import Evidence
    from .publications import Snapshot

    snapshot = Snapshot.open(root, publication_id=publication_id, require_gold_contract=True)
    descriptor = next(
        d for d in snapshot.manifest["dependencies"] if d.get("kind") == "independent-input"
    )
    return Evidence.open(root / "evidence", descriptor["evidence_id"])


def retain_live(
    pipelines, tables, document, *, previous=None, families=OPERATIONS, previous_proofs=None
):
    """Keep previously published live facts until historical Gold proves their copy."""
    from ingesta_delta_lake.pipeline_rows import business_key, review_hash

    from .evidence import Evidence

    root, budget = pipelines.live.gold / "inputs", pipelines.policy.read_max_rows
    if not (root / "current.json").exists():
        return False
    previous = previous or Evidence.open(root)
    proofs = previous.proofs(max_rows=budget) if previous_proofs is None else previous_proofs
    historical = None
    with suppress(OSError, ValueError, StopIteration):
        historical = published_evidence(pipelines.history.gold / "published")
    copied = historical.proofs(max_rows=budget, families=families) if historical else {}
    retained = False
    for family in families:
        table = previous.table(family, max_rows=budget)
        current = {business_key(family, r): r for r in tables[family].to_pylist()}
        for row in table.to_pylist():
            key = business_key(family, row)
            if key in current or review_hash(family, row) in document["rejections"][family]:
                continue
            old = proofs.get(family, {}).get(key, [])
            confirmed = copied.get(family, {}).get(key, [])
            if old and all(
                any(
                    p["source_table"] == q["source_table"]
                    and p["source_version"] <= q["source_version"]
                    and p["row_hash"] == q["row_hash"]
                    for q in confirmed
                )
                for p in old
            ):
                continue
            retained = True
            current[key] = row
            document["lineages"].setdefault(family, {})[key] = old
        if len(current) > budget:
            raise IntegrityError("Unconfirmed Gold archive exceeds its explicit row budget")
        tables[family] = pa.Table.from_pylist(list(current.values()), schema=tables[family].schema)
    return retained
