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
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import portalocker
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.parquet as pq
from deltalake import DeltaTable
from deltalake.exceptions import DeltaError

from .common import IntegrityError, atomic_json, digest, read_json, utc_now, within
from .publications import MissingDeltaData, Snapshot, envelope

SCHEMA = "gold-live-archive-v1"
WITHDRAWAL = "gold-live-withdrawal-v1"
LEASE = "gold-reader-lease-v1"
T0 = datetime(2026, 11, 24, 10, 20)
PLANT = ZoneInfo("Europe/Madrid")
TECHNICAL = frozenset(
    {
        "fecha_calculo",
        "basis_publication_id",
        "plant_key",
        "machine_key",
        "model_key",
        "defect_key",
        "date_key",
    }
)
DETAILS = (
    "quality_score_components",
    "mia_score_details",
    "aql_score_details",
    "dar_score_details",
    "zc_score_details",
)
CHANGE_KEYS = {
    "quality_scores": "id_resultado",
    "publication_scope_status": "scope_id",
    "productions": "id_produccion",
    "zc_window_bases": "id_base_zc",
    **dict.fromkeys(DETAILS, "id_resultado"),
    **dict.fromkeys(
        ("mia_reference_sets", "mia_reference_members", "mia_reference_values"), "reference_id"
    ),
}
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


def note_capture(root: Path) -> None:
    """Keep only the latest archive hint. The publication chain owns the work."""
    _, manifest = envelope(root)
    if manifest.get("business_history"):
        return
    path = _archive(root) / "pending.json"
    with portalocker.Lock(path.with_suffix(".lock"), timeout=5):
        pin = read_json(root / "current.json")["publication_id"]
        hint = {"jobs": [{"publication_id": pin}]}
        if path.is_file() and path.stat().st_size <= 128 and read_json(path) == hint:
            return
        atomic_json(path, hint)


def record_failure(root: Path, exc: BaseException) -> None:
    root = Path(root)
    folder = _archive(root) / "failures"
    folder.mkdir(parents=True, exist_ok=True)
    atomic_json(
        folder / f"{digest([type(exc).__name__, str(exc)])}.json",
        {"error": type(exc).__name__, "message": str(exc), "at": utc_now()},
    )


def capture_operation(root: Path, *, result_ids=None, hours=None, budget: int = BUDGET) -> dict:
    """Archive only the named closures, with filtered reads."""
    root = Path(root)
    if not (root / "current.json").is_file():
        return {"status": "SKIPPED", "exported": 0}
    with _archive_lock(root):
        pointer, manifest = envelope(root)
        scores = _load_scores(root, manifest, result_ids=result_ids, hours=hours)
        eligible = _eligible({"quality_scores": scores})
        chosen = eligible[:budget]
        if not chosen:
            return {"status": "SKIPPED", "exported": 0}
        tables = _tables_for(root, manifest, chosen)
        records = _records(root, tables, chosen)
        for record in records:
            record["generation"] = pointer["generation"] - 1
            record["source_publication"] = manifest["publication_id"]
        result = _write_batch(root, records, manifest["publication_id"])
        return {
            **result,
            "archive_bytes": _archive_bytes(root),
            "persisted_ids": [record["id_resultado"] for record in records]
            if result["status"] != "DEFERRED"
            else [],
            "remaining": len(eligible) - len(chosen),
        }


def migrate(
    root: Path,
    *,
    budget: int = BUDGET,
    max_publications: int | None = None,
    seconds: float | None = None,
    plan=None,
) -> dict:
    """Follow acknowledged publications and apply only changes to archived closures."""
    root = Path(root)
    if envelope(root)[1].get("business_history"):
        return {"status": "DELTA_HISTORY", "exported": 0}
    started = perf_counter()
    if budget < 1 or (max_publications is not None and max_publications < 1):
        raise IntegrityError("Archive budget must be positive")

    def check():
        if seconds is not None and perf_counter() - started >= seconds:
            raise TimeoutError("Gold archive budget exhausted")

    with _archive_lock(root):
        return _migrate(
            root, budget, started, max_publications=max_publications, check=check, plan=plan
        )


def _migrate(
    root: Path,
    budget: int,
    started: float,
    *,
    max_publications=None,
    check=lambda: None,
    plan=None,
) -> dict:
    cursor = _root_state(root)["cursor"]
    pending_path = _archive(root) / "pending.json"
    queued = _queue_revision(pending_path)
    pointer, head = envelope(root)
    if plan and (gap := plan.get("gap")):
        if (
            gap["versions"] == _recovery_versions(head)
            and not within(root, gap["missing_file"]).is_file()
        ):
            return _archive_gap(root, gap, started)
        plan.pop("gap")
    if plan and plan.get("chain"):
        while plan["chain"]:
            generation, _, manifest = plan["chain"][0]
            consumed = generation < cursor["generation"] or (
                manifest["publication_id"] == cursor.get("publication_id")
                and cursor.get("complete")
            )
            if not consumed:
                break
            plan["chain"].popleft()
    if not plan or not plan.get("chain"):
        from collections import deque

        scan = plan.setdefault("range", {}) if plan is not None else {}
        try:
            chain = _publication_range(root, pointer, head, cursor, check=check, scan=scan)
        except TimeoutError:
            return _measured(root, "PARTIAL", 0, cursor, started, 0)
        if plan is not None:
            plan.update(chain=deque(chain), head=scan["head"])
            plan.pop("range")
    else:
        chain = plan["chain"]
    publications = list(chain)
    remaining_publications = max_publications is not None and len(publications) > max_publications
    if plan and publications and plan["head"] != head["publication_id"]:
        remaining_publications = True
    if remaining_publications:
        publications = publications[:max_publications]
    exported = 0
    used = 0
    seen = 0
    for generation, previous, manifest in publications:
        publication = manifest["publication_id"]
        after = cursor.get("after") if publication == cursor.get("publication_id") else None
        try:
            ids = sorted(_affected_results(root, previous, manifest, check=check))
        except TimeoutError:
            return _measured(root, "PARTIAL", exported, _root_state(root)["cursor"], started, seen)
        except MissingDeltaData as error:
            gap = _remember_gap(root, plan, head, manifest, previous, error)
            return _archive_gap(root, gap, started, exported=exported, seen=seen)
        remaining = [identity for identity in ids if after is None or identity > after]
        seen += 1
        while remaining:
            check()
            room = budget - used
            if room == 0:
                _save_cursor(root, publication, generation, after, complete=False)
                return _measured(
                    root, "PARTIAL", exported, _root_state(root)["cursor"], started, seen
                )
            batch = remaining[:room]
            try:
                exported += _apply_changes(root, manifest, previous, generation, batch, check=check)
            except TimeoutError:
                return _measured(
                    root, "PARTIAL", exported, _root_state(root)["cursor"], started, seen
                )
            except MissingDeltaData as error:
                gap = _remember_gap(root, plan, head, manifest, previous, error)
                return _archive_gap(root, gap, started, exported=exported, seen=seen)
            used += len(batch)
            after = batch[-1]
            remaining = remaining[len(batch) :]
            _save_cursor(root, publication, generation, after, complete=False)
        if max_publications is not None:
            _save_cursor(root, publication, generation, None, complete=True)
    if remaining_publications:
        generation, _, manifest = publications[-1]
        _save_cursor(root, manifest["publication_id"], generation, None, complete=True)
        return _measured(root, "PARTIAL", exported, _root_state(root)["cursor"], started, seen)
    # A concurrent writer may have advanced current.json. The cursor only certifies
    # the immutable prefix pinned at the start of this pass.
    if publications or not cursor.get("publication_id"):
        _save_cursor(root, head["publication_id"], pointer["generation"] - 1, None, complete=True)
    if queued:
        with portalocker.Lock(pending_path.with_suffix(".lock"), timeout=5):
            # The acknowledged chain certifies the queued hints. If new hints
            # arrived concurrently, preserve the queue and catch up next pass.
            if _queue_revision(pending_path) == queued:
                atomic_json(pending_path, {"jobs": []})
    status = (
        "COMPLETE"
        if _manifest(root)["publication_id"] == head["publication_id"]
        and not _queue_revision(pending_path)
        else "PARTIAL"
    )
    return _measured(root, status, exported, _root_state(root)["cursor"], started, seen)


def _recovery_versions(head):
    names = {"quality_scores", "quality_score_components", "score_components", "calculation_bases"}
    return tuple(
        (ref["table_id"], ref["delta_version"]) for ref in head["tables"] if ref["name"] in names
    )


def _remember_gap(root, plan, head, manifest, previous, error):
    gap = {
        **error.details,
        "publication": manifest["publication_id"],
        "previous_publication": previous["publication_id"] if previous else None,
        "versions": _recovery_versions(head),
    }
    if plan is not None:
        plan["gap"] = gap
    return gap


def _archive_gap(root, gap, started, *, exported=0, seen=0):
    return {
        **_measured(
            root, "HISTORY_DATA_MISSING", exported, _root_state(root)["cursor"], started, seen
        ),
        "blocked": {key: value for key, value in gap.items() if key != "versions"},
    }


def _apply_changes(root, manifest, previous, generation, identities, *, check=lambda: None):
    raw = _load_scores(root, manifest, result_ids=identities)
    tables = _tables_for(root, manifest, raw, check=check) if raw else {}
    records = _records(root, tables, _eligible(tables))
    for record in records:
        record["generation"] = generation
        record["source_publication"] = manifest["publication_id"]
    written = _write_batch(root, records, None)["exported"]
    removed = set(identities) - {record["id_resultado"] for record in records}
    if previous and removed:
        for score in _load_scores(root, previous, result_ids=removed):
            if score.get("tipo_ventana") == "HOUR" and score.get("seleccion_id") == "all":
                _withdraw_official(root, score, generation)
    return written


def _withdraw_official(root: Path, score: dict, generation: int) -> None:
    identity = score["id_resultado"]
    path = _archive(root) / "days" / _plant(score["inicio"]).date().isoformat() / "index.json"
    if not path.is_file():
        return
    index = read_json(path)
    for entry in index["revisions"]:
        if (
            entry["id_resultado"] == identity
            and entry["official"]
            and entry["generation"] <= generation
        ):
            _withdrawal(root, identity, entry["revision"], "WITHDRAWN")
            entry["official"] = False
            atomic_json(path, index)
            return


def accredit(root: Path) -> dict:
    """Bind equivalence to this publication and the immutable fragment set."""
    root = Path(root)
    if not (root / "live-archive" / "root.json").is_file():
        raise IntegrityError("Archive migration is not complete")
    root.mkdir(parents=True, exist_ok=True)
    with _archive_lock(root):
        pinned = _manifest(root)["publication_id"]
        state = _root_state(root)
        if not state["cursor"].get("complete") or state["cursor"].get("publication_id") != pinned:
            raise IntegrityError("Archive migration is not complete")
        original = _history_api(root, compact=False)
        compact = _history_api(root, compact=True)
        if original != compact:
            raise IntegrityError("Archive history API differs from the original history API")
        fragments = sorted(
            {
                row["fragment"]
                for row in _day_rows(root)
                if row.get("official") and row.get("fragment")
            }
        )
        publication = envelope(root)[1]["publication_id"]
        if publication != pinned:
            raise IntegrityError("Publication changed during archive accreditation")
        proof = {
            "schema_id": "gold-live-archive-accreditation-v1",
            "publication_id": publication,
            "closures": len(original["details"]),
            "equal": True,
            "archive_root": digest(fragments),
            "fragments": fragments,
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
    if (
        not envelope(root)[1].get("business_history")
        and marker.is_file()
        and read_json(marker).get("source") == "archive"
    ):
        if not reader_ready(root):
            raise IntegrityError("Accredited archive fragment is missing")
        rows = _archive_records(root)
    else:
        rows = _snapshot_records(root)
    if production_id is not None:
        rows = [row for row in rows if row["score"]["id_produccion"] == production_id]
    return rows


def audit_revision(root: Path, revision: str) -> dict:
    """A withdrawn revision stays readable. Official views do not return it."""
    from .business_history import revision as within_delta

    if envelope(root)[1].get("business_history"):
        record = within_delta(root, revision)
        if record is None:
            raise IntegrityError("Accredited revision is not in the Delta history")
        return record
    for record in _fragments(root):
        if record["revision"] == revision:
            return record
    raise IntegrityError("Accredited revision is not in the archive")


def inventory(root: Path, *, now: datetime | None = None) -> dict:
    """Measure technical files that could later be released. Deletes nothing."""
    root = Path(root).resolve()
    moment = now or datetime.now(PLANT)
    with _archive_lock(root):
        pinned = _manifest(root)["publication_id"] if (root / "current.json").is_file() else None
        generated = _archive_bytes(root)
        blocked = (
            _pending_block(root)
            or _blocked(root)
            or _adoption_block(root)
            or _uncertain(root, moment)
        )
        if blocked:
            return {
                "status": "BLOCKED",
                "reason": blocked,
                "releasable": [],
                "releasable_bytes": 0,
                "archive_bytes": generated,
                "retention_days": None,
            }
        try:
            protected = _protected_files(root, moment)
        except IntegrityError:
            return {
                "status": "BLOCKED",
                "reason": "UNCERTAIN",
                "releasable": [],
                "releasable_bytes": 0,
                "archive_bytes": generated,
                "retention_days": None,
            }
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
        if _manifest(root)["publication_id"] != pinned or _pending_block(root) or _blocked(root):
            return {
                "status": "BLOCKED",
                "reason": "CHANGED_DURING_INVENTORY",
                "releasable": [],
                "releasable_bytes": 0,
                "archive_bytes": generated,
                "retention_days": None,
            }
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


def _archive_lock(root: Path):
    return portalocker.Lock(_archive(root) / "archive.lock", timeout=60)


def _write_batch(root: Path, records: list[dict], source_publication: str | None) -> dict:
    """Write one fragment per day, serialized with the other archive writers."""
    if not records:
        return {"status": "UNCHANGED", "exported": 0}
    if source_publication is not None and _manifest(root)["publication_id"] != source_publication:
        return {"status": "DEFERRED", "exported": 0}
    grouped: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        grouped[record["hour"][:10]].append(record)
    written = 0
    for day, candidates in grouped.items():
        index = _day_index(root, day)
        official = {row["id_resultado"]: row for row in index["revisions"] if row["official"]}
        batch = []
        for record in candidates:
            current = official.get(record["id_resultado"])
            if current and current["revision"] == record["revision"]:
                continue
            if current and current.get("generation", -1) > record.get("generation", 0):
                continue
            record["previous"] = current["revision"] if current else None
            batch.append(record)
        if not batch:
            continue
        for record in batch:
            if record["previous"]:
                _withdrawal(root, record["id_resultado"], record["previous"], "SUPERSEDED")
        fragment = _write_group(root, day, batch)
        _publish_group(root, day, batch, fragment, index)
        written += len(batch)
    return {"status": "CAPTURED", "exported": written}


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
    coverage = [_semantic(row) for row in prepared["coverage_by_result"].get(identity, [])]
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
        "score": _semantic(score),
        "details": {name: [_semantic(row) for row in rows] for name, rows in details.items()},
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


def _day_index(root: Path, day: str) -> dict:
    path = _archive(root) / "days" / day / "index.json"
    return read_json(path) if path.is_file() else {"schema_id": "gold-live-day-v1", "revisions": []}


def _publish_group(root: Path, day: str, records: list[dict], fragment: str, index: dict) -> None:
    path = _archive(root) / "days" / day / "index.json"
    revisions: list[dict[str, Any]] = list(index["revisions"])
    incoming = {record["revision"] for record in records}
    superseded = {(record["id_resultado"], record["previous"]) for record in records}
    for item in revisions:
        if (item["id_resultado"], item["revision"]) in superseded:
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
                "generation": record.get("generation", 0),
                "fragment": fragment,
            }
        )
    index["revisions"] = revisions
    atomic_json(path, index)
    state = _root_state(root)
    if day not in state["days"]:
        state["days"].append(day)
        state["days"].sort()
        atomic_json(_archive(root) / "root.json", state)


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
        if (existing["id_resultado"], existing["revision"]) != (identity, revision):
            raise IntegrityError("Withdrawal identity differs from archived revision")
        if existing["reason"] == reason:
            return
        # An identical revision may later become official again before retirement.
        path = path.with_name(f"{path.stem}-{reason}.json")
        if path.exists():
            return
    atomic_json(path, payload)


def _current_view(root: Path) -> list[tuple]:
    manifest = _manifest(root)
    raw = _load_scores(root, manifest)
    tables = _tables_for(root, manifest, raw)
    scores = _eligible(tables)
    return [_view(record) for record in _records(root, tables, scores)]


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
    manifest = _manifest(root)
    raw = _load_scores(root, manifest)
    tables = _tables_for(root, manifest, raw)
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
    """Hours the original reader can show, including the hour that crosses T0."""
    floor = _floor()
    scopes = {row.get("scope_id"): row for row in tables.get("publication_scope_status", [])}
    rows = []
    for row in tables.get("quality_scores", []):
        if row.get("tipo_ventana") != "HOUR" or row.get("seleccion_id") != "all":
            continue
        end = _plant(row["fin"]) if row.get("fin") else _plant(row["inicio"]) + timedelta(hours=1)
        if end <= floor:
            continue
        scope = scopes.get(row["id_resultado"])
        if scope is not None and scope.get("period_end") not in (None, row.get("corte")):
            continue
        rows.append(row)
    return sorted(rows, key=lambda row: row["id_resultado"])


def _floor() -> datetime:
    from .common import live_epoch

    epoch = live_epoch()
    return _plant(epoch) if epoch is not None else T0


def _load_scores(root, manifest, result_ids=None, hours=None) -> list[dict]:
    ref = next((item for item in manifest["tables"] if item["name"] == "quality_scores"), None)
    if ref is None:
        return []
    snapshot = Snapshot.open(root, publication_id=manifest["publication_id"], scoped=True)
    floor = _floor()
    expression = ds.field("fin") > pa.scalar(floor, type=pa.timestamp("us"))
    pruning: list[tuple[str, str, Any]] = [("fin", ">", floor)]
    if result_ids:
        values = sorted(result_ids)
        expression = expression & ds.field("id_resultado").cast("string").isin(values)
        pruning.append(("id_resultado", "in", values))
    rows = snapshot.rows(
        "quality_scores",
        expression=expression,
        file_pruning_predicate=pruning,
        pushdown=not result_ids,
    )
    if hours:
        windows = {(production, _plant(start)) for production, start in hours}
        rows = [row for row in rows if (row["id_produccion"], _plant(row["inicio"])) in windows]
    return rows


def _manifest(root: Path, publication_id: str | None = None) -> dict:
    if publication_id is None:
        return envelope(root)[1]
    return read_json(root / "publications" / f"{publication_id}.json")


def _tables_for(root: Path, manifest: dict, scores: list[dict], *, check=lambda: None) -> dict:
    """Load only the rows that belong to this batch."""
    from .industrial import readable

    ids = [row["id_resultado"] for row in scores]
    productions = sorted({row["id_produccion"] for row in scores})
    references = sorted({row["reference_id"] for row in scores if row.get("reference_id")})
    tables: dict[str, list[dict]] = {"quality_scores": scores}
    snapshot = Snapshot.open(root, publication_id=manifest["publication_id"], scoped=True)
    names = readable(snapshot.manifest)
    for name in sorted(NEEDED & names - {"quality_scores", "zc_window_bases"}):
        column, values = _filter_for(name, ids, productions, references)
        if not values:
            tables[name] = []
            continue
        try:
            tables[name] = _rows_for(snapshot, name, column, values)
        except MissingDeltaData:
            if name != "quality_score_components":
                raise
            tables[name] = _recover_archive_components(root, snapshot, scores, tables, check)
    bases = sorted(
        {
            basis
            for row in tables.get("zc_score_details", [])
            if isinstance(basis := row.get("basis_reference"), str)
        }
    )
    if "zc_window_bases" in names and bases:
        tables["zc_window_bases"] = _rows_for(snapshot, "zc_window_bases", "id_base_zc", bases)
    return tables


def _recover_archive_components(root, original, scores, tables, check):
    from app.domain.errors import ApplicationError

    from .business_history import recover_components

    current = Snapshot.open(root, scoped=True)
    scopes = {row["scope_id"]: row for row in tables["publication_scope_status"]}
    recovered = []
    for score in scores:
        check()
        identity = score["id_resultado"]
        try:
            recovered.extend(
                _rows_for(original, "quality_score_components", "id_resultado", [identity])
            )
        except MissingDeltaData as missing:
            if current.publication_id == original.publication_id:
                raise
            try:
                package = recover_components(root, original, current, score, scopes.get(identity))
            except (ApplicationError, IntegrityError) as error:
                raise missing from error
            recovered.extend(package["quality_score_components"])
    return recovered


def _rows_for(snapshot, name, column, values):
    return snapshot.rows(
        name,
        expression=ds.field(column).cast("string").isin(values),
        file_pruning_predicate=[(column, "in", values)],
        pushdown=False,
    )


def _filter_for(name, ids, productions, references):
    if name in DETAILS:
        return "id_resultado", ids
    if name in {"mia_reference_sets", "mia_reference_members", "mia_reference_values"}:
        return "reference_id", references
    if name == "publication_scope_status":
        return "scope_id", ids
    if name == "productions":
        return "id_produccion", productions
    return "id_resultado", []


def _prepare(tables: dict[str, list[dict]]) -> dict:
    details: dict[str, dict[str, list[dict]]] = {}
    for name in DETAILS:
        grouped: dict[str, list[dict]] = {}
        for row in tables.get(name, []):
            grouped.setdefault(row["id_resultado"], []).append(row)
        details[name] = grouped
    productions = {row["id_produccion"]: row for row in tables.get("productions", [])}
    coverage_by_result: dict[str, list[dict]] = {}
    for row in tables.get("publication_scope_status", []):
        key = row.get("scope_id")
        if isinstance(key, str):
            coverage_by_result.setdefault(key, []).append(row)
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
        "coverage_by_result": coverage_by_result,
        "references": references,
        "counters": counters,
    }


def _measured(root, status, exported, cursor, started, seen) -> dict:
    return {
        "status": status,
        "exported": exported,
        "cursor": cursor,
        "elapsed_seconds": round(perf_counter() - started, 6),
        "archive_bytes": _archive_bytes(root) if status == "COMPLETE" else None,
        "publications_seen": seen,
        "retention_days": None,
    }


def _archive_bytes(root: Path) -> int:
    archive = root / "live-archive"
    if not archive.is_dir():
        return 0
    return sum(path.stat().st_size for path in archive.rglob("*") if path.is_file())


def _proof(root: Path) -> dict | None:
    path = _archive(root) / "accreditation.json"
    if not path.is_file():
        return None
    proof = read_json(path)
    if proof.get("equal") is not True or not proof.get("fragments"):
        return None
    archive = _archive(root)
    for relative in proof["fragments"]:
        if not within(archive, relative).is_file():
            raise IntegrityError("Accredited archive fragment is missing")
    if digest(sorted(proof["fragments"])) != proof.get("archive_root"):
        return None
    return proof


def _queue_revision(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    # An empty queue is tiny. The legacy nonempty queue is only a hint,
    # so migration must not load it or depend on its JSON size budget.
    if info.st_size <= 128 and not read_json(path).get("jobs"):
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def _pending_block(root: Path) -> str | None:
    path = _archive(root) / "pending.json"
    if _queue_revision(path):
        return "PENDING"
    cursor = _root_state(root)["cursor"]
    if (
        cursor.get("complete")
        and cursor.get("publication_id")
        and (root / "current.json").is_file()
        and _manifest(root)["publication_id"] != cursor["publication_id"]
    ):
        return "PENDING"
    return None


def _open_after(record: dict, floor: datetime, end: datetime) -> bool:
    """Keep a closure when its end is after T0, even if it started earlier."""
    start = datetime.fromisoformat(record["hour"])
    fin = record["score"].get("fin")
    if isinstance(fin, str):
        close = datetime.fromisoformat(fin)
    elif fin is not None:
        close = _plant(fin)
    else:
        close = start + timedelta(hours=1)
    return close > floor and start < end


def _history_api(root: Path, *, compact: bool) -> dict:
    """History page and details from the original rows or from the compact archive."""
    from .live_archive import presented_detail
    from .live_view import presented_result

    floor = _floor()
    end = floor + timedelta(days=2)
    if compact:
        records = [row for row in _archive_records(root) if _open_after(row, floor, end)]
        page = compact_page(root, floor, end, end, require_ready=False)
    else:
        manifest = _manifest(root)
        scores = _eligible({"quality_scores": _load_scores(root, manifest)})
        tables = _tables_for(root, manifest, scores) if scores else {}
        records = _records(root, tables, scores) if scores else []
        page = _page(root, records, floor, end, end)
    details = []
    for record in sorted(records, key=lambda item: item["id_resultado"]):
        score = _restore_times(record["score"])
        production = record["semantic"].get("production") or {
            "id_produccion": score["id_produccion"],
            "fecha_inicio_zc": score["inicio"],
        }
        coverage = record["semantic"].get("coverage") or []
        scope = _restore_times(coverage[0]) if coverage else {}
        start = score["inicio"]
        stop = score.get("fin") or start + timedelta(hours=1)
        shown = presented_result(
            score,
            scope,
            _restore_times(production),
            floor=floor,
            left=start,
            right=stop,
            manifest={"tables": []},
            archive=True,
        )
        detail = presented_detail(
            envelope(root)[1]["publication_id"],
            record["score"],
            coverage[0] if coverage else None,
            record["semantic"].get("reference"),
            record["semantic"].get("details"),
            _configuration(root, record["score"].get("config_id")),
        )
        details.append(
            {
                "id": record["id_resultado"],
                "row": _canon(shown.model_dump()),
                "detail": _canon(detail),
            }
        )
    return {"page": _canon(page), "details": details}


def _canon(value):
    return json.loads(json.dumps(value, default=str, sort_keys=True))


def reader_ready(root: Path) -> bool:
    if (root / "current.json").is_file() and envelope(root)[1].get("business_history"):
        return False
    """Read-only check. The backend must not lock or create files on the Gold volume."""
    archive = root / "live-archive"
    marker = archive / "reader.json"
    proof_path = archive / "accreditation.json"
    if not marker.is_file() or not proof_path.is_file():
        return False
    if read_json(marker).get("source") != "archive":
        return False
    proof = read_json(proof_path)
    fragments = proof.get("fragments")
    if proof.get("equal") is not True or not fragments:
        return False
    if digest(sorted(fragments)) != proof.get("archive_root"):
        return False
    for relative in fragments:
        if not within(archive, relative).is_file():
            raise IntegrityError("Accredited archive fragment is missing")
    return True


def _adoption_block(root: Path) -> str | None:
    marker = _archive(root) / "reader.json"
    if not marker.is_file() or read_json(marker).get("source") != "archive":
        return "NOT_ADOPTED"
    try:
        if _proof(root) is None:
            return "NOT_ADOPTED"
    except IntegrityError:
        return "UNCERTAIN"
    return None


def _uncertain(root: Path, now: datetime) -> str | None:
    readers = root / "readers"
    if readers.is_dir():
        for path in readers.glob("*.json"):
            lease = read_json(path)
            if lease.get("schema_id") != LEASE:
                return "UNCERTAIN"
            expires = datetime.fromisoformat(lease["expires_at"])
            if (
                _plant(expires) > _plant(now)
                and not (root / "publications" / f"{lease['publication_id']}.json").is_file()
            ):
                return "UNCERTAIN"
    failures = _archive(root) / "failures"
    if failures.is_dir() and any(failures.glob("*.json")):
        return "UNCERTAIN"
    return None


def compact_page(
    root: Path,
    floor: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    require_ready: bool = True,
    shift_count: int | None = None,
):
    """History page from the compact archive. None keeps the Delta reader."""
    from .live_archive import PAGE_SHIFTS, shift_page_bounds

    if require_ready and not reader_ready(root):
        return None
    shift_count = shift_count if shift_count is not None else PAGE_SHIFTS
    records: list[dict] = []
    if end > floor:
        first, last = shift_page_bounds(floor, end, shift_count)
        archive = root / "live-archive"
        day = first.date()
        while day <= last.date():
            rows = _day_index(root, day.isoformat())["revisions"]
            grouped = defaultdict(set)
            for row in rows:
                if row["official"] and first <= datetime.fromisoformat(row["hour"]) < end:
                    grouped[row["fragment"]].add(row["revision"])
            for fragment, revisions in grouped.items():
                table = pq.read_table(within(archive, fragment), columns=["revision", "payload"])
                selected = table.filter(ds.field("revision").isin(sorted(revisions)))
                if (
                    selected.num_rows != len(revisions)
                    or set(selected["revision"].to_pylist()) != revisions
                ):
                    raise IntegrityError("Archive fragment does not contain its revision")
                records.extend(
                    record
                    for payload in selected["payload"].to_pylist()
                    if _open_after(record := json.loads(payload), floor, end)
                )
            day += timedelta(days=1)
    return _page(root, records, floor, end, cutoff, shift_count=shift_count)


def _page(
    root: Path,
    records: list[dict],
    floor: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    shift_count: int | None = None,
):
    from app.domain.shifts import SHIFT_STARTS

    from .live_archive import HOUR, PAGE_SHIFTS, shift_page_bounds, shift_start
    from .live_view import Hour

    if end <= floor:
        shifts: list[dict] = []
        first = None
    else:
        span = timedelta(hours=8)
        first, last = shift_page_bounds(
            floor, end, shift_count if shift_count is not None else PAGE_SHIFTS
        )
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


def compact_detail(
    root: Path, result: str, floor: datetime, cutoff: datetime, *, require_ready: bool = True
):
    if require_ready and not reader_ready(root):
        return None
    official = _official_row(root, result)
    if official is None:
        return None
    record = _load_fragment(root, official)
    if not _open_after(record, floor, cutoff):
        return None
    from .live_archive import presented_detail

    semantic = record["semantic"]
    coverage = semantic.get("coverage") or []
    scope = coverage[0] if coverage else None
    proof = _proof(root)
    if proof is None:
        return None
    return {
        **presented_detail(
            proof["publication_id"],
            record["score"],
            scope,
            semantic.get("reference"),
            semantic.get("details"),
            _configuration(root, record["score"].get("config_id")),
        ),
        "source": "compact",
    }


def _configuration(root: Path, config_id: str | None):
    from .live_archive import valid_id

    if not config_id or not valid_id(config_id):
        return None
    path = root / "configs" / f"{config_id}.json"
    if not path.is_file():
        return None
    payload = read_json(path)
    if digest([payload.get("score"), payload.get("catalogs")]) != config_id:
        return None
    return payload


def _result(record: dict):
    from .live_view import presented_result

    score = record["score"]
    production = record["semantic"].get("production") or {
        "id_produccion": score["id_produccion"],
        "fecha_inicio_zc": datetime.fromisoformat(record["hour"]),
    }
    scope = (record["semantic"].get("coverage") or [{}])[0]
    start = datetime.fromisoformat(record["hour"])
    end = start + timedelta(hours=1)
    return presented_result(
        _restore_times(score),
        _restore_times(scope),
        _restore_times(production),
        floor=_floor(),
        left=start,
        right=end,
        manifest={"tables": []},
        archive=True,
    )


def _publication_range(
    root: Path, pointer: dict, head: dict, cursor: dict, *, check=lambda: None, scan=None
):
    """Resolve only the live publication chain, excluding unpromoted manifests."""
    if scan is None:
        scan = {}
    if scan.get("cursor") != cursor:
        scan.update(
            chain=[],
            current=_archive_manifest(head),
            generation=pointer["generation"] - 1,
            head=head["publication_id"],
            cursor=cursor,
        )
    chain = scan["chain"]
    current = scan["current"]
    generation = scan["generation"]
    resume = cursor.get("publication_id")
    # The old completed cursor stored a count and no publication identity.
    completed_generation = cursor.get("generation", 0) - 1 if cursor.get("complete") else -1
    while generation >= 0:
        check()
        identity = current["publication_id"]
        if (
            resume == identity or (not resume and generation == completed_generation)
        ) and cursor.get("complete"):
            break
        parent = current.get("previous_publication_id")
        previous = _archive_manifest(envelope(root, parent)[1]) if parent else None
        chain.append((generation, previous, current))
        if identity == resume or previous is None:
            break
        current = previous
        generation -= 1
        scan.update(current=current, generation=generation)
    if resume and current["publication_id"] != resume:
        raise IntegrityError("Archive cursor is outside the confirmed publication chain")
    if not resume and cursor.get("complete") and generation != completed_generation:
        raise IntegrityError("Legacy archive cursor is outside the confirmed publication chain")
    return list(reversed(chain))


def _archive_manifest(manifest: dict) -> dict:
    from .industrial import INDUSTRIAL, is_industrial

    return {
        "publication_id": manifest["publication_id"],
        "previous_publication_id": manifest.get("previous_publication_id"),
        "industrial": is_industrial(manifest),
        "tables": [ref for ref in manifest["tables"] if ref["name"] in NEEDED | set(INDUSTRIAL)],
    }


def _affected_results(root: Path, previous: dict | None, manifest: dict, *, check=lambda: None):
    from .calculation_storage import MIGRATION
    from .industrial import LEGACY

    migration = root / "operations" / f"bases-{manifest['publication_id']}.json"
    if migration.is_file():
        journal = read_json(migration)
        if (
            not previous
            or journal.get("kind") != MIGRATION
            or journal.get("state") != "ACKNOWLEDGED"
            or journal.get("base_publication_id") != previous["publication_id"]
            or journal.get("receipt") not in manifest["tables"]
            or not journal.get("verified")
        ):
            raise IntegrityError("Archive cannot cross an unaccredited bases migration")
        return set()

    def logical_refs(pin):
        refs = {table["name"]: table for table in pin["tables"]} if pin else {}
        for name in NEEDED:
            if name not in refs and (physical := LEGACY.get(name)) in refs:
                refs[name] = refs[physical]
        return refs

    if previous and manifest.get("industrial") and not previous.get("industrial"):
        journal = read_json(root / "operations" / f"migrate-{previous['publication_id']}.json")
        if (
            journal.get("kind") != "industrial-migration"
            or journal.get("state") != "ACKNOWLEDGED"
            or journal.get("migrated_publication_id") != manifest["publication_id"]
            or journal.get("completed_tables") != {ref["name"]: ref for ref in manifest["tables"]}
        ):
            raise IntegrityError("Archive cannot cross an unaccredited industrial migration")
        # Migration carries the same business reviews and withdrawals.
        return set()
    before = logical_refs(previous)
    after = logical_refs(manifest)
    affected: set[str] = set()
    related: dict[str, set[str]] = defaultdict(set)
    for name, key in CHANGE_KEYS.items():
        old = before.get(name)
        new = after.get(name)
        if old == new:
            continue
        if old and new and old["name"] != new["name"]:
            # A direct logical table and its packed representation have separate logs.
            changed = _changed_keys(root, name, key, old, None, check=check) | _changed_keys(
                root, name, key, None, new, check=check
            )
        else:
            changed = _changed_keys(root, name, key, old, new, check=check)
        if key in {"id_resultado", "scope_id"}:
            affected.update(changed)
        else:
            related[key].update(changed)
    if not any(related.values()):
        return affected
    # Reverse only changed dependency keys. New/removed scores and links are
    # already candidates from their own tables, so the new snapshot suffices.
    snap = Snapshot.open(root, publication_id=manifest["publication_id"], scoped=True)
    if "quality_scores" in after:
        for key in ("reference_id", "id_produccion"):
            if related[key]:
                affected.update(_linked_results(snap, "quality_scores", key, related[key]))
    if "zc_score_details" in after and related["id_base_zc"]:
        affected.update(
            _linked_results(snap, "zc_score_details", "basis_reference", related["id_base_zc"])
        )
    return affected


def _linked_results(snap: Snapshot, table: str, key: str, values: set[str]) -> set[str]:
    keys = sorted(values)
    expression = ds.field(key).cast("string").isin(keys)
    pruning: list[tuple[str, str, Any]] = [(key, "in", keys)]
    if table == "quality_scores":
        floor = _floor()
        expression = expression & (ds.field("fin") > pa.scalar(floor, type=pa.timestamp("us")))
        expression = expression & (ds.field("tipo_ventana").cast("string") == "HOUR")
        pruning.append(("fin", ">", floor))
    return {
        row["id_resultado"]
        for row in snap.rows(
            table,
            columns=["id_resultado"],
            expression=expression,
            file_pruning_predicate=pruning,
            pushdown=False,
        )
    }


def _commit_actions(directory: Path, version: int, reference: dict | None):
    path = directory / "_delta_log" / f"{version:020d}.json"
    if not path.is_file():
        raise IntegrityError(f"Archive Delta log gap at {directory.name} version {version}")
    confirmed = reference is None
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            action = json.loads(line)
            if reference and "commitInfo" in action:
                confirmed = (
                    action["commitInfo"].get(reference["operation_field"])
                    == reference["operation_id"]
                )
            yield action
    if not confirmed:
        raise IntegrityError(f"Archive Delta commit is not confirmed: {directory.name} {version}")


def _verify_receipt(root: Path, reference: dict) -> None:
    receipt = read_json(within(root, reference["receipt_reference"]))
    for key in ("operation_id", "table_id", "delta_version"):
        if receipt.get(key) != reference[key]:
            raise IntegrityError("Archive Delta receipt does not match publication")


def _changed_keys(
    root: Path, name: str, key: str, old: dict | None, new: dict | None, *, check=lambda: None
):
    if old and new and any(old[k] != new[k] for k in ("uri", "table_id", "schema_id")):
        raise IntegrityError(f"{name}: archive Delta identity or schema changed")
    if old and new and old["delta_version"] == new["delta_version"]:
        raise IntegrityError(f"{name}: inconsistent receipt for the same archive Delta version")
    for ref in (old, new):
        if ref:
            _verify_receipt(root, ref)
    ref = new or old
    assert ref is not None
    directory = within(root, ref["uri"])
    old_version = old["delta_version"] if old else -1
    end = new["delta_version"] if new else old_version
    if end < old_version:
        raise IntegrityError(f"{name}: archive Delta version moved backwards")

    removed: set[str] = set()
    added: dict[str, dict] = {}
    start = old_version + 1 if new else 0
    if old and new:
        # Re-accredit the old endpoint without reopening its entire Delta snapshot.
        for _ in _commit_actions(directory, old_version, old):
            pass
    data_change = False
    for version in range(start, end + 1):
        check()
        for action in _commit_actions(directory, version, ref if version == end else None):
            for kind in ("remove", "add"):
                change = action.get(kind)
                if change is None:
                    continue
                if change.get("deletionVector"):
                    raise IntegrityError(f"{name}: unsupported deletion vector in archive Delta")
                path = change["path"]
                data_change |= change.get("dataChange", True)
                if kind == "remove":
                    if added.pop(path, None) is None:
                        removed.add(path)
                else:
                    if path in removed:
                        raise IntegrityError(f"{name}: Delta reused an immutable archive data path")
                    added[path] = change.get("partitionValues", {})
    if not data_change:
        return set()
    changes: dict[str, Counter[str]] = defaultdict(Counter)
    plain = name in {
        "productions",
        "zc_window_bases",
        "mia_reference_sets",
        "mia_reference_members",
        "mia_reference_values",
    }
    for files, sign in ((removed, -1), (added, 1 if new else -1)):
        for path in files:
            parquet = within(directory, unquote(path))
            if not parquet.exists():
                endpoint = (old if sign == -1 else new) or ref
                raise MissingDeltaData({**endpoint, "name": name}, parquet.relative_to(root))
            partitions = added.get(path)
            if partitions is None:
                partitions = dict(
                    (column, unquote(value))
                    for column, value in (
                        part.split("=", 1) for part in unquote(path).split("/")[:-1] if "=" in part
                    )
                )
            with pq.ParquetFile(parquet) as source:
                for batch in source.iter_batches(batch_size=8192, use_threads=False):
                    check()
                    for row in batch.to_pylist():
                        if "base_kind" in row and row["base_kind"] != name:
                            continue
                        row.update(partitions)
                        identity = row.get(key)
                        if not isinstance(identity, str):
                            raise IntegrityError(f"{name}: invalid archive change key {key}")
                        if name == "publication_scope_status" and row["source"] != "quality_scores":
                            continue
                        if name == "quality_scores" and not _eligible({"quality_scores": [row]}):
                            continue
                        values = _plain(row) if plain else _semantic(row)
                        values.pop("base_block", None)
                        # Parquet column order and Delta commit bookkeeping are not revisions.
                        fingerprint = digest(values)
                        counts = changes[identity]
                        counts[fingerprint] += sign
                        if not counts[fingerprint]:
                            del counts[fingerprint]
    return {identity for identity, counts in changes.items() if counts}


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


def _save_cursor(root, publication, generation, after, *, complete: bool) -> None:
    state = _root_state(root)
    state["cursor"] = {
        "publication_id": publication,
        "generation": generation,
        "after": after,
        "complete": complete,
    }
    state["retention_days"] = None
    atomic_json(_archive(root) / "root.json", state)


def _official_row(root: Path, identity: str) -> dict | None:
    found = None
    for row in _day_rows(root):
        if row["id_resultado"] == identity and row["official"]:
            found = row
    return found


def _restore_times(row: dict) -> dict:
    restored = dict(row)
    for key in (
        "inicio",
        "fin",
        "corte",
        "fecha_calculo",
        "period_start",
        "period_end",
        "fecha_inicio_zc",
        "fecha_fin_zf",
        "fecha_inicio_operativo_zc",
    ):
        value = restored.get(key)
        if isinstance(value, str):
            restored[key] = datetime.fromisoformat(value)
    return restored


def _semantic(row: dict) -> dict:
    return {key: _jsonable(value) for key, value in row.items() if key not in TECHNICAL}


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
    if not manifest.get("business_history") and _has(snap, "quality_scores"):
        from .industrial import is_industrial

        if not is_industrial(manifest):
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
            raise IntegrityError("Retained publication is missing")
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
