"""Recover original Fenix CSVs from an extra historical directory into Live stores."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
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


def _known_hashes(intake):
    known, incorporated = {}, set()
    for origin, family, sha, state, descriptor in intake.db.execute(
        "SELECT origin, family, sha256, state, descriptor FROM inputs ORDER BY rowid"
    ):
        snapshot = Snapshot(**json.loads(descriptor))
        known[(origin, sha)] = snapshot
        if state in ACTIVE_STATES:
            incorporated.add((origin, family, sha))
    return known, incorporated


def _oldest_pending(intake, family, limit):
    return tuple(
        row[0]
        for row in intake.db.execute(
            """
            SELECT input_id FROM inputs AS selected
            WHERE state='CAPTURED' AND family=?
              AND NOT EXISTS (
                SELECT 1 FROM inputs AS newer
                WHERE newer.source_path=selected.source_path
                  AND newer.family=selected.family
                  AND newer.rowid>selected.rowid
              )
            ORDER BY producer_time ASC, rowid ASC
            LIMIT ?
            """,
            (family, limit),
        )
    )


def _source_families():
    return tuple(family for phase in PHASES for family in phase if family in SILVER_EXPORTS)


def _capture_missing(worker, intake, candidates, known, incorporated, counts, limit):
    captured = 0
    for item in candidates:
        if captured >= limit:
            break
        path = str(item.path)
        latest = intake.db.execute(
            "SELECT sha256 FROM inputs WHERE source_path=? ORDER BY rowid DESC LIMIT 1",
            (path,),
        ).fetchone()
        try:
            digest = hashlib.sha256(item.path.read_bytes()).hexdigest()
        except OSError as exc:
            intake.failure(item.path, str(exc))
            counts["failed"] += 1
            continue
        if latest and latest[0] == digest:
            counts["skipped_path"] += 1
            continue
        if (item.origin, item.family, digest) in incorporated:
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
        incorporated.add((snapshot.origin, item.family, snapshot.sha256))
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
    result, seconds = worker.transform(cfg, run_phase)
    worker.record(intake, cfg, result, seconds)
    if result.get("status") == "FAILED" and result.get("error_type") != "DependencyPending":
        raise IntegrityError(f"Recuperación detenida en {family}: {result.get('error')}")
    return result


def _process_sources(worker, intake, batch):
    processed = {}
    for family in _source_families():
        count = 0
        while True:
            ids = _oldest_pending(intake, family, batch)
            if not ids:
                break
            _run_family(worker, intake, family, ids)
            remaining = _oldest_pending(intake, family, batch)
            if remaining == ids:
                break
            count += len(ids)
        processed[family] = count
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
        for phase in PHASES:
            for family in phase:
                if family not in SILVER_EXPORTS:
                    window = processing_window if family == "ASIGNACION_PRODUCCION_RAMAL" else None
                    result = _run_family(worker, intake, family, (), window)
                    if result.get("error_type") == "DependencyPending":
                        pending[family] = result.get("error")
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
            remaining_turns = turns
            while True:
                if turns and remaining_turns <= 0:
                    break
                counts = {"captured": 0, "skipped_path": 0, "skipped_hash": 0, "failed": 0}
                progressed = _capture_missing(
                    worker, intake, candidates, known, incorporated, counts, batch
                )
                if progressed:
                    intake.publish_captures(worker.storage.exchange, limit=batch)
                    intake.lots.publish(worker.storage)
                report["captured"] += counts["captured"]
                report["failed"] += counts["failed"]
                processed = _process_sources(worker, intake, batch)
                for family, count in processed.items():
                    report["processed"][family] = report["processed"].get(family, 0) + count
                pending = any(_oldest_pending(intake, family, 1) for family in _source_families())
                done_turns += 1
                report["turns"] = done_turns
                if turns:
                    remaining_turns -= 1
                if not progressed and not pending:
                    window = _mandatory_window(worker)
                    report["derived_pending"] = _process_derived(worker, intake, window)
                    report["force_score_recalc"] = _publish_force_scores(worker, window)
                    report["complete"] = True
                    break
                if not progressed and pending:
                    raise IntegrityError("La recuperación no avanzó sobre entradas pendientes")
                intake.set(
                    SETTING,
                    canonical(
                        {
                            "root": str(Path(recovery_root)),
                            "turns": done_turns,
                            "captured": report["captured"],
                            "complete": False,
                        }
                    ),
                )
            intake.set(
                SETTING,
                canonical(
                    {
                        "root": str(Path(recovery_root)),
                        "turns": done_turns,
                        "captured": report["captured"],
                        "complete": report["complete"],
                    }
                ),
            )
    return report
