"""Prepare a native Gold database from a frozen, confirmed Delta generation."""

from contextlib import closing
from pathlib import Path

from .common import IntegrityError, canonical, digest, live_epoch, read_json
from .contracts import ordered
from .mia_moments import VALUES, LiveMoments
from .publications import Snapshot, envelope, native_active
from .schemas import KEYS, SCHEMAS, check_row
from .sqlite_publications import (
    BATCH_SIZE,
    DATABASE,
    PAGE_LIMIT,
    TEMPORARY,
    _fields,
    _open_database,
    _quoted,
    _value,
)


def _insert_batch(db, name, batch):
    fields = _fields(name)
    target = _quoted(name)
    schema = SCHEMAS[name]
    insert = (
        f"INSERT INTO {target}(row_key,born,{fields}) VALUES"
        f" (?,1,{','.join('?' for _ in schema)}) ON CONFLICT(row_key,born) DO NOTHING"
    )
    inserted = []
    for raw in batch.to_pylist():
        row = check_row(name, raw)
        key = digest([row[k] for k in KEYS[name]])
        values = tuple(_value(row[k]) for k in schema.names)
        if db.execute(insert, (key, *values)).rowcount:
            if name == VALUES:
                inserted.append(row)
        else:
            previous = db.execute(
                f"SELECT {fields} FROM {target} WHERE row_key=? AND born=1", (key,)
            ).fetchone()
            if tuple(previous or ()) != values:
                raise IntegrityError(f"The staged {name} row differs from its fixed source")
    if inserted:
        LiveMoments(connection=db).apply_native(inserted)


def _archive_requirements(source, db):
    """Count retained Parquet records that a single Delta pin cannot certify."""
    earlier = obsolete_or_revised = 0
    for index in sorted((source / "live-archive" / "days").glob("*/index.json")):
        for row in read_json(index)["revisions"]:
            if not row["official"]:
                obsolete_or_revised += 1
                continue
            exists = db.execute(
                "SELECT 1 FROM quality_scores WHERE id_resultado=? LIMIT 1",
                (row["id_resultado"],),
            ).fetchone()
            earlier += int(exists is None)
    return earlier, obsolete_or_revised


def stage(source: Path, destination: Path, *, max_bytes=PAGE_LIMIT):
    """Create SQL rows by streamed batches. Nobody can activate this copy implicitly."""
    source, destination = source.resolve(strict=True), destination.resolve(strict=True)
    if source.is_relative_to(destination) or destination.is_relative_to(source):
        raise IntegrityError("Native staging and Delta Gold must be separate")
    if native_active(source) or native_active(destination):
        raise IntegrityError("Native staging requires a Delta source and an inactive destination")
    floor = live_epoch()
    if floor is None:
        raise IntegrityError("A native Gold copy requires the original FENIX_LIVE_T0")
    snapshot = Snapshot.open(source, require_gold_contract=True, scoped=True, table_cache_size=2)
    pin = snapshot.publication_id
    path = destination / DATABASE
    with closing(_open_database(path, writing=True, limit=max_bytes)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS seed_pin(pin TEXT PRIMARY KEY, floor TEXT)")
            old = db.execute("SELECT pin,floor FROM seed_pin").fetchone()
            if old is not None and tuple(old) != (pin, floor.isoformat()):
                raise IntegrityError("The native stage belongs to a different source or T0")
            db.execute("INSERT OR IGNORE INTO seed_pin VALUES(?,?)", (pin, floor.isoformat()))
            db.execute(
                "CREATE TABLE IF NOT EXISTS seed_tables(name TEXT PRIMARY KEY, rows INTEGER)"
            )
        for name in ordered():
            if db.execute("SELECT 1 FROM seed_tables WHERE name=?", (name,)).fetchone():
                continue
            if name in TEMPORARY:
                with db:
                    db.execute("INSERT OR IGNORE INTO seed_tables VALUES(?,0)", (name,))
                continue
            rows = 0
            for batch in snapshot.batches(name, max_rows=2**63 - 1, batch_size=BATCH_SIZE):
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    _insert_batch(db, name, batch)
                rows += batch.num_rows
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute(f"SELECT COUNT(*) FROM {_quoted(name)}").fetchone()[0] != rows:
                    raise IntegrityError(f"Native {name} row count does not equal source")
                db.execute("INSERT OR IGNORE INTO seed_tables VALUES(?,?)", (name, rows))
        if envelope(source)[0]["publication_id"] != pin:
            raise IntegrityError("Legacy Gold advanced during native staging")
        earlier, revised = _archive_requirements(source, db)
        manifest = {
            **snapshot.manifest,
            "storage": "sqlite",
            "generation": 1,
            "previous_publication_id": None,
            "dependencies": [],
            "config_id": None,
        }
        manifest.pop("manifest_hash", None)
        manifest["manifest_hash"] = digest(manifest)
        with db:
            db.execute(
                "INSERT OR IGNORE INTO pins VALUES(?,?,?)",
                (1, pin, canonical(manifest)),
            )
        return {
            "status": "STAGED",
            "source_publication": pin,
            "t0": floor.isoformat(),
            "tables": dict(db.execute("SELECT name,rows FROM seed_tables")),
            "archive_only_unmigrated": earlier,
            "archived_revisions_to_certify": revised,
            "sqlite_bytes": path.stat().st_size,
        }
