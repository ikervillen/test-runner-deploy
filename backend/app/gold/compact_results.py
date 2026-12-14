"""Import one acknowledged Gold publication into a compact, independent store."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import zlib
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pyarrow.dataset as ds

from .common import IntegrityError, canonical, digest, live_epoch
from .live_retention import DETAILS
from .publications import Snapshot
from .schemas import SCHEMAS
from .score_policy import configuration
from .score_simulation import _simulate
from .scoring import has_official_total

FORMAT = 1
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
        if (identity, version) != (APPLICATION, FORMAT) and (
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


def _groups(snapshot, name, key, values, *, lower=None, upper=None):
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


def _basis_tables(root, snapshot, scores):
    """Read each referenced basis generation once per bounded time range."""
    generations = defaultdict(list)
    for score in scores:
        generations[score.get("basis_publication_id") or snapshot.publication_id].append(score)
    for pin, group in generations.items():
        pinned = (
            snapshot
            if pin == snapshot.publication_id
            else Snapshot.open(root, publication_id=pin, scoped=True, table_cache_size=2)
        )
        ids = {score["id_resultado"] for score in group}
        components = _groups(pinned, "quality_score_components", "id_resultado", ids)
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
    scores = {
        row["id_resultado"]: row
        for row in _hour_rows(snapshot, "quality_scores", "inicio", lower, upper)
        if row["fin"] > floor
    }
    scopes = {
        row["scope_id"]: row
        for row in _hour_rows(snapshot, "publication_scope_status", "period_start", lower, upper)
        if row["period_end"] is None or row["period_end"] > floor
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


def replay(record, changes=None):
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
        data["publication"] = row[1]
        for field in ("reference", "config"):
            if data[field]:
                data[field] = _get(db, data[field])
        return data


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
            wal = path.with_name(path.name + "-wal")
            if (wal.exists() and wal.stat().st_size > MIN_FREE) or (
                shutil.disk_usage(path.parent).free < MIN_FREE
            ):
                raise IntegrityError("Migration paused at the disk or WAL limit")
            upper = lower + timedelta(hours=1)
            written = 0
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT next_hour FROM migration").fetchone()[0] != lower.isoformat():
                    raise IntegrityError("Another process has advanced the compact migration")
                for identity, score, scope, tables, reference, config in _turn(
                    root, snapshot, floor, lower, upper
                ):
                    record = {
                        "publication": pin,
                        "score": score,
                        "scope": scope,
                        "tables": tables,
                        "reference": reference,
                        "config": config,
                    }
                    for name, values in tables.items():
                        if name != "quality_score_components":
                            tables[name] = sorted(values, key=canonical)
                    # Check the serialized package used by the independent reader.
                    if (
                        score
                        and score["tipo_ventana"] == "HOUR"
                        and has_official_total(score["formula_version"])
                        and scope["estado"] == "READY"
                    ):
                        comparison = replay(json.loads(canonical(record)))
                        if comparison["official"] != comparison["simulated"]:
                            raise IntegrityError(f"Compact simulator differs for {identity}")
                        verified += 1
                    written += len(canonical(record))
                    if written > MAX_TURN:
                        raise IntegrityError("Compact migration exceeds the per-hour write budget")
                    del record["publication"]
                    for field in ("reference", "config"):
                        record[field] = _hash_put(db, record[field]) if record[field] else None
                    revision = _hash_put(db, record)
                    db.execute(
                        """
                        INSERT INTO results VALUES(?,?,?,?,?,?,?)
                        ON CONFLICT(result_id) DO UPDATE SET
                            production=excluded.production, start=excluded.start, cut=excluded.cut,
                            state=excluded.state, publication=excluded.publication,
                            revision=excluded.revision
                        WHERE results.revision <> excluded.revision
                        """,
                        (
                            identity,
                            scope["id_produccion"],
                            lower.isoformat(),
                            scope["period_end"].isoformat() if scope["period_end"] else None,
                            scope["estado"],
                            pin,
                            revision,
                        ),
                    )
                    imported += 1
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
