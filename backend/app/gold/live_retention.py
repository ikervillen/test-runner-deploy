"""Compact, resumable archive of official Gold Live hour closures since T0.

The archive copies accredited rows. It does not recalculate scores, delete Delta
files, or apply a retention window. A compatible reader keeps using the current
publication until an accreditation for that exact publication adopts it.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any
from zoneinfo import ZoneInfo

import portalocker
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.parquet as pq
from deltalake import DeltaTable
from deltalake.exceptions import DeltaError

from .common import IntegrityError, atomic_json, digest, read_json, utc_now, within
from .publications import Snapshot, envelope

SCHEMA = "gold-live-archive-v1"
WITHDRAWAL = "gold-live-withdrawal-v1"
LEASE = "gold-reader-lease-v1"
T0 = datetime(2026, 11, 24, 10, 20)
PLANT = ZoneInfo("Europe/Madrid")
TECHNICAL = frozenset({"fecha_calculo", "basis_publication_id"})
DETAILS = (
    "quality_score_components",
    "mia_score_details",
    "aql_score_details",
    "dar_score_details",
    "zc_score_details",
)
BUDGET = 32
MARGIN_BYTES = 64 * 1024 * 1024
NEEDED = frozenset(
    {
        "quality_scores",
        "productions",
        "publication_scope_status",
        "zc_window_bases",
        "mia_reference_sets",
        "mia_reference_members",
        "mia_reference_values",
        *DETAILS,
    }
)


def capture_operation(root: Path, *, result_ids=None, hours=None, budget: int = BUDGET) -> dict:
    """Archive the closures this publication already identified. One read, one fragment."""
    root = Path(root)
    if not (root / "current.json").is_file():
        return {"status": "SKIPPED", "exported": 0}
    manifest = _manifest(root)
    tables = _tables_for(root, manifest, {})
    scores = _eligible(tables)
    wanted = set(result_ids or ())
    if wanted:
        scores = [row for row in scores if row["id_resultado"] in wanted]
    elif hours:
        stamps = {_plant(start) for _, start in hours}
        scores = [row for row in scores if _plant(row["inicio"]) in stamps]
    else:
        return {"status": "SKIPPED", "exported": 0}
    chosen = scores[:budget]
    if not chosen:
        return {"status": "SKIPPED", "exported": 0}
    records = _records(root, tables, chosen)
    return _commit_batch(root, records, manifest["publication_id"])


def migrate(root: Path, *, budget: int = BUDGET) -> dict:
    """Copy hour closures since T0, one publication and one fragment group at a time."""
    root = Path(root)
    started = perf_counter()
    if budget < 1:
        raise IntegrityError("Archive budget must be positive")
    publications = _publications(root)
    state = _root_state(root)
    cursor = state["cursor"]
    if cursor.get("complete"):
        return _measured(root, "COMPLETE", 0, cursor, started, len(publications))
    exported = 0
    index = int(cursor.get("index", 0))
    offset = int(cursor.get("offset", 0))
    loaded: dict[tuple[str, int], list[dict]] = {}
    while index < len(publications):
        manifest = _manifest(root, publications[index])
        tables = _tables_for(root, manifest, loaded)
        scores = _eligible(tables)
        while offset < len(scores):
            room = budget - exported
            if room <= 0:
                _save_cursor(root, state, index, offset, complete=False)
                return _measured(root, "PARTIAL", exported, state["cursor"], started, index + 1)
            batch = scores[offset : offset + room]
            _commit_batch(root, _records(root, tables, batch), None)
            exported += len(batch)
            offset += len(batch)
        index += 1
        offset = 0
    _save_cursor(root, state, index, 0, complete=True)
    return _measured(root, "COMPLETE", exported, state["cursor"], started, len(publications))


def accredit(root: Path) -> dict:
    """Prove official position, hour, revision and components without recalculating."""
    root = Path(root)
    state = _root_state(root)
    if not state["cursor"].get("complete"):
        raise IntegrityError("Archive migration is not complete")
    current = sorted(_current_view(root))
    archived = sorted(_archive_view(root))
    if current != archived:
        raise IntegrityError("Archive differs from the current official history")
    publication = envelope(root)[1]["publication_id"]
    proof = {
        "schema_id": "gold-live-archive-accreditation-v1",
        "publication_id": publication,
        "closures": len(current),
        "equal": True,
        "retention_days": None,
    }
    atomic_json(_archive(root) / "accreditation.json", proof)
    return proof


def adopt_reader(root: Path) -> dict:
    """Switch the compatible reader only after accreditation of the current publication."""
    root = Path(root)
    proof_path = _archive(root) / "accreditation.json"
    if not proof_path.is_file():
        raise IntegrityError("Reader stays on the current publication until accreditation")
    proof = read_json(proof_path)
    publication = envelope(root)[1]["publication_id"]
    if proof.get("publication_id") != publication or proof.get("equal") is not True:
        raise IntegrityError("Accreditation does not match the current publication")
    marker = {"schema_id": "gold-live-archive-reader-v1", "source": "archive", **proof}
    atomic_json(_archive(root) / "reader.json", marker)
    return marker


def read_official(root: Path, *, production_id: str | None = None) -> list[dict]:
    """Official closures. The archive is used only after an explicit adoption."""
    root = Path(root)
    marker = _archive(root) / "reader.json"
    if marker.is_file() and read_json(marker).get("source") == "archive":
        proof = read_json(marker)
        if proof.get("publication_id") != envelope(root)[1]["publication_id"]:
            raise IntegrityError("Archived reader is stale for the current publication")
        rows = _archive_records(root)
    else:
        rows = _snapshot_records(root)
    if production_id is not None:
        rows = [row for row in rows if row["score"]["id_produccion"] == production_id]
    return rows


def audit_revision(root: Path, revision: str) -> dict:
    """A withdrawn revision stays readable. Official views do not return it."""
    for record in _fragments(root):
        if record["revision"] == revision:
            return record
    raise IntegrityError("Accredited revision is not in the archive")


def inventory(root: Path, *, now: datetime | None = None) -> dict:
    """Measure technical files that could later be released. Deletes nothing."""
    root = Path(root).resolve()
    moment = now or datetime.now(PLANT)
    with (
        portalocker.Lock(root / "pipeline.lock", timeout=0),
        portalocker.Lock(root / "writer.lock", timeout=0),
    ):
        generated = _archive_bytes(root)
        blocked = _blocked(root) or _accreditation_block(root)
        if blocked:
            return {
                "status": "BLOCKED",
                "reason": blocked,
                "releasable": [],
                "releasable_bytes": 0,
                "archive_bytes": generated,
                "retention_days": None,
            }
        protected = _protected_files(root, moment)
        releasable = []
        for path in _data_files(root):
            if path in protected:
                continue
            releasable.append(_candidate(root, path, "delta-data"))
        if _ack_is_technical(root, protected):
            ack = root / "evidence" / "index" / "ack"
            if ack.is_dir():
                for path in ack.glob("*.json"):
                    if path.is_file():
                        releasable.append(_candidate(root, path, "index-ack"))
        releasable.sort(key=lambda item: item["path"])
        return {
            "status": "MEASURED",
            "releasable": releasable,
            "releasable_bytes": sum(item["bytes"] for item in releasable),
            "archive_bytes": generated,
            "retention_days": None,
        }


def _records(root: Path, tables: dict[str, list[dict]], scores: list[dict]) -> list[dict]:
    prepared = _prepare(tables)
    return [_record(root, tables, prepared, score) for score in scores]


def _commit_batch(root: Path, records: list[dict], source_publication: str | None) -> dict:
    """Write one fragment per day. A moved pointer does not become official."""
    if not records:
        return {"status": "UNCHANGED", "exported": 0, "archive_bytes": _archive_bytes(root)}
    with portalocker.Lock(root / "writer.lock", timeout=60):
        if (
            source_publication is not None
            and _manifest(root)["publication_id"] != source_publication
        ):
            return {"status": "DEFERRED", "exported": 0, "archive_bytes": _archive_bytes(root)}
        grouped: dict[str, list[dict]] = defaultdict(list)
        for record in records:
            previous = _official_revision(root, record["id_resultado"])
            if previous == record["revision"]:
                continue
            record["previous"] = previous
            grouped[record["hour"][:10]].append(record)
        written = 0
        for day, batch in grouped.items():
            for record in batch:
                if record["previous"]:
                    _withdrawal(root, record["id_resultado"], record["previous"], "SUPERSEDED")
            fragment = _write_group(root, day, batch)
            _publish_group(root, day, batch, fragment)
            written += len(batch)
        return {"status": "CAPTURED", "exported": written, "archive_bytes": _archive_bytes(root)}


def _record(root: Path, tables: dict[str, list[dict]], prepared: dict, score: dict) -> dict:
    identity = score["id_resultado"]
    details = {
        name: sorted(
            (_plain(row) for row in prepared["details"][name].get(identity, [])),
            key=lambda row: canonical_key(row),
        )
        for name in DETAILS
        if name in tables
    }
    reference_id = score.get("reference_id")
    reference = {
        name: [_plain(row) for row in prepared["references"][name].get(reference_id, [])]
        for name in ("mia_reference_sets", "mia_reference_members", "mia_reference_values")
        if name in tables
    }
    production_row = prepared["productions"].get(score["id_produccion"])
    production = _plain(production_row) if production_row else None
    counters = [
        _plain(prepared["counters"][row.get("basis_reference")])
        for row in details.get("zc_score_details", [])
        if row.get("basis_reference") in prepared["counters"]
    ]
    coverage = [
        _plain(row)
        for row in prepared["coverage"].get(score["id_produccion"], [])
        + prepared["coverage"].get(None, [])
    ]
    evidence = sorted(
        {
            value
            for value in (
                score.get("reference_id"),
                *(row.get("basis_reference") for rows in details.values() for row in rows),
                *(row.get("evidence_reference") for row in coverage),
            )
            if value
        }
    )
    config_hash = _share_config(root, score.get("config_id"))
    semantic = {
        "score": {key: _jsonable(value) for key, value in score.items() if key not in TECHNICAL},
        "details": details,
        "reference": reference,
        "production": production,
        "counters": counters,
        "coverage": sorted(coverage, key=canonical_key),
        "config_hash": config_hash,
        "evidence": evidence,
    }
    return {
        "id_resultado": identity,
        "revision": digest(semantic),
        "position": [
            score["id_produccion"],
            score.get("seleccion_id"),
            _plant(score["inicio"]).isoformat(),
        ],
        "hour": _plant(score["inicio"]).isoformat(),
        "components": [
            [row["componente"], row["score"], row["peso"], row["contribucion"]]
            for row in details.get("quality_score_components", [])
        ],
        "semantic": semantic,
        "score": _plain(score),
    }


def _write_group(root: Path, day: str, records: list[dict]) -> str:
    directory = _archive(root) / "days" / day
    directory.mkdir(parents=True, exist_ok=True)
    identity = digest(sorted(record["revision"] for record in records))
    relative = f"days/{day}/{identity}.parquet"
    target = directory / f"{identity}.parquet"
    if target.is_file():
        return relative
    _require_margin(directory)
    table = pa.table(
        {
            "id_resultado": [record["id_resultado"] for record in records],
            "revision": [record["revision"] for record in records],
            "hour": [record["hour"] for record in records],
            "payload": [json.dumps(record, sort_keys=True) for record in records],
        }
    )
    fd, temporary = tempfile.mkstemp(prefix=".fragment-", suffix=".parquet", dir=directory)
    os.close(fd)
    temporary_path = Path(temporary)
    try:
        pq.write_table(table, temporary_path)
        os.replace(temporary_path, target)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise
    return relative


def _publish_group(root: Path, day: str, records: list[dict], fragment: str) -> None:
    path = _archive(root) / "days" / day / "index.json"
    index: dict[str, Any]
    if path.is_file():
        index = read_json(path)
    else:
        index = {"schema_id": "gold-live-day-v1", "revisions": []}
    revisions: list[dict[str, Any]] = list(index["revisions"])
    incoming = {record["revision"] for record in records}
    for item in revisions:
        for record in records:
            if (
                item["id_resultado"] == record["id_resultado"]
                and item["revision"] == record["previous"]
            ):
                item["official"] = False
    revisions = [item for item in revisions if item["revision"] not in incoming]
    for record in records:
        revisions.append(
            {
                "id_resultado": record["id_resultado"],
                "revision": record["revision"],
                "hour": record["hour"],
                "position": record["position"],
                "components": record["components"],
                "official": True,
                "fragment": fragment,
            }
        )
    index["revisions"] = revisions
    for record in records:
        if record["previous"]:
            _retire_elsewhere(root, record["id_resultado"], record["previous"], day)
    atomic_json(path, index)
    state = _root_state(root)
    if day not in state["days"]:
        state["days"].append(day)
        state["days"].sort()
        atomic_json(_archive(root) / "root.json", state)


def _retire_elsewhere(root: Path, identity: str, revision: str, current_day: str) -> None:
    archive = _archive(root) / "days"
    for path in sorted(archive.glob("*/index.json")):
        if path.parent.name == current_day:
            continue
        index = read_json(path)
        changed = False
        for row in index["revisions"]:
            if row["id_resultado"] == identity and row["revision"] == revision and row["official"]:
                row["official"] = False
                changed = True
        if changed:
            atomic_json(path, index)


def _withdrawal(root: Path, identity: str, revision: str, reason: str) -> None:
    path = _archive(root) / "withdrawals" / f"{identity}-{revision}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_id": WITHDRAWAL,
        "id_resultado": identity,
        "revision": revision,
        "reason": reason,
        "at": utc_now(),
    }
    if path.exists():
        existing = read_json(path)
        if (existing["id_resultado"], existing["revision"], existing["reason"]) != (
            identity,
            revision,
            reason,
        ):
            raise IntegrityError("Withdrawal already recorded with a different reason")
        return
    atomic_json(path, payload)


def _current_view(root: Path) -> list[tuple]:
    tables = _tables_for(root, _manifest(root), {})
    return [_view(record) for record in _records(root, tables, _eligible(tables))]


def _archive_view(root: Path) -> list[tuple]:
    return [_view(record) for record in _archive_records(root)]


def _view(record: dict) -> tuple:
    return (
        tuple(record["position"]),
        record["hour"],
        record["revision"],
        tuple(tuple(component) for component in record["components"]),
    )


def _snapshot_records(root: Path) -> list[dict]:
    tables = _tables_for(root, _manifest(root), {})
    return _records(root, tables, _eligible(tables))


def _archive_records(root: Path) -> list[dict]:
    official = []
    for row in _day_rows(root):
        if row["official"]:
            official.append(_load_fragment(root, row))
    return official


def _fragments(root: Path) -> list[dict]:
    return [_load_fragment(root, row) for row in _day_rows(root)]


def _day_rows(root: Path) -> list[dict]:
    archive = _archive(root)
    if not (archive / "days").is_dir():
        return []
    rows = []
    for path in sorted((archive / "days").glob("*/index.json")):
        rows.extend(read_json(path)["revisions"])
    return rows


def _load_fragment(root: Path, row: dict) -> dict:
    import json

    path = within(_archive(root), row["fragment"])
    table = pq.read_table(path)
    matched = table.filter(ds.field("revision") == row["revision"])
    if matched.num_rows != 1:
        raise IntegrityError("Archive fragment does not contain its revision")
    return json.loads(matched.column("payload")[0].as_py())


def _eligible(tables: dict[str, list[dict]]) -> list[dict]:
    rows = [
        row
        for row in tables.get("quality_scores", [])
        if row.get("tipo_ventana") == "HOUR" and _plant(row["inicio"]) >= T0
    ]
    return sorted(rows, key=lambda row: row["id_resultado"])


def _manifest(root: Path, publication_id: str | None = None) -> dict:
    if publication_id is None:
        return envelope(root)[1]
    return read_json(root / "publications" / f"{publication_id}.json")


def _tables_for(root: Path, manifest: dict, loaded: dict[tuple[str, int], list[dict]]) -> dict:
    tables: dict[str, list[dict]] = {}
    for ref in manifest["tables"]:
        if ref["name"] not in NEEDED:
            continue
        key = (ref["uri"], int(ref["delta_version"]))
        if key not in loaded:
            table = DeltaTable(str(within(root, ref["uri"])), version=key[1])
            loaded[key] = table.to_pyarrow_table().to_pylist()
        tables[ref["name"]] = loaded[key]
    return tables


def _prepare(tables: dict[str, list[dict]]) -> dict:
    details: dict[str, dict[str, list[dict]]] = {}
    for name in DETAILS:
        grouped: dict[str, list[dict]] = {}
        for row in tables.get(name, []):
            grouped.setdefault(row["id_resultado"], []).append(row)
        details[name] = grouped
    productions = {row["id_produccion"]: row for row in tables.get("productions", [])}
    coverage: dict[Any, list[dict]] = {}
    for row in tables.get("publication_scope_status", []):
        coverage.setdefault(row.get("id_produccion"), []).append(row)
    references: dict[str, dict[str, list[dict]]] = {}
    for name in ("mia_reference_sets", "mia_reference_members", "mia_reference_values"):
        grouped_ref: dict[str, list[dict]] = {}
        for row in tables.get(name, []):
            key = row.get("reference_id")
            if isinstance(key, str):
                grouped_ref.setdefault(key, []).append(row)
        references[name] = grouped_ref
    counters = {row.get("id_base_zc"): row for row in tables.get("zc_window_bases", [])}
    return {
        "details": details,
        "productions": productions,
        "coverage": coverage,
        "references": references,
        "counters": counters,
    }


def _measured(root, status, exported, cursor, started, seen) -> dict:
    return {
        "status": status,
        "exported": exported,
        "cursor": cursor,
        "elapsed_seconds": round(perf_counter() - started, 6),
        "archive_bytes": _archive_bytes(root),
        "publications_seen": seen,
        "retention_days": None,
    }


def _archive_bytes(root: Path) -> int:
    archive = root / "live-archive"
    if not archive.is_dir():
        return 0
    return sum(path.stat().st_size for path in archive.rglob("*") if path.is_file())


def _accreditation_block(root: Path) -> str | None:
    path = _archive(root) / "accreditation.json"
    if not path.is_file():
        return "NOT_ACCREDITED"
    proof = read_json(path)
    publication = envelope(root)[1]["publication_id"]
    if proof.get("publication_id") != publication or proof.get("equal") is not True:
        return "NOT_ACCREDITED"
    return None


def reader_ready(root: Path) -> bool:
    marker = root / "live-archive" / "reader.json"
    if not marker.is_file() or _accreditation_block(root):
        return False
    return read_json(marker).get("source") == "archive"


def compact_page(root: Path, floor: datetime, end: datetime, cutoff: datetime):
    """History page from the compact archive. None keeps the Delta reader."""
    if not reader_ready(root):
        return None
    from app.domain.shifts import SHIFT_STARTS

    from .live_archive import HOUR, PAGE_SHIFTS, shift_start
    from .live_view import Hour

    records = [
        record
        for record in _archive_records(root)
        if floor <= datetime.fromisoformat(record["hour"]) < end
    ]
    if end <= floor:
        shifts: list[dict] = []
        first = None
    else:
        span = timedelta(hours=8)
        last = shift_start(end - timedelta(microseconds=1))
        first = max(shift_start(floor), last - (PAGE_SHIFTS - 1) * span)
        by_hour: dict[datetime, list[dict]] = defaultdict(list)
        for record in records:
            by_hour[datetime.fromisoformat(record["hour"])].append(record)
        shifts = []
        start = first
        while start <= last:
            hours = []
            for offset in range(8):
                stamp = start + offset * HOUR
                if stamp not in by_hour:
                    continue
                results = [_result(record) for record in by_hour[stamp]]
                hours.append(
                    Hour(
                        start=stamp,
                        end=stamp + HOUR,
                        state="CLOSED" if stamp + HOUR <= cutoff else "ACCRUING",
                        results=results,
                    ).model_dump()
                )
            shifts.append(
                {
                    "start": start,
                    "end": start + span,
                    "name": next(name for name, hour in SHIFT_STARTS if hour == start.hour),
                    "partial_t0": start < floor < start + span,
                    "accruing": start + span > cutoff,
                    "hours": hours,
                }
            )
            start += span
    publication = envelope(root)[1]["publication_id"]
    return {
        "t0": floor,
        "eligible_until": cutoff,
        "publication": publication,
        "previous_publication": envelope(root)[1].get("previous_publication_id"),
        "shifts": shifts,
        "next_before": first if first is not None and first > shift_start(floor) else None,
        "source": "compact",
    }


def compact_detail(root: Path, result: str, floor: datetime, cutoff: datetime):
    if not reader_ready(root):
        return None
    for record in _fragments(root):
        if record["id_resultado"] != result:
            continue
        hour = datetime.fromisoformat(record["hour"])
        if hour < floor or hour >= cutoff:
            return None
        semantic = record["semantic"]
        return {
            "publication": envelope(root)[1]["publication_id"],
            "score": record["score"],
            "coverage": semantic.get("coverage") or [],
            "configuration": None,
            "mia_references": semantic.get("reference") or {},
            "details": semantic.get("details") or {},
            "missing": [],
            "source": "compact",
        }
    return None


def _result(record: dict):
    from .live_view import Result

    score = record["score"]
    production = record["semantic"].get("production") or {}
    start = datetime.fromisoformat(record["hour"])
    corte = score.get("corte")
    return Result(
        production=score["id_produccion"],
        line=production.get("linea") or "",
        machine=production.get("id_maquina_fenix"),
        start=start,
        cutoff=datetime.fromisoformat(corte) if isinstance(corte, str) else corte,
        state="READY",
        result_id=record["id_resultado"],
        detail_revision=record["revision"],
        total_penalty=score.get("total_penalty"),
        normalized_score=score.get("normalized_score"),
        evaluated_weight=score.get("evaluated_weight"),
        classification=score.get("estado_interpretacion"),
        model=production.get("codigo_modelo_botella"),
        contributions={row[0]: row[3] for row in record["components"]},
    )


def _publications(root: Path) -> list[str]:
    folder = root / "publications"
    if not folder.is_dir():
        raise IntegrityError("Gold publication history is missing")
    found = []
    for path in folder.glob("*.json"):
        manifest = read_json(path)
        found.append((manifest.get("created_at", ""), path.stem))
    return [identity for _, identity in sorted(found)]


def _root_state(root: Path) -> dict:
    path = _archive(root) / "root.json"
    if path.is_file():
        return read_json(path)
    return {
        "schema_id": SCHEMA,
        "t0": T0.isoformat(),
        "cursor": {"index": 0, "offset": 0, "complete": False},
        "days": [],
        "retention_days": None,
    }


def _save_cursor(root, state, index, offset, *, complete: bool) -> None:
    state["cursor"] = {"index": index, "offset": offset, "complete": complete}
    state["retention_days"] = None
    atomic_json(_archive(root) / "root.json", state)


def _official_revision(root: Path, identity: str) -> str | None:
    found = None
    for row in _day_rows(root):
        if row["id_resultado"] == identity and row["official"]:
            found = row["revision"]
    return found


def _blocked(root: Path) -> str | None:
    pending = [
        path.name
        for path in sorted((root / "operations").glob("*.json"))
        if (root / "operations").is_dir() and read_json(path).get("state") != "ACKNOWLEDGED"
    ]
    if pending:
        return "INCOMPLETE_JOURNAL"
    if not (root / "current.json").is_file():
        return "MISSING_POINTER"
    try:
        snap = Snapshot.open(root)
    except (DeltaError, OSError):
        return "LOG_GAP"
    for ref in snap.manifest["tables"]:
        table = within(root, ref["uri"])
        version = DeltaTable(str(table)).version()
        for current in range(version + 1):
            if not (table / "_delta_log" / f"{current:020d}.json").is_file():
                return "LOG_GAP"
    return None


def _protected_files(root: Path, now: datetime) -> set[Path]:
    _, manifest = envelope(root)
    retained = {manifest["publication_id"]}
    previous = manifest.get("previous_publication_id")
    if previous:
        retained.add(previous)
    snap = Snapshot.open(root)
    if _has(snap, "quality_scores"):
        for score in snap.rows("quality_scores"):
            basis = score.get("basis_publication_id")
            if basis:
                retained.add(basis)
    readers = root / "readers"
    if readers.is_dir():
        for path in readers.glob("*.json"):
            lease = read_json(path)
            if lease.get("schema_id") != LEASE:
                raise IntegrityError("Reader lease is not a known concession")
            expires = datetime.fromisoformat(lease["expires_at"])
            if _plant(expires) > _plant(now):
                retained.add(lease["publication_id"])
    protected: set[Path] = set()
    for identity in retained:
        if not (root / "publications" / f"{identity}.json").is_file():
            continue
        pinned = Snapshot.open(root, publication_id=identity)
        for ref in pinned.manifest["tables"]:
            table = DeltaTable(str(within(root, ref["uri"])), version=ref["delta_version"])
            protected.update(Path(uri).resolve() for uri in table.file_uris())
            protected.add(
                (
                    within(root, ref["uri"]) / "_delta_log" / f"{ref['delta_version']:020d}.json"
                ).resolve()
            )
            protected.add(within(root, ref["receipt_reference"]).resolve())
    if _open_alerts(snap):
        evidence = root / "evidence"
        if evidence.is_dir():
            protected.update(path.resolve() for path in evidence.rglob("*") if path.is_file())
    return protected


def _open_alerts(snap: Snapshot) -> bool:
    if not _has(snap, "ar_intervals"):
        return False
    return any(row.get("fecha_off") is None for row in snap.rows("ar_intervals"))


def _ack_is_technical(root: Path, protected: set[Path]) -> bool:
    if _open_alerts(Snapshot.open(root)):
        return False
    _, manifest = envelope(root)
    identities = [manifest["publication_id"]]
    if manifest.get("previous_publication_id"):
        identities.append(manifest["previous_publication_id"])
    for identity in identities:
        pinned = Snapshot.open(root, publication_id=identity)
        for ref in pinned.manifest["tables"]:
            table = DeltaTable(str(within(root, ref["uri"])), version=ref["delta_version"])
            for uri in table.file_uris():
                if Path(uri).resolve() not in protected or not Path(uri).is_file():
                    return False
    return True


def _data_files(root: Path) -> list[Path]:
    tables = root / "tables"
    if not tables.is_dir():
        return []
    return [
        path.resolve()
        for path in tables.rglob("*")
        if path.is_file() and path.suffix == ".parquet" and "_delta_log" not in path.parts
    ]


def _candidate(root: Path, path: Path, kind: str) -> dict:
    return {
        "path": path.resolve().relative_to(root).as_posix(),
        "bytes": path.stat().st_size,
        "kind": kind,
    }


def _share_config(root: Path, config_id: str | None) -> str | None:
    if not config_id:
        return None
    source = root / "configs" / f"{config_id}.json"
    if not source.is_file():
        return config_id
    payload = read_json(source)
    identity = digest(payload)
    target = _archive(root) / "shared" / f"{identity}.json"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(target, payload)
    return identity


def _reference(snap: Snapshot, reference_id: str | None) -> dict:
    if not reference_id:
        return {}
    return {
        name: [_plain(row) for row in _rows(snap, name) if row.get("reference_id") == reference_id]
        for name in ("mia_reference_sets", "mia_reference_members", "mia_reference_values")
        if _has(snap, name)
    }


def _counters(snap: Snapshot, details: list[dict]) -> list[dict]:
    if not _has(snap, "zc_window_bases"):
        return []
    bases = {row.get("basis_reference") for row in details}
    return [_plain(row) for row in _rows(snap, "zc_window_bases") if row.get("id_base_zc") in bases]


def _by_result(snap: Snapshot, name: str, identity: str) -> list[dict]:
    if not _has(snap, name):
        return []
    return snap.rows(
        name,
        expression=ds.field("id_resultado").isin([identity]),
        max_rows=10_000,
    )


def _one(snap: Snapshot, name: str, field: str, identity: str | None) -> dict | None:
    if not identity or not _has(snap, name):
        return None
    for row in _rows(snap, name):
        if row.get(field) == identity:
            return _plain(row)
    return None


def _rows(snap: Snapshot, name: str) -> list[dict]:
    return snap.rows(name) if _has(snap, name) else []


def _has(snap: Snapshot, name: str) -> bool:
    return name in _names(snap)


def _names(snap: Snapshot) -> set[str]:
    return {ref["name"] for ref in snap.manifest["tables"]}


def _archive(root: Path) -> Path:
    path = root / "live-archive"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _require_margin(directory: Path) -> None:
    if shutil.disk_usage(directory).free < MARGIN_BYTES:
        raise IntegrityError("Free space is below the margin for one archive fragment")


def _plant(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=None)
    return value.astimezone(PLANT).replace(tzinfo=None)


def _plain(row: dict) -> dict:
    return {key: _jsonable(value) for key, value in row.items()}


def _jsonable(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def canonical_key(row: dict) -> str:
    return digest(row)
