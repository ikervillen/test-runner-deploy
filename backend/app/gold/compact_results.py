"""Import one acknowledged Gold publication into a compact, independent store."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import zlib
from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pyarrow.dataset as ds

from .common import IntegrityError, canonical, digest, live_epoch
from .live_retention import DETAILS, _affected_results, _archive_manifest
from .publications import Snapshot, envelope
from .schemas import SCHEMAS
from .score_policy import configuration
from .score_simulation import _simulate
from .scoring import has_official_total

FORMAT = 2
APPLICATION = 0x46474F4C  # FGOL
MIN_FREE = 64 * 1024 * 1024
MAX_RECORD = 4 * 1024 * 1024
MAX_TURN = 16 * 1024 * 1024
ROWS_PER_RANGE = 2_500
ROWS_PER_BASIS = 10_000
BASES = {
    "mia_window_exposures": "inspected_basis_id",
    "mia_window_bases": "inspected_basis_id",
    "ar_window_exposures": "capacity_basis_id",
    "ar_window_bases": "capacity_basis_id",
    "zc_window_bases": "id_base_zc",
}
REFERENCES = ("mia_reference_sets", "mia_reference_values", "mia_reference_members")
WINDOW = ("tipo_ventana", "inicio", "fin", "corte", "seleccion_id")


def _writer(path: Path, limit: int):
    db = sqlite3.connect(path, timeout=5)
    try:
        identity = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if (identity, version) not in {(APPLICATION, 1), (APPLICATION, FORMAT)} and (
            identity or version or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        ):
            raise IntegrityError("Incompatible compact result format")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA wal_autocheckpoint=128")
        db.execute("PRAGMA journal_size_limit=1048576")
        db.execute("PRAGMA cache_size=-4096")
        db.execute("PRAGMA temp_store=FILE")
        page = db.execute("PRAGMA page_size").fetchone()[0]
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        if pages > limit // page:
            raise IntegrityError("Compact store already exceeds its disk budget")
        db.execute(f"PRAGMA max_page_count={limit // page}")
        if version == 0:
            db.executescript(
                f"""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS objects(
                    hash TEXT PRIMARY KEY, payload BLOB NOT NULL
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS results(
                    result_id TEXT PRIMARY KEY, production TEXT, start TEXT NOT NULL,
                    cut TEXT, state TEXT NOT NULL, publication TEXT NOT NULL, revision TEXT NOT NULL
                    REFERENCES objects(hash)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS result_period ON results(start, production);
                CREATE TABLE IF NOT EXISTS migration(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    publication TEXT NOT NULL, floor TEXT NOT NULL, until TEXT NOT NULL,
                    next_hour TEXT NOT NULL, imported INTEGER NOT NULL, verified INTEGER NOT NULL
                );
                PRAGMA application_id={APPLICATION};
                PRAGMA user_version=1;
                COMMIT;
                """
            )
        if version < FORMAT:
            db.executescript(
                f"""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS applied(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), publication TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS revisions(
                    result_id TEXT NOT NULL, publication TEXT NOT NULL,
                    previous TEXT NOT NULL REFERENCES objects(hash),
                    action TEXT NOT NULL CHECK(action IN ('REVISED','WITHDRAWN')),
                    PRIMARY KEY(result_id, publication)
                ) WITHOUT ROWID;
                PRAGMA user_version={FORMAT};
                COMMIT;
                """
            )
        return db
    except BaseException:
        db.close()
        raise


def _hash_put(db, document):
    raw = canonical(document)
    if len(raw) > MAX_RECORD:
        raise IntegrityError("A compact result exceeds the bounded record size")
    key = digest(document)
    db.execute("INSERT OR IGNORE INTO objects VALUES (?, ?)", (key, zlib.compress(raw)))
    return key


def _get(db, key):
    row = db.execute("SELECT payload FROM objects WHERE hash=?", (key,)).fetchone()
    if row is None:
        raise IntegrityError("A compact result references a missing object")
    raw = zlib.decompressobj().decompress(row[0], MAX_RECORD + 1)
    if len(raw) > MAX_RECORD:
        raise IntegrityError("A compact result exceeds the bounded record size")
    result = json.loads(raw)
    if digest(result) != key:
        raise IntegrityError("Compact result checksum differs")
    return result


def _groups(snapshot, name, key, values, *, lower=None, upper=None, detail_components=None):
    if not values:
        return {}
    values = sorted(values)
    selected = ds.field(key).cast("string").isin(values)
    bounds = [(key, "in", values)]
    if lower is not None:
        selected &= (ds.field("inicio") >= lower) & (ds.field("inicio") < upper)
        bounds.extend([("inicio", ">=", lower), ("inicio", "<", upper)])
    grouped = defaultdict(list)
    for batch in snapshot.batches(
        name,
        expression=selected,
        file_pruning_predicate=bounds,
        pushdown=False,
        max_rows=ROWS_PER_BASIS,
        detail_components=detail_components,
    ):
        for row in batch.to_pylist():
            grouped[row[key]].append(row)
    return grouped


def _hour_rows(snapshot, name, field, lower, upper):
    expression = (ds.field(field) >= lower) & (ds.field(field) < upper)
    bounds = [(field, ">=", lower), (field, "<", upper)]
    if name == "publication_scope_status":
        expression &= ds.field("source").cast("string") == "quality_scores"
        bounds.append(("source", "=", "quality_scores"))
    return snapshot.rows(
        name,
        expression=expression,
        file_pruning_predicate=bounds,
        pushdown=False,
        max_rows=ROWS_PER_RANGE,
    )


def _basis_tables(root, snapshot, scores, *, components_by_result=None):
    """Read each referenced basis generation once per bounded time range."""
    generations = defaultdict(list)
    for score in scores:
        pin = (
            None
            if snapshot.manifest.get("business_history")
            or "calculation_bases" in {row["name"] for row in snapshot.manifest.get("tables", [])}
            else score.get("basis_publication_id")
        )
        generations[pin or snapshot.publication_id].append(score)
    for pin, group in generations.items():
        pinned = (
            snapshot
            if pin == snapshot.publication_id
            else Snapshot.open(root, publication_id=pin, scoped=True, table_cache_size=2)
        )
        ids = {score["id_resultado"] for score in group}
        components = (
            _groups(pinned, "quality_score_components", "id_resultado", ids)
            if components_by_result is None
            else components_by_result
        )
        keys = {
            "MIA": {
                row["basis_reference"]
                for rows in components.values()
                for row in rows
                if row["componente"] == "MIA"
            },
            "ZC": {
                row["basis_reference"]
                for rows in components.values()
                for row in rows
                if row["componente"] == "ZC"
            },
            "AR": {
                row["basis_reference"]
                for rows in components.values()
                for row in rows
                if row["componente"] not in {"MIA", "ZC"}
            },
        }
        lower = min(score["inicio"] for score in group)
        upper = max(score["inicio"] for score in group) + timedelta(microseconds=1)
        bases = {
            name: _groups(
                pinned,
                name,
                key,
                keys[name.split("_", 1)[0].upper()],
                lower=lower,
                upper=upper,
            )
            for name, key in BASES.items()
        }
        productions = _groups(
            pinned, "productions", "id_produccion", {score["id_produccion"] for score in group}
        )
        reference_ids = {score["reference_id"] for score in group if score.get("reference_id")}
        references = {
            name: _groups(pinned, name, "reference_id", reference_ids) for name in REFERENCES
        }
        for score in group:
            identity = score["id_resultado"]
            parts = components.get(identity, [])
            by_part = defaultdict(set)
            for part in parts:
                family = part["componente"]
                by_part[family if family in {"MIA", "ZC"} else "AR"].add(part["basis_reference"])
            tables = {
                name: [
                    row
                    for basis in sorted(by_part[name.split("_", 1)[0].upper()])
                    for row in values.get(basis, ())
                    if all(row[k] == score[k] for k in WINDOW)
                    and row.get("id_produccion", score["id_produccion"]) == score["id_produccion"]
                ]
                for name, values in bases.items()
            }
            tables["productions"] = productions.get(score["id_produccion"], [])
            reference = {
                name: values.get(score.get("reference_id"), [])
                for name, values in references.items()
            }
            yield identity, tables, reference


def _turn(root, snapshot, floor, lower, upper):
    return _records(
        root,
        snapshot,
        floor,
        _hour_rows(snapshot, "quality_scores", "inicio", lower, upper),
        _hour_rows(snapshot, "publication_scope_status", "period_start", lower, upper),
    )


def _records(root, snapshot, floor, scores, scopes):
    scores = {row["id_resultado"]: row for row in scores if row["corte"] > floor}
    scopes = {
        row["scope_id"]: row
        for row in scopes
        if row["source"] == "quality_scores"
        and (row["period_end"] is None or row["period_end"] > floor)
    }
    details = {name: _groups(snapshot, name, "id_resultado", scores.keys()) for name in DETAILS}
    configs = {k: configuration(root, k) for k in {row["config_id"] for row in scores.values()}}
    for identity, tables, reference in _basis_tables(root, snapshot, scores.values()):
        score = scores.pop(identity)
        scope = scopes.pop(identity, None)
        if scope is None or scope["period_end"] != score["corte"]:
            raise IntegrityError(f"The score and scope no longer agree: {identity}")
        if score.get("reference_id") and len(reference["mia_reference_sets"]) != 1:
            raise IntegrityError(f"The original MIA reference is unavailable: {identity}")
        row = {key: value for key, value in score.items() if key != "basis_publication_id"}
        tables.update({name: group.get(identity, []) for name, group in details.items()})
        yield identity, row, scope, tables, reference, configs[score["config_id"]]
    for identity, scope in scopes.items():
        yield identity, None, scope, {}, {}, None


def _typed(name, rows):
    import pyarrow as pa

    fields = [field.name for field in SCHEMAS[name] if pa.types.is_timestamp(field.type)]
    return [
        {
            **row,
            **{k: datetime.fromisoformat(row[k]) for k in fields if isinstance(row.get(k), str)},
        }
        for row in rows
    ]


def replay(record, changes=None, *, allow_aggregate=False):
    """Run the existing simulator with an exact result package and no Delta reads."""
    score = _typed("quality_scores", [record["score"]])[0]
    tables = {name: _typed(name, rows) for name, rows in record["tables"].items()}
    tables.update(record["reference"])

    def select(name, keys):
        return [
            row for row in tables.get(name, ()) if all(row.get(k) == v for k, v in keys.items())
        ]

    return _simulate(
        SimpleNamespace(snapshot=SimpleNamespace(publication_id=record["publication"])),
        score["id_resultado"],
        score,
        record["scope"],
        changes or {},
        lambda name, key, value: select(name, {key: value}),
        lambda _: record["config"],
        select_window=select,
        allow_aggregate=allow_aggregate,
    )


def read(path: Path, result: str):
    """Read one consistent revision in a short SQLite read transaction."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        if db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION:
            raise IntegrityError("Not a compact Gold result database")
        row = db.execute(
            "SELECT revision,publication FROM results WHERE result_id=?", (result,)
        ).fetchone()
        if row is None:
            return None
        data = _get(db, row[0])
        version = db.execute("PRAGMA user_version").fetchone()[0]
        head = db.execute("SELECT publication FROM applied").fetchone() if version >= 2 else None
        data["publication"] = head[0] if head else row[1]
        for field in ("reference", "config"):
            if data[field]:
                data[field] = _get(db, data[field])
        return data


def _check_disk(path):
    wal = path.with_name(path.name + "-wal")
    if (wal.exists() and wal.stat().st_size > MIN_FREE) or (
        shutil.disk_usage(path.parent).free < MIN_FREE
    ):
        raise IntegrityError("Migration paused at the disk or WAL limit")


def _business(record):
    return {
        **record,
        "score": (
            {key: value for key, value in record["score"].items() if key != "fecha_calculo"}
            if record["score"]
            else None
        ),
        "scope": {
            key: value
            for key, value in record["scope"].items()
            if key not in {"last_successful_discovery", "evidence_reference"}
        },
    }


def _periods(rows, db, pin, *, surviving=None):
    """Write all result packages and revisions in the caller's transaction."""
    imported = verified = written = 0
    for identity, score, scope, tables, reference, config in rows:
        if surviving is not None:
            surviving.add(identity)
        record = {
            "score": score,
            "scope": scope,
            "tables": tables,
            "reference": reference,
            "config": config,
        }
        for name, values in tables.items():
            if name != "quality_score_components":
                tables[name] = sorted(values, key=canonical)
        raw = canonical(record)
        written += len(raw)
        if written > MAX_TURN:
            raise IntegrityError("Compact migration exceeds the transaction write budget")
        previous = (
            db.execute("SELECT revision FROM results WHERE result_id=?", (identity,)).fetchone()
            if surviving is not None
            else None
        )
        for field in ("reference", "config"):
            record[field] = _hash_put(db, record[field]) if record[field] else None
        old = _get(db, previous[0]) if previous else None
        if old is not None and canonical(_business(old)) == canonical(_business(record)):
            continue
        revision = _hash_put(db, record)
        if (
            score
            and score["tipo_ventana"] == "HOUR"
            and (has_official_total(score["formula_version"]) and scope["estado"] == "READY")
        ):
            comparison = replay({**json.loads(raw), "publication": pin})
            if comparison["official"] != comparison["simulated"]:
                raise IntegrityError(f"Compact simulator differs for {identity}")
            verified += 1
        start = scope["period_start"]
        if start is None:
            raise IntegrityError(f"Compact score scope lacks its industrial start: {identity}")
        if previous:
            action = (
                "WITHDRAWN" if old and old["score"] is not None and score is None else "REVISED"
            )
            db.execute(
                "INSERT INTO revisions VALUES(?,?,?,?)", (identity, pin, previous[0], action)
            )
        db.execute(
            """
            INSERT INTO results VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(result_id) DO UPDATE SET
                production=excluded.production, start=excluded.start, cut=excluded.cut,
                state=excluded.state, publication=excluded.publication, revision=excluded.revision
            WHERE results.revision <> excluded.revision
            """,
            (
                identity,
                scope["id_produccion"],
                start.isoformat(),
                scope["period_end"].isoformat() if scope["period_end"] else None,
                scope["estado"],
                pin,
                revision,
            ),
        )
        imported += 1
    return imported, verified


def _next_publications(root, completed, budget):
    """Keep only the oldest unapplied portion of the confirmed chain in memory."""
    pointer, current = envelope(root)
    head = current["publication_id"]
    upcoming = deque(maxlen=budget)
    for _ in range(pointer["generation"]):
        if current["publication_id"] == completed:
            return head, reversed(upcoming)
        parent = current.get("previous_publication_id")
        if parent is None:
            break
        previous = envelope(root, parent)[1]
        upcoming.append((_archive_manifest(previous), _archive_manifest(current)))
        current = previous
    raise IntegrityError("The compact cursor is outside the confirmed publication chain")


def catch_up(root: Path, path: Path, *, publications: int = 4, max_bytes: int):
    """Apply confirmed changes and withdrawals without rescanning the copied history."""
    if not 1 <= publications <= 32 or max_bytes < MIN_FREE or not path.is_file():
        raise IntegrityError("Catch-up needs a compact database and a valid budget")
    root = root.resolve(strict=True)
    path = path.resolve(strict=True)
    if path.is_relative_to(root):
        raise IntegrityError("The compact store must be outside published Delta")
    _check_disk(path)
    with closing(_writer(path, max_bytes)) as db:
        state = db.execute("SELECT publication,floor,until,next_hour FROM migration").fetchone()
        floor = live_epoch()
        if not state or state[2] != state[3] or floor is None or floor.isoformat() != state[1]:
            raise IntegrityError("Complete the pinned copy under its original T0 before catch-up")
        completed = db.execute("SELECT publication FROM applied").fetchone()
        completed = completed[0] if completed else state[0]
        _, upcoming = _next_publications(root, completed, publications)
        counts: dict[str, int] = defaultdict(int)
        for previous, current in upcoming:
            _check_disk(path)
            parent, pin = previous["publication_id"], current["publication_id"]
            ids = _affected_results(root, previous, current)
            if len(ids) > ROWS_PER_RANGE:
                raise IntegrityError("One confirmed publication exceeds the compact change budget")
            snapshot = Snapshot.open(root, publication_id=pin, scoped=True, table_cache_size=2)
            scores = _groups(snapshot, "quality_scores", "id_resultado", ids)
            scopes = _groups(snapshot, "publication_scope_status", "scope_id", ids)
            records = _records(
                root,
                snapshot,
                floor,
                (r for rows in scores.values() for r in rows),
                (r for rows in scopes.values() for r in rows),
            )
            surviving: set[str] = set()

            with db:
                db.execute("BEGIN IMMEDIATE")
                confirmed = db.execute("SELECT publication FROM applied").fetchone()
                if (confirmed[0] if confirmed else state[0]) != parent:
                    raise IntegrityError("Another process has advanced the compact publication")
                imported, verified = _periods(records, db, pin, surviving=surviving)
                counts["changed"] += imported
                counts["verified"] += verified
                for identity in ids - surviving:
                    prior = db.execute(
                        "SELECT revision FROM results WHERE result_id=?", (identity,)
                    ).fetchone()
                    if prior is not None:
                        db.execute(
                            "INSERT INTO revisions VALUES(?,?,?,'WITHDRAWN')",
                            (identity, pin, prior[0]),
                        )
                        db.execute("DELETE FROM results WHERE result_id=?", (identity,))
                        counts["withdrawn"] += 1
                db.execute(
                    "INSERT INTO applied VALUES(1,?) "
                    "ON CONFLICT(singleton) DO UPDATE SET publication=excluded.publication",
                    (pin,),
                )
            counts["publications"] += 1
            completed = pin
        return {
            "status": "CAUGHT_UP"
            if envelope(root)[0]["publication_id"] == completed
            else "PARTIAL",
            "publication": completed,
            "publications_applied": counts["publications"],
            "changed": counts["changed"],
            "withdrawn": counts["withdrawn"],
            "simulator_verified": counts["verified"],
        }


def migrate(root: Path, path: Path, *, hours: int, max_bytes: int, until: datetime | None = None):
    """Build a reproducible snapshot in short transactions without locking Gold."""
    floor = live_epoch()
    if floor is None:
        raise IntegrityError("Set the existing FENIX_LIVE_T0 before compact migration")
    if not 1 <= hours <= 48 or max_bytes < MIN_FREE:
        raise IntegrityError("Migration hours or database budget are out of range")
    if until is not None and (
        until.tzinfo or until != until.replace(minute=0, second=0, microsecond=0) or until <= floor
    ):
        raise IntegrityError("Migration end must be an industrial hour after T0")
    root = root.resolve(strict=True)
    path = path.resolve()
    if path.is_relative_to(root) or not path.parent.is_dir():
        raise IntegrityError("The destination must be outside the published Delta directory")
    if shutil.disk_usage(path.parent).free < MIN_FREE:
        raise IntegrityError("Insufficient free space for compact migration")
    with closing(_writer(path, max_bytes)) as db:
        state = db.execute("SELECT * FROM migration WHERE singleton=1").fetchone()
        if state is None:
            snapshot = Snapshot.open(root, scoped=True, table_cache_size=2)
            if until is None:
                zone = ZoneInfo(os.environ.get("INGESTA_SOURCE_TIMEZONE", "Europe/Madrid"))
                horizon = datetime.fromisoformat(snapshot.manifest["created_at"])
                horizon = horizon.astimezone(zone).replace(tzinfo=None)
                until = horizon.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            lower = floor.replace(minute=0, second=0, microsecond=0)
            with db:
                db.execute(
                    "INSERT OR IGNORE INTO migration VALUES(1,?,?,?,?,0,0)",
                    (
                        snapshot.publication_id,
                        floor.isoformat(),
                        until.isoformat(),
                        lower.isoformat(),
                    ),
                )
            state = db.execute("SELECT * FROM migration WHERE singleton=1").fetchone()
        _, pin, epoch, end, cursor, imported, verified = state
        if epoch != floor.isoformat():
            raise IntegrityError("Migration T0 differs from its original pin")
        if until is not None and until.isoformat() != end:
            raise IntegrityError("Migration end differs from its original pin")
        lower, until = datetime.fromisoformat(cursor), datetime.fromisoformat(end)
        snapshot = Snapshot.open(root, publication_id=pin, scoped=True, table_cache_size=2)
        for _ in range(hours):
            if lower >= until:
                break
            _check_disk(path)
            upper = lower + timedelta(hours=1)
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT next_hour FROM migration").fetchone()[0] != lower.isoformat():
                    raise IntegrityError("Another process has advanced the compact migration")
                counts = _periods(_turn(root, snapshot, floor, lower, upper), db, pin)
                imported += counts[0]
                verified += counts[1]
                db.execute(
                    "UPDATE migration SET next_hour=?, imported=?, verified=? WHERE singleton=1",
                    (upper.isoformat(), imported, verified),
                )
            lower = upper
        files = [path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")]
        stats = [file.stat() for file in files if file.is_file()]
        blocks = [getattr(stat, "st_blocks", None) for stat in stats]
        physical = sum(int(block) for block in blocks if block is not None) * 512
        return {
            "status": "PINNED_COPY_COMPLETE" if lower == until else "PARTIAL",
            "source_publication": pin,
            "next_hour": lower.isoformat(),
            "imported": imported,
            "simulator_verified": verified,
            "database_bytes": path.stat().st_size,
            "allocated_bytes": physical if None not in blocks else None,
        }
