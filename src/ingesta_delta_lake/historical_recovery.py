"""Recover original Fenix CSVs from an extra historical directory into Live stores."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import portalocker

from .common import CaptureError, ConfigurationError, IntegrityError, canonical, digest
from .pipeline_intake import Candidate, Intake, classify_name
from .runtime import atomic_json
from .sources import SILVER_EXPORTS, Snapshot, capture
from .workers import PHASES, run_phase

SETTING = "historical_recovery"
ACTIVE_STATES = ("CAPTURED", "HANDLED", "WAITING_REVIEW", "WAITING_RETRY", "LOT_WAIT")
FORCE_START = datetime(2026, 12, 13, 0, 0, 0)
FORCE_ASSOCIATIONS = "FENIX_FORCE_ASSOCIATION_RECALC"
FORCE_REQUEST = "force_score_recalc.json"


def recovery_sources(root: Path, origins: tuple[str, ...]) -> tuple[tuple[str, Path], ...]:
    """Map DANTA-like roots: one folder per line, CSVs directly inside."""
    root = Path(root)
    if not root.is_dir():
        raise ConfigurationError(f"Directorio histórico inexistente: {root}")
    found = []
    for origin in origins:
        folder = root / origin
        if folder.is_dir():
            found.append((origin, folder.resolve()))
    if not found:
        raise ConfigurationError("El directorio histórico no contiene carpetas de línea conocidas")
    return tuple(found)


def discover_recovery(sources) -> tuple[list[Candidate], list[dict]]:
    candidates, errors = [], []
    for origin, folder in sources:
        try:
            with os.scandir(folder) as entries:
                names = sorted(
                    entry.name for entry in entries if entry.name.lower().endswith(".csv")
                )
        except OSError as exc:
            errors.append({"origin": origin, "path": str(folder), "error": str(exc)})
            continue
        for name in names:
            candidate, error = classify_name(origin, folder, name)
            if candidate:
                candidates.append(candidate)
            if error:
                errors.append(error)
    candidates.sort(key=lambda item: (item.producer_time or "", item.origin, item.path.name))
    return candidates, errors


def _delivery(origin, family, sha, stamp):
    # Identical empty exports at different cuts are distinct coverage receipts.
    return (
        origin,
        family,
        sha,
        stamp if family in {"LISTA_RECH", "CONT_ZC", "LISTA_DEFECTOS", "LISTA_AR"} else None,
    )


def _known_hashes(intake):
    known, incorporated = {}, set()
    for origin, family, sha, state, descriptor in intake.db.execute(
        "SELECT origin, family, sha256, state, descriptor FROM inputs ORDER BY rowid"
    ):
        snapshot = Snapshot(**json.loads(descriptor))
        known[(origin, sha)] = snapshot
        if state in ACTIVE_STATES:
            incorporated.add(_delivery(origin, family, sha, snapshot.producer_time))
    return known, incorporated


def _source_families():
    return tuple(family for phase in PHASES for family in phase if family in SILVER_EXPORTS)


def _capture_missing(worker, intake, candidates, known, incorporated, counts, limit):
    captured = 0
    while captured < limit:
        item = next(candidates, None)
        if item is None:
            break
        if item.clock and item.clock < FORCE_START:
            counts["before_start"] += 1
            continue
        path = str(item.path)
        latest = intake.db.execute(
            "SELECT sha256 FROM inputs WHERE source_path=? ORDER BY rowid DESC LIMIT 1",
            (path,),
        ).fetchone()
        try:
            with item.path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError as exc:
            intake.failure(item.path, str(exc))
            counts["failed"] += 1
            continue
        if latest and latest[0] == digest:
            counts["skipped_path"] += 1
            continue
        if _delivery(item.origin, item.family, digest, item.producer_time) in incorporated:
            counts["skipped_hash"] += 1
            continue
        try:
            snapshot = capture(
                replace(
                    worker.source,
                    family=item.family,
                    stable_wait_seconds=worker.policy.stable_wait_seconds,
                    capture_attempts=worker.policy.capture_attempts,
                    max_file_bytes=worker.policy.max_file_bytes,
                ),
                item.origin,
                item.path,
                item.producer_time,
                known=known,
            )
        except (OSError, CaptureError, IntegrityError) as exc:
            intake.failure(item.path, str(exc))
            counts["failed"] += 1
            continue
        intake.remember(item.family, snapshot)
        known[(snapshot.origin, snapshot.sha256)] = snapshot
        incorporated.add(
            _delivery(snapshot.origin, item.family, snapshot.sha256, snapshot.producer_time)
        )
        counts["captured"] += 1
        captured += 1
    return captured


def _run_family(worker, intake, family, ids, processing_window=None):
    cfg = replace(
        worker.source,
        family=family,
        intake_ids=ids,
        scheduled_lot_attempt=intake.lots.managed(ids) if ids else False,
        processing_window=processing_window,
        reviews_only=False,
        **worker.archive_context,
    )
    if ids:
        intake.lots.claim(ids, worker.policy, datetime.now(UTC))
    try:
        result, seconds = worker.transform(cfg, run_phase)
    except (OSError, CaptureError, IntegrityError) as exc:
        result, seconds = (
            {"status": "FAILED", "error_type": type(exc).__name__, "error": str(exc)},
            0,
        )
    if (
        ids
        and result.get("status") in {"APPLIED", "NO_CHANGE"}
        and result.get("source_files", 0) < len(ids)
    ):
        # No blanket receipt if the transformer did not consume the full selection.
        # Retry individually to get the exact acknowledgements.
        result = {
            **result,
            "status": "FAILED",
            "error_type": "IncompleteSelection",
            "error": "Unconfirmed historical captures",
        }
    worker.record(intake, cfg, result, seconds)
    return result


def _pending_inputs(intake):
    return intake.db.execute(
        """SELECT family,origin,input_id,state FROM inputs
           WHERE state != 'HANDLED' AND (producer_time IS NULL OR producer_time >= ?)
           ORDER BY family,origin,producer_time,rowid""",
        (FORCE_START.date().isoformat(),),
    ).fetchall()


def _process_sources(worker, intake, batch):
    groups = {}
    for family, origin, identity, state in _pending_inputs(intake):
        if state == "CAPTURED":
            groups.setdefault((family, origin), []).append(identity)
    processed = {}

    def process(family, ids):
        result = _run_family(worker, intake, family, ids)
        remaining = tuple(
            row[0]
            for row in intake.db.execute(
                "SELECT input_id FROM inputs WHERE state='CAPTURED' "
                "AND input_id IN (SELECT value FROM json_each(?))",
                (canonical(ids),),
            )
        )
        processed[family] += intake.db.execute(
            "SELECT COUNT(*) FROM inputs WHERE state='HANDLED' "
            "AND input_id IN (SELECT value FROM json_each(?))",
            (canonical(ids),),
        ).fetchone()[0]
        # Split failed data batches only. Deferred lots stay with their existing retry owner.
        if (
            len(remaining) > 1
            and (result.get("status") == "FAILED" or result.get("remaining_versions"))
            and result.get("error_type") != "DependencyPending"
        ):
            mid = len(remaining) // 2
            process(family, remaining[:mid])
            process(family, remaining[mid:])

    for family in _source_families():
        processed[family] = 0
        for (name, _), group in groups.items():
            if name == family:
                for i in range(0, len(group), batch):
                    process(family, tuple(group[i : i + batch]))
    return processed


def _mandatory_window(worker):
    now = datetime.now(ZoneInfo(worker.policy.timezone)).replace(tzinfo=None)
    end = worker.policy.source_window(now).end
    return FORCE_START.isoformat(), end.isoformat()


def _publish_force_scores(worker, window):
    origins = [origin for origin, _ in worker.source.sources]
    request = {
        "schema": "force-score-recalc-v1",
        "request_id": digest(["force-score-recalc-v1", window[0], window[1], origins]),
        "start": window[0],
        "end": window[1],
        "origins": origins,
        "reuse_prior_results": False,
    }
    atomic_json(worker.storage.exchange / FORCE_REQUEST, request)
    return request


def _process_derived(worker, intake, processing_window):
    pending = {}
    previous = os.environ.get(FORCE_ASSOCIATIONS)
    os.environ[FORCE_ASSOCIATIONS] = "1"
    try:

        def derive(family, window=None):
            result = _run_family(worker, intake, family, (), window)
            if (
                result.get("status") in {"APPLIED", "NO_CHANGE"}
                and result.get("complete", True)
                and not result.get("publication_error")
                and not result.get("remaining_versions")
            ):
                return
            if (
                window
                and result.get("status") == "FAILED"
                and result.get("error_type") != "DependencyPending"
            ):
                left, right = map(datetime.fromisoformat, window)
                if right - left > timedelta(hours=1):
                    mid = left + timedelta(hours=max(1, (right - left) // timedelta(hours=2)))
                    derive(family, (mid.isoformat(), window[1]))
                    derive(family, (window[0], mid.isoformat()))
                    return
            key = family if not window else f"{family}:{window[0]}..{window[1]}"
            pending[key] = (
                result.get("publication_error")
                or result.get("error")
                or result.get("status")
                or "UNCONFIRMED"
            )

        derive("CATALOGO_PRODUCCIONES")
        left, right = map(datetime.fromisoformat, processing_window)
        # No observation contract has been published yet. Run the physical phase
        # once and retain the whole range for the missing assignment inputs.
        from .association_storage import OBSERVATION_SOURCES

        if not any(
            replace(worker.source, family=f).control_path.exists() for f in OBSERVATION_SOURCES
        ):
            derive("ASIGNACION_PRODUCCION_RAMAL", processing_window)
            pending.setdefault("ASIGNACION_PRODUCCION_RAMAL", "NO_OBSERVATION_SOURCES")
            return pending
        while left < right:
            start = max(left, right - timedelta(hours=24))
            derive("ASIGNACION_PRODUCCION_RAMAL", (start.isoformat(), right.isoformat()))
            right = start
    finally:
        if previous is None:
            os.environ.pop(FORCE_ASSOCIATIONS, None)
        else:
            os.environ[FORCE_ASSOCIATIONS] = previous
    return pending


def recover_history(
    worker,
    recovery_root,
    *,
    include_live_sources=True,
    turns=0,
    batch_files=None,
):
    """Capture and process historical CSVs into the live stores without resetting checkpoints."""
    if worker.lane != "live":
        raise IntegrityError("La recuperación histórica escribe únicamente en los almacenes Live")
    origins = tuple(origin for origin, _ in worker.source.sources)
    sources = list(recovery_sources(Path(recovery_root), origins))
    if include_live_sources:
        sources.extend(worker.source.sources)
    worker.prepare()
    batch = batch_files or worker.policy.live_batch_files
    report = {
        "recovery_root": str(Path(recovery_root)),
        "captured": 0,
        "before_start": 0,
        "skipped_path": 0,
        "skipped_hash": 0,
        "failed": 0,
        "processed": {},
        "discovery_errors": [],
        "complete": False,
        "turns": 0,
        "derived_pending": {},
    }
    lock = worker.storage.checkpoint / "worker.lock"
    with portalocker.Lock(str(lock), mode="a", timeout=0):
        with closing(
            Intake(worker.source.intake_path, lane="live", identity=worker.identity)
        ) as intake:
            state = json.loads(intake.setting(SETTING) or "{}")
            done_turns = int(state.get("turns") or 0)
            candidates, errors = discover_recovery(sources)
            report["discovery_errors"] = errors
            report["discovered"] = len(candidates)
            known, incorporated = _known_hashes(intake)
            stream = iter(candidates)
            while True:
                progressed = _capture_missing(
                    worker, intake, stream, known, incorporated, report, batch
                )
                if progressed:
                    intake.publish_captures(worker.storage.exchange, limit=batch)
                    intake.lots.publish(worker.storage)
                done_turns += 1
                report["turns"] = done_turns
                if progressed < batch or (
                    turns and done_turns - int(state.get("turns") or 0) >= turns
                ):
                    break
            report["processed"] = _process_sources(worker, intake, batch)
            report["pending_files"] = len(_pending_inputs(intake))
            report["sources_complete"] = not (
                progressed == batch or errors or report["failed"] or report["pending_files"]
            )
            if progressed < batch:
                window = _mandatory_window(worker)
                report["derived_pending"] = _process_derived(worker, intake, window)
                report["force_score_recalc"] = _publish_force_scores(worker, window)
                report["complete"] = report["sources_complete"] and not report["derived_pending"]
            intake.set(
                SETTING,
                canonical(
                    {
                        "root": str(Path(recovery_root)),
                        "turns": done_turns,
                        "captured": report["captured"],
                        "complete": report["complete"],
                        "pending_files": report["pending_files"],
                        "capture_failures": report["failed"],
                        "discovery_errors": len(errors),
                        "derived_pending": report["derived_pending"],
                    }
                ),
            )
    return report
