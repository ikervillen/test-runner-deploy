"""Atomic Gold publications. Read pins are logical generations, not database copies."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pyarrow as pa

from app.infrastructure.query_work import query_checkpoint

from .common import IntegrityError, canonical, digest, utc_now
from .contracts import CONTRACT_VERSION, CONTRACTS, contract_id, ordered, validate
from .mia_moments import MOMENTS_TABLE, PREFIX, VALUE_COLUMNS, VALUES, LiveMoments
from .publications import CommitConflict, Snapshot, chunk_delete_predicate, commit_scope
from .schemas import KEYS, SCHEMAS, check_row

DATABASE = "gold.sqlite"
TEMPORARY = {"inspection_bases"}
APPLICATION_ID = 0x46474F53
PAGE_LIMIT = 1_000_000_000
WAL_LIMIT = 64 * 1024 * 1024
MIN_FREE = 128 * 1024 * 1024
TURN_LIMIT = 32 * 1024 * 1024
BATCH_SIZE = 512
UNSPECIFIED = object()
INDEXED = {
    "id_resultado",
    "id_produccion",
    "scope_id",
    "reference_id",
    "id_base_zc",
    "inspected_basis_id",
    "capacity_basis_id",
    "inicio",
    "corte",
    "period_start",
    "periodo_inicio",
    "fecha_on",
}


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def _sqlite_type(field):
    if pa.types.is_boolean(field.type) or pa.types.is_integer(field.type):
        return "INTEGER"
    if pa.types.is_floating(field.type):
        return "REAL"
    return "TEXT"


def _value(value):
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            raise IntegrityError("Gold SQLite needs industrial local timestamps")
        return value.isoformat(timespec="microseconds")
    if isinstance(value, date):
        return value.isoformat()
    return value


def _decode(name, row):
    output = dict(row)
    for field in SCHEMAS[name]:
        value = output.get(field.name)
        if value is None:
            continue
        if pa.types.is_timestamp(field.type):
            output[field.name] = datetime.fromisoformat(value)
        elif pa.types.is_date(field.type):
            output[field.name] = date.fromisoformat(value)
        elif pa.types.is_boolean(field.type):
            output[field.name] = bool(value)
    return output


def _fields(name):
    return ", ".join(_quoted(field) for field in SCHEMAS[name].names)


def _schema(db):
    db.execute(MOMENTS_TABLE)
    db.execute(
        "CREATE TABLE IF NOT EXISTS pins("
        "generation INTEGER PRIMARY KEY, publication TEXT UNIQUE NOT NULL, manifest TEXT NOT NULL)"
    )
    for name in ordered():
        table = _quoted(name)
        cols = ", ".join(f"{_quoted(f.name)} {_sqlite_type(f)}" for f in SCHEMAS[name])
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {table}("
            f"row_key TEXT NOT NULL, born INTEGER NOT NULL, dead INTEGER, {cols}, "
            "PRIMARY KEY(row_key,born)) WITHOUT ROWID"
        )
        db.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {_quoted(name + '_effective')} "
            f"ON {table}(row_key) WHERE dead IS NULL"
        )
        for field in sorted(INDEXED.intersection(SCHEMAS[name].names)):
            db.execute(
                f"CREATE INDEX IF NOT EXISTS {_quoted(name + '_idx_' + field)} "
                f"ON {table}({_quoted(field)})"
            )
    db.execute(f"CREATE INDEX IF NOT EXISTS mia_rows_born ON {VALUES}(born)")
    db.execute(f"CREATE INDEX IF NOT EXISTS mia_rows_dead ON {VALUES}(dead) WHERE dead IS NOT NULL")
    db.execute(f"PRAGMA application_id={APPLICATION_ID}")


def _open_database(path: Path, *, writing=False, limit=PAGE_LIMIT):
    if writing:
        wal = path.with_name(path.name + "-wal")
        if shutil.disk_usage(path.parent).free < MIN_FREE or (
            wal.is_file() and wal.stat().st_size >= WAL_LIMIT
        ):
            raise IntegrityError("Gold SQLite disk or WAL budget exhausted")
        target = path.as_uri() + "?mode=rwc"
    else:
        if not path.is_file():
            raise FileNotFoundError(path)
        target = path.as_uri() + "?mode=ro"
    try:
        db = sqlite3.connect(target, uri=True, timeout=2)
    except sqlite3.Error as exc:
        raise IntegrityError(f"Native Gold SQLite is unavailable: {exc}") from exc
    db.row_factory = sqlite3.Row
    try:
        identity = db.execute("PRAGMA application_id").fetchone()[0]
        if identity != APPLICATION_ID and (
            not writing or identity or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        ):
            raise IntegrityError("Invalid native Gold SQLite database")
        if writing:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA wal_autocheckpoint=256")
            db.execute("PRAGMA journal_size_limit=4194304")
            db.execute("PRAGMA temp_store=FILE")
            page = db.execute("PRAGMA page_size").fetchone()[0]
            count = db.execute("PRAGMA page_count").fetchone()[0]
            if count > limit // page:
                raise IntegrityError("Gold SQLite page budget exhausted")
            db.execute(f"PRAGMA max_page_count={limit // page}")
            if identity == 0:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    _schema(db)
        db.execute("PRAGMA cache_size=-4096")
        return db
    except BaseException:
        db.close()
        raise


def _manifest(db, publication=None):
    row = (
        db.execute("SELECT manifest FROM pins ORDER BY generation DESC LIMIT 1").fetchone()
        if publication is None
        else db.execute("SELECT manifest FROM pins WHERE publication=?", (publication,)).fetchone()
    )
    if row is None:
        raise FileNotFoundError("Gold SQLite publication is not retained")
    manifest = json.loads(row[0])
    correct = digest({k: v for k, v in manifest.items() if k != "manifest_hash"})
    if manifest.get("manifest_hash") != correct:
        raise IntegrityError("Invalid SQLite Gold manifest checksum")
    return manifest


def sqlite_envelope(root, publication=None):
    with closing(_open_database(root / DATABASE)) as db:
        db.execute("BEGIN")
        head = _manifest(db)
        requested = _manifest(db, publication) if publication else head
    return {
        "publication_id": head["publication_id"],
        "generation": head["generation"],
        "manifest_hash": head["manifest_hash"],
    }, requested


def _pruning(name, predicates):
    """Translate only positive SQL pruning. Arrow still checks the exact expression."""
    if not predicates:
        return "", []

    def term(value):
        return (
            isinstance(value, (tuple, list))
            and len(value) == 3
            and isinstance(value[0], str)
            and isinstance(value[1], str)
        )

    filters = [predicates] if term(predicates[0]) else predicates
    known = set(SCHEMAS[name].names)
    alternatives, args = [], []
    for group in filters:
        terms = []
        for condition in group:
            if not term(condition):
                return "", []
            field, op, value = condition
            if field not in known or value is None:
                continue
            column = _quoted(field)
            if op in {"=", "==", "<", "<=", ">", ">="}:
                terms.append(f"{column} {op} ?")
                args.append(_value(value))
            elif op == "in" and 0 < len(value) <= 512 and None not in value:
                terms.append(f"{column} IN ({','.join('?' for _ in value)})")
                args.extend(_value(item) for item in value)
        if not terms:
            # One unconstrained alternative means there is no safe SQL filter.
            return "", []
        alternatives.append("(" + " AND ".join(terms) + ")")
    return " AND (" + " OR ".join(alternatives) + ")", args


class SQLiteSnapshot(Snapshot):
    """A retained, transactionally consistent Gold generation."""

    def batches(
        self,
        name,
        *,
        columns=None,
        expression=None,
        batch_size=BATCH_SIZE,
        max_rows=250_000,
        file_pruning_predicate=None,
        on_scan=None,
        on_decode=None,
        on_candidates=None,
        on_files=None,
        pushdown=False,
    ):
        del pushdown
        ref = self.ref(name)
        generation = self.manifest["generation"]
        filters, values = _pruning(name, file_pruning_predicate)
        fields = (
            _fields(name)
            if expression is not None or columns is None
            else ", ".join(_quoted(field) for field in columns)
        )
        schema = SCHEMAS[name]
        if expression is None and columns is not None:
            schema = pa.schema([schema.field(field) for field in columns])
        with closing(_open_database(self.root / DATABASE)) as db:
            db.execute("BEGIN")
            if (
                _manifest(db, self.publication_id)["manifest_hash"]
                != self.manifest["manifest_hash"]
            ):
                raise IntegrityError("Native Gold read pin changed")
            cursor = db.execute(
                f"SELECT {fields} FROM {_quoted(ref['name'])} "
                f"WHERE born<=? AND (dead IS NULL OR dead>?) {filters}",
                (generation, generation, *values),
            )
            count = 0
            decoded = 0
            if on_candidates:
                on_candidates(0)
            if on_files:
                on_files(())
            while rows := cursor.fetchmany(min(batch_size, BATCH_SIZE)):
                batch = pa.RecordBatch.from_pylist([_decode(name, row) for row in rows], schema)
                query_checkpoint(batch.nbytes, name)
                decoded += batch.num_rows
                if decoded > max_rows * 4:
                    raise IntegrityError(f"{name}: retained row scan budget exceeded")
                if on_decode:
                    on_decode(batch.num_rows)
                if expression is not None:
                    batch = batch.filter(expression)
                    if columns is not None:
                        batch = batch.select(columns)
                if not batch.num_rows:
                    continue
                count += batch.num_rows
                if count > max_rows:
                    raise IntegrityError(f"{name}: per-scope row budget exceeded")
                if on_scan:
                    on_scan(batch.num_rows)
                yield batch

    def _verify_files(self, name, paths):
        if paths:
            raise IntegrityError(f"{name}: unexpected Delta file in native Gold cache")

    def table(self, name):
        raise IntegrityError(f"{name}: file-level Delta operations are unavailable in native Gold")


def _delete_sql(predicate):
    # The existing scope builder only emits validated values and fixed column names.
    return re.sub(
        r"timestamp '([0-9-]+ [0-9:]+)'",
        lambda match: "'" + _value(datetime.fromisoformat(match[1])) + "'",
        predicate,
    )


def _changed(db, name, rows, generation, predicate, withdrawn, budget):
    table = _quoted(name)
    fields = _fields(name)
    schema = SCHEMAS[name]
    cols = ", ".join(f"{_quoted(f.name)} {_sqlite_type(f)}" for f in schema)
    db.execute(f"CREATE TEMP TABLE incoming(row_key TEXT PRIMARY KEY, {cols}) WITHOUT ROWID")
    try:

        def encoded():
            for raw in rows:
                row = check_row(name, raw)
                if name == "quality_scores":
                    row["basis_publication_id"] = None
                budget[0] += len(canonical(row))
                if budget[0] > TURN_LIMIT:
                    raise IntegrityError("Native Gold transaction write budget exhausted")
                yield (
                    digest([row[k] for k in KEYS[name]]),
                    *(_value(row[key]) for key in schema.names),
                )

        values = ",".join("?" for _ in range(len(schema) + 1))
        db.executemany(f"INSERT INTO incoming VALUES({values})", encoded())
        changed = " OR ".join(
            f"t.{_quoted(key)} IS NOT s.{_quoted(key)}"
            for key in schema.names
            if not (name == "quality_scores" and key in {"fecha_calculo", "basis_publication_id"})
            and not (
                name == "publication_scope_status"
                and key in {"last_successful_discovery", "evidence_reference"}
            )
        )
        closed = db.execute(
            f"UPDATE {table} AS t SET dead=? WHERE dead IS NULL AND EXISTS("
            f"SELECT 1 FROM incoming AS s WHERE s.row_key=t.row_key AND ({changed}))",
            (generation,),
        ).rowcount
        if predicate is not None or withdrawn:
            clauses, args = ([f"({_delete_sql(predicate)})"] if predicate else []), []
            if withdrawn:
                clauses.append(f"id_resultado IN ({','.join('?' for _ in withdrawn)})")
                args.extend(withdrawn)
            deletion = f"AND ({' OR '.join(clauses)})" if clauses and predicate != "" else ""
            closed += db.execute(
                f"UPDATE {table} AS t SET dead=? WHERE dead IS NULL {deletion} "
                "AND NOT EXISTS(SELECT 1 FROM incoming AS s WHERE s.row_key=t.row_key)",
                (generation, *args) if deletion else (generation,),
            ).rowcount
        inserted = db.execute(
            f"INSERT INTO {table}(row_key,born,{fields}) SELECT s.row_key,?,"
            f"{', '.join('s.' + _quoted(k) for k in schema.names)} FROM incoming AS s "
            f"WHERE NOT EXISTS(SELECT 1 FROM {table} AS t "
            "WHERE t.row_key=s.row_key AND t.dead IS NULL)",
            (generation,),
        ).rowcount
        if name == VALUES and (closed or inserted):
            columns = ", ".join(VALUE_COLUMNS)
            index = LiveMoments(connection=db)
            index.apply_native(
                db.execute(
                    f"SELECT {columns} FROM {VALUES} WHERE born=? AND reference_id>=?",
                    (generation, PREFIX),
                ),
                db.execute(
                    f"SELECT {columns} FROM {VALUES} WHERE dead=? AND reference_id>=?",
                    (generation, PREFIX),
                ),
            )
        return closed, inserted
    finally:
        db.execute("DROP TABLE incoming")


class SQLitePublisher:
    def __init__(
        self,
        root,
        *,
        environment,
        plant,
        failpoint=None,
        limit=PAGE_LIMIT,
        verified_base=UNSPECIFIED,
    ):
        self.root = root.resolve()
        self.environment, self.plant = environment, plant
        self.failpoint = failpoint or (lambda _: None)
        self.limit = limit
        self.verified_base = verified_base

    def publish(
        self,
        snapshot,
        tables,
        *,
        config_id,
        cutoff,
        coverage,
        replace_ids=None,
        hours=None,
        result_ids=None,
        fact_bounds=None,
        lock_timeout=0,
    ):
        del lock_timeout
        if (snapshot.manifest["environment"], snapshot.manifest["plant"]) != (
            self.environment,
            self.plant,
        ):
            raise IntegrityError("Input environment/plant differs from native Gold")
        if self.root.is_relative_to(snapshot.root) or snapshot.root.is_relative_to(self.root):
            raise IntegrityError("Native Gold and inputs must be independent")
        validate(tables, complete=set(tables) == set(CONTRACTS))
        scope = commit_scope(replace_ids, hours)
        operation = digest(["gold-v1", snapshot.publication_id, config_id, cutoff, scope])
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / DATABASE
        with closing(_open_database(path, writing=True, limit=self.limit)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            try:
                previous = _manifest(db)
            except FileNotFoundError:
                previous = None
            if previous is None and (self.root / "current.json").is_file():
                raise IntegrityError("Existing Delta Gold must be staged before native activation")
            if previous and (previous["environment"], previous["plant"]) != (
                self.environment,
                self.plant,
            ):
                raise IntegrityError("Native Gold store belongs to another plant or environment")
            actual_base = previous["publication_id"] if previous else None
            if self.verified_base is not UNSPECIFIED:
                expected = self.verified_base.publication_id if self.verified_base else None
                if expected != actual_base:
                    raise CommitConflict("The native Gold base changed during calculation")
            if previous and previous.get("previous_publication_id") == operation:
                raise IntegrityError("A superseded Gold operation cannot be replayed")
            generation = previous["generation"] + 1 if previous else 1
            stamp = utc_now()
            refs = {ref["name"]: ref for ref in previous["tables"]} if previous else {}
            budget = [0]
            effects = {}
            removed = getattr(tables, "withdrawn_scores", ())
            for name in ordered(tables):
                if name in TEMPORARY:
                    refs.setdefault(
                        name, {"name": name, "operation_id": operation, "delta_version": generation}
                    )
                    continue
                source = (
                    tables.store.iter_rows(name)
                    if name in getattr(tables, "spilled", ())
                    else tables[name]
                )
                predicate = chunk_delete_predicate(
                    name, replace_ids, hours, result_ids, fact_bounds
                )
                closed, inserted = _changed(
                    db,
                    name,
                    source,
                    generation,
                    predicate,
                    removed if "id_resultado" in SCHEMAS[name].names else (),
                    budget,
                )
                if closed or inserted or name not in refs:
                    refs[name] = {
                        "name": name,
                        "operation_id": operation,
                        "delta_version": generation,
                    }
                if closed or inserted:
                    effects[name] = {"replaced_or_withdrawn": closed, "inserted": inserted}
                self.failpoint(f"commit:{name}")
            if actual_base == operation:
                if effects:
                    raise IntegrityError(
                        "Repeating a native Gold operation produced different rows"
                    )
                outcome = {"status": "UNCHANGED", "publication_id": operation}
            elif (
                previous
                and not effects
                and (previous["coverage"], previous["config_id"]) == (coverage, config_id)
            ):
                outcome = {"status": "UNCHANGED", "publication_id": previous["publication_id"]}
            else:
                manifest = {
                    "schema_id": "fenix-gold-sqlite-v1",
                    "storage": "sqlite",
                    "generation": generation,
                    "publication_id": operation,
                    "input_publication_id": snapshot.publication_id,
                    "previous_publication_id": previous["publication_id"] if previous else None,
                    "config_id": config_id,
                    "created_at": stamp,
                    "coverage": coverage,
                    "environment": self.environment,
                    "plant": self.plant,
                    "contract": {"version": CONTRACT_VERSION, "id": contract_id()},
                    "tables": [refs[name] for name in sorted(refs)],
                    "dependencies": [],
                }
                manifest["manifest_hash"] = digest(manifest)
                db.execute(
                    "INSERT INTO pins VALUES(?,?,?)", (generation, operation, canonical(manifest))
                )
                if generation > 2:
                    for name in ordered():
                        db.execute(f"DELETE FROM {_quoted(name)} WHERE dead<=?", (generation - 1,))
                    db.execute("DELETE FROM pins WHERE generation<?", (generation - 1,))
                self.failpoint("promoted")
                outcome = {"status": "PUBLISHED", "publication_id": operation, "changes": effects}
        from .sqlite_migration import sweep_if_retired

        sweep_if_retired(self.root)
        return outcome
