"""Read-only admission check. Report identifiers, never production rows."""

import hashlib
import json
import os
import re
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

root = Path("/gold")
published = root / "published"
hex_id = re.compile("[0-9a-f]{64}")
bad = set()
pending = []
errors = []
backups = []
count = 0


def emit(kind, **values):
    print(kind, json.dumps(values, sort_keys=True, default=str), flush=True)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("not a regular file")
    if "_delta_log" in path.parts:
        with path.open("rb") as stream:
            actions = 0
            for line in stream:
                if not isinstance(json.loads(line), dict):
                    raise ValueError("invalid action")
                actions += 1
            if not actions:
                raise ValueError("empty transaction")
        return
    if path.stat().st_size > 64 * 1024**2:
        raise OverflowError("unverified large object")
    value = json.loads(path.read_bytes())
    if path.parent == published / "operations":
        if not isinstance(value, dict) or not hex_id.fullmatch(str(value.get("operation_id"))):
            raise ValueError("invalid journal")
        if value.get("state") != "ACKNOWLEDGED":
            pending.append(path.stem)
    if path.parent == published / "publications":
        stored = value.pop("manifest_hash", None)
        if value.get("publication_id") != path.stem or digest(value) != stored:
            raise ValueError("manifest hash")
    if path.name in ("backup.json", "backup-status.json", "READY.json"):
        backups.append(path)
    if (
        hex_id.fullmatch(path.stem)
        and (
            path.parent in (root / "inputs", published / "evidence")
            or path.parent.name == "tree"
            and path.parent.parent.name == "index"
        )
        and digest(value) != path.stem
    ):
        raise ValueError("immutable hash")


def dependencies(ids):
    for folder in ("publications", "operations", "runs", "receipts"):
        for path in (published / folder).glob("*.json"):
            if path in bad:
                continue
            try:
                row = json.loads(path.read_bytes())
                links = {k: v for k, v in row.items() if isinstance(v, str) and hex_id.fullmatch(v)}
                refs = row.get("tables", [])
                if not isinstance(refs, list):
                    refs = []
                hits = ids.intersection({path.stem, *links.values()})
                hits.update(ids.intersection(r.get("operation_id") for r in refs))
                if hits:
                    emit(
                        "dependency",
                        file=str(path.relative_to(root)),
                        hits=sorted(hits),
                        links=links,
                        state=row.get("state"),
                        generation=row.get("generation"),
                        tables={r["name"]: r["delta_version"] for r in refs},
                    )
            except Exception as exc:
                errors.append(type(exc).__name__)


def industrial():
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    from app.gold.industrial import INDUSTRIAL
    from app.gold.publications import Snapshot, envelope
    from deltalake import DeltaTable

    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    pointer, manifest = envelope(published)
    emit(
        "head",
        publication=pointer["publication_id"],
        generation=pointer["generation"],
        input=manifest["input_publication_id"],
        created=manifest["created_at"],
    )
    snap = Snapshot.open(published, require_gold_contract=True, scoped=True, table_cache_size=0)
    if set(INDUSTRIAL) != {r["name"] for r in manifest["tables"]}:
        raise ValueError("not six industrial tables")
    for name in INDUSTRIAL:
        try:
            ref = snap.ref(name)
            table = snap.table(name)
            paths = table.file_uris()
            snap._verify_files(name, paths)
            latest = DeltaTable(str(published / ref["uri"]), without_files=True).version()
            if latest != table.version():
                errors.append(name + " unconfirmed version")
            rows = 0
            first = last = None
            for uri in paths:
                with pq.ParquetFile(uri, page_checksum_verification=True) as parquet:
                    decoded = 0
                    for batch in parquet.iter_batches(batch_size=1024, use_threads=False):
                        batch.validate(full=True)
                        decoded += len(batch)
                        if name == "quality_scores":
                            bounds = pc.min_max(batch.column("corte")).as_py()
                            if bounds["min"] is not None:
                                first = min(first or bounds["min"], bounds["min"])
                                last = max(last or bounds["max"], bounds["max"])
                    if decoded != parquet.metadata.num_rows:
                        raise ValueError("physical count mismatch")
                    rows += decoded
            emit(
                "verified",
                table=name,
                version=table.version(),
                latest=latest,
                files=len(paths),
                rows=rows,
                first=first,
                last=last,
            )
        except Exception as exc:
            errors.append(name)
            emit(
                "failed",
                table=name,
                reason=type(exc).__name__,
                location=exc.__traceback__.tb_lineno,
            )


from app.gold.common import digest  # noqa: E402

for base, dirs, names in os.walk(root, onerror=errors.append):
    for directory in dirs:
        if (Path(base) / directory).is_symlink():
            errors.append("symlink")
    for name in names:
        if not name.lower().endswith(".json"):
            continue
        path = Path(base) / name
        count += 1
        try:
            validate(path)
        except Exception as exc:
            bad.add(path)
            info = path.lstat()
            emit(
                "invalid",
                file=str(path.relative_to(root)),
                size=info.st_size,
                mtime=datetime.fromtimestamp(info.st_mtime, UTC),
                reason=type(exc).__name__,
                offset=getattr(exc, "pos", None),
                sha256=sha(path) if not path.is_symlink() else None,
            )
        if count % 50000 == 0:
            emit("progress", scanned=count, invalid=len(bad))
emit(
    "inventory",
    scanned=count,
    corrupt=len(bad),
    pending=pending,
    backup_markers=len(backups),
    groups=Counter(p.parent.name for p in bad),
)
if bad:
    dependencies({p.stem for p in bad})
    names_needed = {p.name for p in bad}
    copies = Counter(n for _, _, files in os.walk(root) for n in files if n in names_needed)
    for path in bad:
        emit("candidates", file=str(path.relative_to(root)), copies=copies[path.name] - 1)
try:
    industrial()
except Exception as exc:
    errors.append(type(exc).__name__)
emit("summary", invalid=len(bad), errors=[str(e) for e in errors[:20]])
sys.exit(1 if bad or errors else 0)
