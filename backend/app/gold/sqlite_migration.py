"""Prepare a native Gold database from a frozen, confirmed Delta generation."""

from contextlib import closing, suppress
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


def stage(source: Path, destination: Path, *, max_bytes=PAGE_LIMIT, contained=False):
    """Create SQL rows by streamed batches. Nobody can activate this copy implicitly."""
    source, destination = source.resolve(strict=True), destination.resolve(strict=True)
    if contained:
        if destination != source:
            raise IntegrityError("Contained native staging must use the Delta Gold directory")
    elif source.is_relative_to(destination) or destination.is_relative_to(source):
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


BUDGET = 2 * 1024**3
KEEP = frozenset({"gold.sqlite", "gold.sqlite-wal", "gold.sqlite-shm", "native-sqlite.json"})
_COMPACT = 0x46474F4C


def commit(root: Path) -> dict:
    """Verify SQLite, switch the reader, then delete Delta and archived Parquet."""
    root = root.resolve(strict=True)
    before = _bytes(root)
    if native_active(root):
        deleted = _delete_residue(root) if _residue(root) else 0
        _checkpoint(root)
        remaining = _bytes(root)
        return _report("NATIVE" if deleted == 0 else "RETIRED", root, before, remaining, deleted)
    floor = live_epoch()
    if floor is None:
        raise IntegrityError("A native Gold copy requires the original FENIX_LIVE_T0")
    staged = stage(root, root, contained=True)
    with closing(_open_database(root / DATABASE, writing=True)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            archive = _import_archive(root, db)
            simulator = _import_simulator(root, db)
            configs = _import_configs(root, db)
        _verify(db, floor, staged, archive, simulator)
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS cutover(done INTEGER PRIMARY KEY CHECK(done=1))")
            db.execute("INSERT OR IGNORE INTO cutover VALUES(1)")
    from .common import atomic_json

    atomic_json(root / "native-sqlite.json", {"schema_id": "fenix-gold-sqlite-v1"})
    deleted = _delete_residue(root)
    _checkpoint(root)
    remaining = _bytes(root)
    report = _report("RETIRED", root, before, remaining, deleted)
    report.update(
        source_publication=staged["source_publication"],
        tables=staged["tables"],
        archive_revisions=archive["revisions"],
        official_archive=archive["official"],
        archive_scores_inserted=archive["inserted"],
        simulator_results=simulator["results"],
        configs=configs,
    )
    return report


def sweep_if_retired(root: Path) -> None:
    """Drop any Delta or Parquet that reappears after the definitive switch."""
    if not native_active(root) or not (root / DATABASE).is_file():
        return
    with closing(_open_database(root / DATABASE)) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='cutover'").fetchone() is None:
            return
        if db.execute("SELECT done FROM cutover").fetchone() is None:
            return
    if _residue(root):
        _delete_residue(root)
        _checkpoint(root)


def official_payload(root: Path, result: str):
    """Archived hour that the live tables no longer contain."""
    if result in _live_ids(root):
        return None
    for record in _payloads(root, official=True) or ():
        if record.get("id_resultado") == result:
            return record
    return None


def all_payloads(root: Path):
    return _payloads(root)


def simulator_record(root: Path, result: str):
    """Simulator package stored in the native database after the compact file is gone."""
    path = root / DATABASE
    if not path.is_file():
        return None
    with closing(_open_database(path)) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='results'").fetchone() is None:
            return None
        row = db.execute(
            "SELECT revision,publication FROM results WHERE result_id=?", (result,)
        ).fetchone()
        if row is None:
            return None
        from .compact_results import _get

        data = _get(db, row[0])
        head = (
            db.execute("SELECT publication FROM applied").fetchone()
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='applied'").fetchone()
            else None
        )
        data["publication"] = head[0] if head else row[1]
        for field in ("reference", "config"):
            if data.get(field):
                data[field] = _get(db, data[field])
        return data


def config_document(root: Path, config_id: str):
    path = root / DATABASE
    if not path.is_file():
        return None
    with closing(_open_database(path)) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='score_configs'").fetchone() is None:
            return None
        row = db.execute(
            "SELECT payload FROM score_configs WHERE config_id=?", (config_id,)
        ).fetchone()
    if row is None:
        return None
    import json

    return json.loads(row[0])


def attach_archived(root, page, floor, end, cutoff):
    """Add official archive hours that are absent from the live SQLite tables."""
    from .live_retention import _open_after, _page

    live = _live_ids(root)
    extras = [
        record
        for record in _payloads(root, official=True) or ()
        if record.get("id_resultado") not in live and _open_after(record, floor, end)
    ]
    if not extras:
        return page
    side = _page(root, extras, floor, end, cutoff)
    by_start = {shift["start"]: shift for shift in page["shifts"]}
    for shift in side["shifts"]:
        current = by_start.get(shift["start"])
        if current is None:
            page["shifts"].append(shift)
            by_start[shift["start"]] = shift
            continue
        have = {hour["start"] for hour in current["hours"]}
        for hour in shift["hours"]:
            if hour["start"] not in have:
                current["hours"].append(hour)
    page["shifts"].sort(key=lambda shift: shift["start"])
    return page


def _report(status, root, before, remaining, deleted):
    with closing(_open_database(root / DATABASE)) as db:
        floor = db.execute("SELECT floor FROM seed_pin").fetchone()
    return {
        "status": status,
        "t0": floor[0] if floor else None,
        "deleted_bytes": deleted if deleted else max(0, before - remaining),
        "remaining_bytes": remaining,
        "within_budget": remaining <= BUDGET,
        "justification": (
            "Remaining bytes are gold.sqlite: current industrial scores, archived revisions "
            "and simulator bases. Delta tables, publications, evidence and Parquet were removed."
        ),
        "kept": sorted(path.name for path in root.iterdir() if path.is_file()),
    }


def _import_archive(root, db):
    days = root / "live-archive" / "days"
    if not days.is_dir():
        return {"revisions": 0, "official": 0, "inserted": 0}
    import json
    import zlib

    import pyarrow.dataset as ds
    import pyarrow.parquet as pq

    db.execute(
        "CREATE TABLE IF NOT EXISTS archived_hours("
        "result_id TEXT NOT NULL, revision TEXT NOT NULL, hour TEXT NOT NULL, "
        "official INTEGER NOT NULL, payload BLOB NOT NULL, PRIMARY KEY(result_id, revision))"
    )
    loaded = {}
    revisions = official = inserted = 0
    for index in sorted(days.glob("*/index.json")):
        for row in read_json(index)["revisions"]:
            fragment = row["fragment"]
            if fragment not in loaded:
                path = within_archive(root, fragment)
                if not path.is_file():
                    raise IntegrityError(f"Archive fragment is missing: {fragment}")
                loaded[fragment] = pq.read_table(path, columns=["revision", "payload"])
            matched = loaded[fragment].filter(ds.field("revision") == row["revision"])
            if matched.num_rows != 1:
                raise IntegrityError("Archive fragment does not contain its revision")
            raw = matched.column("payload")[0].as_py()
            record = json.loads(raw)
            db.execute(
                "INSERT OR REPLACE INTO archived_hours VALUES(?,?,?,?,?)",
                (
                    row["id_resultado"],
                    row["revision"],
                    row["hour"],
                    int(bool(row["official"])),
                    zlib.compress(raw.encode()),
                ),
            )
            revisions += 1
            if row["official"]:
                official += 1
                inserted += _insert_score(db, record)
    return {"revisions": revisions, "official": official, "inserted": inserted}


def within_archive(root, relative):
    from .common import within

    return within(root / "live-archive", relative)


def _insert_score(db, record) -> int:
    score = record.get("score")
    identity = score.get("id_resultado") if isinstance(score, dict) else None
    if not identity:
        return 0
    if db.execute(
        "SELECT 1 FROM quality_scores WHERE id_resultado=? AND dead IS NULL", (identity,)
    ).fetchone():
        return 0
    try:
        from pyarrow import RecordBatch

        from .live_retention import _restore_times

        row = check_row("quality_scores", _restore_times(score))
        _insert_batch(
            db, "quality_scores", RecordBatch.from_pylist([row], schema=SCHEMAS["quality_scores"])
        )
    except IntegrityError:
        return 0
    return 1


def _import_simulator(root, db):
    import sqlite3

    db.execute(
        "CREATE TABLE IF NOT EXISTS objects("
        "hash TEXT PRIMARY KEY, payload BLOB NOT NULL) WITHOUT ROWID"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS results("
        "result_id TEXT PRIMARY KEY, production TEXT, start TEXT NOT NULL, cut TEXT, "
        "state TEXT NOT NULL, publication TEXT NOT NULL, revision TEXT NOT NULL) WITHOUT ROWID"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS applied("
        "singleton INTEGER PRIMARY KEY CHECK(singleton=1), publication TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS revisions("
        "result_id TEXT NOT NULL, publication TEXT NOT NULL, previous TEXT NOT NULL, "
        "action TEXT NOT NULL, PRIMARY KEY(result_id, publication)) WITHOUT ROWID"
    )
    found = set()
    for path in sorted(root.rglob("*.sqlite")):
        if path.name == DATABASE or not path.is_file():
            continue
        src = sqlite3.connect(path)
        try:
            if src.execute("PRAGMA application_id").fetchone()[0] != _COMPACT:
                continue
            if src.execute("SELECT 1 FROM sqlite_schema WHERE name='results'").fetchone() is None:
                continue
            for table in ("objects", "results", "applied", "revisions"):
                if (
                    src.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (table,)).fetchone()
                    is None
                ):
                    continue
                columns = [item[1] for item in src.execute(f"PRAGMA table_info({table})")]
                rows = src.execute(f"SELECT {','.join(columns)} FROM {table}").fetchall()
                if rows:
                    marks = ",".join("?" for _ in columns)
                    db.executemany(f"INSERT OR IGNORE INTO {table} VALUES({marks})", rows)
            found.update(row[0] for row in src.execute("SELECT result_id FROM results"))
        finally:
            src.close()
    return {"results": len(found)}


def _import_configs(root, db) -> int:
    folder = root / "configs"
    if not folder.is_dir():
        return 0
    db.execute(
        "CREATE TABLE IF NOT EXISTS score_configs("
        "config_id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
    )
    count = 0
    for path in sorted(folder.glob("*.json")):
        db.execute(
            "INSERT OR REPLACE INTO score_configs VALUES(?,?)",
            (path.stem, path.read_text(encoding="utf-8")),
        )
        count += 1
    return count


def _verify(db, floor, staged, archive, simulator):
    pin = db.execute("SELECT floor FROM seed_pin").fetchone()
    if pin is None or pin[0] != floor.isoformat():
        raise IntegrityError("Native stage T0 differs from FENIX_LIVE_T0")
    for name, rows in staged["tables"].items():
        if name == "quality_scores":
            continue
        count = db.execute(f"SELECT COUNT(*) FROM {_quoted(name)} WHERE dead IS NULL").fetchone()[0]
        if count != rows:
            raise IntegrityError(f"Native {name} row count does not equal source")
    hot = db.execute("SELECT COUNT(*) FROM quality_scores WHERE dead IS NULL").fetchone()[0]
    if hot < staged["tables"].get("quality_scores", 0):
        raise IntegrityError("Native quality_scores lost rows from the Delta source")
    if archive["revisions"]:
        stored = db.execute("SELECT COUNT(*) FROM archived_hours").fetchone()[0]
        official = db.execute("SELECT COUNT(*) FROM archived_hours WHERE official=1").fetchone()[0]
        if stored != archive["revisions"] or official != archive["official"]:
            raise IntegrityError("Archived revisions were not all stored")
    if simulator["results"]:
        copied = db.execute("SELECT COUNT(*) FROM results").fetchone()[0]
        if copied < simulator["results"]:
            raise IntegrityError("Simulator bases were not all stored")


def _live_ids(root: Path) -> set[str]:
    path = root / DATABASE
    if not path.is_file():
        return set()
    with closing(_open_database(path)) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='quality_scores'").fetchone() is None:
            return set()
        return {
            row[0]
            for row in db.execute("SELECT id_resultado FROM quality_scores WHERE dead IS NULL")
        }


def _payloads(root: Path, official=None):
    path = root / DATABASE
    if not path.is_file():
        return None
    import json
    import zlib

    with closing(_open_database(path)) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='archived_hours'").fetchone() is None:
            return None
        query = "SELECT payload FROM archived_hours"
        if official is True:
            query += " WHERE official=1"
        rows = db.execute(query).fetchall()
    return [json.loads(zlib.decompress(row[0])) for row in rows]


def _bytes(root: Path) -> int:
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def _residue(root: Path) -> bool:
    return any(
        not (path.is_file() and path.parent == root and path.name in KEEP)
        for path in root.rglob("*")
    )


def _delete_residue(root: Path) -> int:
    removed = 0
    files = [path for path in root.rglob("*") if path.is_file() or path.is_symlink()]
    for path in files:
        if path.parent == root and path.name in KEEP:
            continue
        if path.is_file() and not path.is_symlink():
            removed += path.stat().st_size
        path.unlink()
    directories = [path for path in root.rglob("*") if path.is_dir()]
    for path in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        with suppress(OSError):
            path.rmdir()
    return removed


def _checkpoint(root: Path) -> None:
    import sqlite3

    with closing(sqlite3.connect(root / DATABASE)) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
