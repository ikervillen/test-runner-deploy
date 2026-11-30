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
from datetime import datetime
from pathlib import Path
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


def capture_operation(root: Path, *, result_ids=None, hours=None, budget: int = BUDGET) -> dict:
    """Archive the closures this publication already identified. No full-table walk."""
    root = Path(root)
    if not (root / "current.json").is_file():
        return {"status": "SKIPPED", "exported": 0}
    snap = Snapshot.open(root)
    if "quality_scores" not in {ref["name"] for ref in snap.manifest["tables"]}:
        return {"status": "SKIPPED", "exported": 0}
    wanted = set(result_ids or ())
    selected = []
    if wanted:
        rows = snap.rows(
            "quality_scores",
            expression=ds.field("id_resultado").isin(sorted(wanted)),
            max_rows=max(budget, len(wanted)),
        )
        selected = [row for row in rows if row["id_resultado"] in wanted]
    elif hours:
        stamps = {_plant(start) for _, start in hours}
        for row in snap.rows("quality_scores", max_rows=max(budget, len(stamps)) * 8):
            if _plant(row["inicio"]) in stamps:
                selected.append(row)
    else:
        return {"status": "SKIPPED", "exported": 0}
    exported = 0
    for score in sorted(selected, key=lambda row: row["id_resultado"]):
        if exported >= budget:
            break
        if score.get("tipo_ventana") != "HOUR" or _plant(score["inicio"]) < T0:
            continue
        _store_score(root, snap, score)
        exported += 1
    return {"status": "CAPTURED", "exported": exported}


def migrate(root: Path, *, budget: int = BUDGET) -> dict:
    """Copy hour closures since T0, oldest publication first, and resume the cursor."""
    root = Path(root)
    if budget < 1:
        raise IntegrityError("Archive budget must be positive")
    publications = _publications(root)
    state = _root_state(root)
    cursor = state["cursor"]
    if cursor.get("complete"):
        return {"status": "COMPLETE", "exported": 0, "cursor": cursor}
    exported = 0
    index = int(cursor.get("index", 0))
    offset = int(cursor.get("offset", 0))
    while index < len(publications):
        publication = publications[index]
        snap = Snapshot.open(root, publication_id=publication)
        scores = _eligible(snap)
        while offset < len(scores):
            if exported >= budget:
                _save_cursor(root, state, index, offset, complete=False)
                return {"status": "PARTIAL", "exported": exported, "cursor": state["cursor"]}
            _store_score(root, snap, scores[offset])
            exported += 1
            offset += 1
        index += 1
        offset = 0
    _save_cursor(root, state, index, 0, complete=True)
    return {"status": "COMPLETE", "exported": exported, "cursor": state["cursor"]}


def accredit(root: Path) -> dict:
    """Prove official position, hour, revision and components without recalculating."""
    root = Path(root)
    state = _root_state(root)
    if not state["cursor"].get("complete"):
        raise IntegrityError("Archive migration is not complete")
    current = sorted(_snapshot_view(root))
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
        blocked = _blocked(root)
        if blocked:
            return {
                "status": "BLOCKED",
                "reason": blocked,
                "releasable": [],
                "releasable_bytes": 0,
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
            "retention_days": None,
        }


def _store_score(root: Path, snap: Snapshot, score: dict) -> None:
    record = _record(root, snap, score)
    with portalocker.Lock(root / "writer.lock", timeout=60):
        previous = _official_revision(root, score["id_resultado"])
        if previous == record["revision"]:
            return
        if previous:
            _withdrawal(root, score["id_resultado"], previous, "SUPERSEDED")
        _fragment(root, record)
        _publish_revision(root, record, previous)


def _record(root: Path, snap: Snapshot, score: dict) -> dict:
    identity = score["id_resultado"]
    details = {
        name: sorted(
            (_plain(row) for row in _by_result(snap, name, identity)),
            key=lambda row: canonical_key(row),
        )
        for name in DETAILS
        if name in _names(snap)
    }
    reference = _reference(snap, score.get("reference_id"))
    production = _one(snap, "productions", "id_produccion", score["id_produccion"])
    counters = _counters(snap, details.get("zc_score_details", []))
    coverage = [
        _plain(row)
        for row in _rows(snap, "publication_scope_status")
        if row.get("id_produccion") in {None, score["id_produccion"]}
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


def _fragment(root: Path, record: dict) -> None:
    day = record["hour"][:10]
    directory = _archive(root) / "days" / day
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{record['revision']}.parquet"
    if target.is_file():
        return
    _require_margin(directory)
    table = pa.table(
        {
            "id_resultado": [record["id_resultado"]],
            "revision": [record["revision"]],
            "hour": [record["hour"]],
            "payload": [json.dumps(record, sort_keys=True)],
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


def _publish_revision(root: Path, record: dict, previous: str | None) -> None:
    """Make the new revision official only after its withdrawal and fragment exist."""
    day = record["hour"][:10]
    path = _archive(root) / "days" / day / "index.json"
    index: dict[str, Any]
    if path.is_file():
        index = read_json(path)
    else:
        index = {"schema_id": "gold-live-day-v1", "revisions": []}
    identity = record["id_resultado"]
    revisions: list[dict[str, Any]] = []
    for row in index["revisions"]:
        item: dict[str, Any] = row
        if previous and item["id_resultado"] == identity and item["revision"] == previous:
            item["official"] = False
        if item["revision"] != record["revision"]:
            revisions.append(item)
    revisions.append(
        {
            "id_resultado": identity,
            "revision": record["revision"],
            "hour": record["hour"],
            "position": record["position"],
            "components": record["components"],
            "official": True,
            "fragment": f"days/{day}/{record['revision']}.parquet",
        }
    )
    index["revisions"] = revisions
    if previous:
        _retire_elsewhere(root, identity, previous, day)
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


def _snapshot_view(root: Path) -> list[tuple]:
    snap = Snapshot.open(root)
    return [_view(_record(root, snap, score)) for score in _eligible(snap)]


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
    snap = Snapshot.open(root)
    return [_record(root, snap, score) for score in _eligible(snap)]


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


def _eligible(snap: Snapshot) -> list[dict]:
    if not _has(snap, "quality_scores"):
        return []
    rows = [
        row
        for row in snap.rows("quality_scores")
        if row.get("tipo_ventana") == "HOUR" and _plant(row["inicio"]) >= T0
    ]
    return sorted(rows, key=lambda row: row["id_resultado"])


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
