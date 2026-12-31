"""Bounded maintenance of Exchange metadata, preserving the original wire format."""

import gzip
import hashlib
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path

from .common import IntegrityError, digest

BRONZE_BLOCK = 64


def bronze_block(root, sequence):
    start = sequence - (sequence - 1) % BRONZE_BLOCK
    return root / "packs" / f"{start}.json.gz", start


def compacted_path(path):
    return path.with_suffix(path.suffix + ".gz")


def open_document(path):
    try:
        return path.open(encoding="utf-8")
    except FileNotFoundError:
        return gzip.open(compacted_path(path), "rt", encoding="utf-8")


def write_bronze_pack(root, start, records):
    """Replace one sequence block, including a partial block that is still open."""
    target, block = bronze_block(root, start)
    if block != start:
        raise IntegrityError("Bronze segment does not start on its block")
    if any(path.is_symlink() for path in (root, target.parent, target)):
        raise IntegrityError("Unsafe Bronze Exchange path")
    target.parent.mkdir(exist_ok=True)
    temporary = target.with_suffix(".tmp")
    payload = json.dumps(records, ensure_ascii=False).encode("utf-8")
    with temporary.open("wb") as stream:
        with gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0) as compressed:
            compressed.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)
    _sync_directory(target.parent)
    return target


def load_bronze_pack(root, sequence):
    path, start = bronze_block(root, sequence)
    if not path.is_file():
        raise FileNotFoundError(path)
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        records = json.load(stream)
    return start, records


def bronze_block_records(root, start, updates):
    """Build a dense block so a sequence stays addressable after a partial publish."""
    by_sequence = {}
    try:
        _, existing = load_bronze_pack(root, start)
    except FileNotFoundError:
        existing = []
    for item in existing:
        by_sequence[item["sequence"]] = item
    for document in updates:
        previous = by_sequence.get(document["sequence"])
        if previous is not None and previous != document:
            raise IntegrityError("Bronze segment differs from its publication")
        by_sequence[document["sequence"]] = document
    if not by_sequence:
        raise IntegrityError("Bronze segment is empty")
    records = []
    for sequence in range(start, max(by_sequence) + 1):
        if sequence in by_sequence:
            records.append(by_sequence[sequence])
            continue
        entry = root / "entries" / f"{sequence}.json"
        if entry.is_file():
            records.append(json.loads(entry.read_text(encoding="utf-8")))
            continue
        raise IntegrityError("Bronze segment is missing a published capture")
    return records


def publish_bronze_segments(root, identity, lane, rows):
    """Publish a confirmed batch as indexed segments and move the pointer once."""
    if not rows:
        return None
    from .runtime import atomic_json

    intent = root / "publish-intent.json"
    atomic_json(
        intent,
        {
            "from": rows[0]["rowid"],
            "through": rows[-1]["rowid"],
            "identity": identity,
            "lane": lane,
        },
    )
    grouped = {}
    last = None
    for row in rows:
        document = bronze_document(identity, lane, row)
        _, start = bronze_block(root, document["sequence"])
        grouped.setdefault(start, []).append(document)
        last = document
    for start, documents in grouped.items():
        write_bronze_pack(root, start, bronze_block_records(root, start, documents))
    atomic_json(
        root / "current.json",
        {key: last[key] for key in ("schema_id", "identity", "lane", "sequence", "capture_id")},
    )
    return last


def recover_bronze_publication(root, intake):
    """Resume or close a Bronze publication interrupted after its intent was recorded."""
    intent_path = root / "publish-intent.json"
    if not intent_path.is_file():
        return 0
    intent = json.loads(intent_path.read_text(encoding="utf-8"))
    identity = json.loads(intake.setting("identity"))["identity"]
    if intent.get("identity") != identity or intent.get("lane") != intake.lane:
        raise IntegrityError("Bronze publication intent belongs to another producer")
    through = intent.get("through")
    if type(through) is not int or through < 1:
        raise IntegrityError("Bronze publication intent is invalid")
    cursor = int(intake.setting("published_capture_sequence") or 0)
    pointer = root / "current.json"
    published = (
        json.loads(pointer.read_text(encoding="utf-8"))["sequence"] if pointer.is_file() else 0
    )
    if cursor >= through and published >= through:
        intent_path.unlink(missing_ok=True)
        return 0
    rows = intake.db.execute(
        "SELECT rowid,* FROM inputs WHERE rowid>? AND rowid<=? ORDER BY rowid",
        (cursor, through),
    ).fetchall()
    if rows:
        publish_bronze_segments(root, identity, intake.lane, rows)
        intake.set("published_capture_sequence", str(rows[-1]["rowid"]))
    published = (
        json.loads(pointer.read_text(encoding="utf-8"))["sequence"] if pointer.is_file() else 0
    )
    cursor = int(intake.setting("published_capture_sequence") or 0)
    if cursor >= through and published >= through:
        intent_path.unlink(missing_ok=True)
        return len(rows)
    raise IntegrityError("Bronze publication intent could not be recovered")


def bronze_document(identity, lane, row):
    payload = {
        "schema_id": "fenix-bronze-capture-v1",
        "identity": identity,
        "lane": lane,
        "sequence": row["rowid"],
        "input_id": row["input_id"],
        "family": row["family"],
        "snapshot": json.loads(row["descriptor"]),
    }
    return {**payload, "capture_id": digest(payload)}


def _span(stat):
    if stat.st_nlink != 1:
        return 0
    return stat.st_blocks * 512 if hasattr(stat, "st_blocks") else stat.st_size


def _content_hash(stream):
    return hashlib.file_digest(stream, "sha256").digest()


def _sync_directory(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _compact(path):
    info = path.lstat()
    if path.is_symlink() or info.st_nlink != 1:
        return 0
    target = compacted_path(path)
    if target.is_symlink():
        raise IntegrityError("Silver archive metadata escapes its store")
    extra = 0
    if not target.is_file():
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
            temporary = Path(pending.name)
            try:
                with (
                    path.open("rb") as source,
                    gzip.GzipFile(
                        filename="", fileobj=pending, mode="wb", compresslevel=3, mtime=0
                    ) as compressed,
                ):
                    shutil.copyfileobj(source, compressed, length=64 * 1024)
                pending.flush()
                os.fsync(pending.fileno())
                extra = _span(os.fstat(pending.fileno()))
            except BaseException:
                pending.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            if extra >= _span(info):
                return 0
            os.replace(temporary, target)
            _sync_directory(target.parent)
        finally:
            temporary.unlink(missing_ok=True)
    with path.open("rb") as source, gzip.open(target, "rb") as archived:
        if _content_hash(source) != _content_hash(archived):
            raise IntegrityError("Compressed Silver metadata differs from the original")
    path.unlink()
    return _span(info) - extra


def compact_silver(root, plan, *, before, limit, check, visit=None, report=None):
    """Keep immutable Silver pins readable, replacing only byte-identical copies."""
    directories = (root / "publications", root / "controls")
    if any(path.is_symlink() for path in (root, *directories)):
        raise IntegrityError("Unsafe Silver Exchange path")
    from .technical_files import FileQueue

    released = 0
    count = 0
    while count < limit and check():
        folder = plan.setdefault("silver_folder", 0)
        if "silver_paths" not in plan:
            plan["silver_paths"] = FileQueue(directories[folder])
        queue = plan["silver_paths"]
        if report is not None:
            report(queue)
        if not queue.prepare(check):
            break
        path = queue.take()
        if path is None:
            plan.pop("silver_paths")
            if folder + 1 == len(directories):
                plan.pop("silver_folder")
                break
            plan["silver_folder"] += 1
            continue
        count += 1
        if len(path.stem) != 64 or any(c not in "0123456789abcdef" for c in path.stem):
            continue
        info = path.lstat()
        if info.st_mtime >= before or info.st_size <= 4096 or info.st_nlink != 1:
            continue
        if stat.S_ISREG(info.st_mode):
            if visit is None:
                reclaimed = _compact(path)
                released += reclaimed
                if reclaimed:
                    queue.deleted += 1
            else:
                visit(path)
    return released


def compact_bronze(root, intake, *, before, through):
    """Replace a consumed block of Exchange descriptors, retaining the raw Bronze."""
    setting = "exchange_bronze_compacted_through"
    first = int(intake.setting(setting) or 0) + 1
    last = first + BRONZE_BLOCK - 1
    if last > through:
        return 0
    target, _ = bronze_block(root, first)
    paths = [root / "entries" / f"{sequence}.json" for sequence in range(first, last + 1)]
    if any(path.is_symlink() for path in (root, root / "entries", target.parent, target, *paths)):
        raise IntegrityError("Unsafe Bronze Exchange path")
    if any(path.is_file() and path.stat().st_mtime >= before for path in paths):
        return 0
    published = json.loads((root / "current.json").read_text(encoding="utf-8"))
    owner = json.loads(intake.setting("identity"))
    if owner.get("identity") != published["identity"] or owner.get("lane") != published["lane"]:
        raise IntegrityError("Bronze maintenance belongs to another Exchange")
    if published["sequence"] <= last:
        return 0
    extra = 0
    if not target.is_file():
        rows = intake.db.execute(
            "SELECT rowid, input_id, family, descriptor FROM inputs WHERE rowid BETWEEN ? AND ? "
            "ORDER BY rowid",
            (first, last),
        )
        records = [bronze_document(published["identity"], published["lane"], row) for row in rows]
        _verify_bronze_block(records, first, published)
        _same_bronze_entries(paths, records)
        before_span = _span(target.stat()) if target.is_file() else 0
        write_bronze_pack(root, first, records)
        extra = max(0, _span(target.stat()) - before_span)
    with gzip.open(target, "rt", encoding="utf-8") as stream:
        records = json.load(stream)
    _verify_bronze_block(records, first, published)
    _same_bronze_entries(paths, records)
    released = 0
    for path in paths:
        if path.is_file():
            released += _span(path.stat())
            path.unlink()
    if (root / "entries").is_dir():
        _sync_directory(root / "entries")
    intake.set(setting, str(last))
    return max(0, released - extra)


def _same_bronze_entries(paths, records):
    for path, record in zip(paths, records, strict=True):
        if path.is_file() and json.loads(path.read_text(encoding="utf-8")) != record:
            raise IntegrityError("Compacted Bronze Exchange descriptor differs")


def _verify_bronze_block(records, first, pointer):
    if len(records) != BRONZE_BLOCK:
        raise IntegrityError("Compacted Bronze Exchange block is incomplete")
    for sequence, value in enumerate(records, first):
        payload = {key: item for key, item in value.items() if key != "capture_id"}
        if (
            value["sequence"] != sequence
            or value["identity"] != pointer["identity"]
            or value["lane"] != pointer["lane"]
            or digest(payload) != value["capture_id"]
        ):
            raise IntegrityError("Compacted Bronze Exchange capture is not accredited")
