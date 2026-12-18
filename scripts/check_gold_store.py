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


def frontier():
    """Find a common readable pin. Never construct a substitute log or pointer."""
    from functools import lru_cache
    from types import SimpleNamespace
    from urllib.parse import unquote, urlparse

    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    from app.gold.common import within
    from app.gold.evidence import Evidence
    from app.gold.industrial import INDUSTRIAL
    from app.gold.publications import Snapshot, envelope
    from deltalake import DeltaTable

    from ingesta_delta_lake.pipeline_publications import SilverSnapshot

    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    storage = SimpleNamespace(exchange=Path("/exchange"), silver=Path("/silver"))
    pointer, head = envelope(published)
    emit(
        "target",
        generation=pointer["generation"],
        publication=head["publication_id"],
        input=head["input_publication_id"],
        created=head["created_at"],
    )
    if {r["name"] for r in head["tables"]} != set(INDUSTRIAL):
        raise ValueError("unexpected contracts")

    @lru_cache(maxsize=24000)
    def decode(path):
        size = path.stat().st_size
        with pq.ParquetFile(path, page_checksum_verification=True) as file:
            rows = 0
            bounds = {}
            for batch in file.iter_batches(batch_size=1024, use_threads=False):
                batch.validate(full=True)
                rows += len(batch)
                for col in batch.schema:
                    if pa.types.is_timestamp(col.type) and col.name.lower() in (
                        "corte",
                        "fecha",
                        "fecha_on",
                        "fecha_off",
                        "fecha_hora",
                        "timestamp",
                    ):
                        low, high = pc.min_max(batch.column(col.name)).as_py().values()
                        if low is not None:
                            a, b = bounds.get(col.name, (low, high))
                            bounds[col.name] = (min(a, low), max(b, high))
            if rows != file.metadata.num_rows:
                raise ValueError("bad row count")
            return rows, size, bounds

    def files(paths, store):
        counts = Counter()
        dates = {}
        for uri in paths:
            try:
                path = Path(unquote(urlparse(str(uri)).path)).resolve()
                if not path.is_relative_to(store) or not path.is_file():
                    raise FileNotFoundError
                rows, size, bounds = decode(path)
                counts.update(files=1, rows=rows, bytes=size)
                for key, (low, high) in bounds.items():
                    a, b = dates.get(key, (low, high))
                    dates[key] = (min(a, low), max(b, high))
            except Exception as exc:
                counts["bad"] += 1
                counts[type(exc).__name__] += 1
        return dict(counts, dates=dates)

    def silver(pin=None):
        snap = SilverSnapshot.open(storage, publication_id=pin)
        identity = snap.manifest["publication_id"]
        emit("silver_pin", id=identity, current=pin is None)
        if identity in inspected:
            return
        inspected.add(identity)
        failed = []
        for family in sorted(set(snap.manifest["tables"]) | set(snap.manifest.get("controls", {}))):
            report = {}
            if family in snap.manifest.get("controls", {}):
                try:
                    snap.control(family)
                    report["control"] = "confirmed"
                except Exception as exc:
                    report["control"] = type(exc).__name__
                    failed.append(family)
            if family in snap.manifest["tables"]:
                try:
                    table = snap.table(family)
                    report.update(
                        version=table.version(), **files(table.file_uris(), storage.silver)
                    )
                    if report.get("bad"):
                        failed.append(family)
                except Exception as exc:
                    report["failure"] = type(exc).__name__
                    failed.append(family)
            emit("silver_family", family=family, **report)
        emit("silver_failed", families=sorted(set(failed)))

    inspected = set()
    try:
        silver()
    except Exception as exc:
        emit("silver_error", error=type(exc).__name__)
    pins = set()
    for store in (root / "inputs", published / "evidence"):
        for identity in (head["input_publication_id"], None):
            if identity is None and (
                store != root / "inputs" or not (store / "current.json").is_file()
            ):
                continue
            try:
                evidence = Evidence.open(store, identity)
                pins.update(evidence.document.get("sources", []))
                vector = evidence.document.get("source_vector") or []
                if vector:
                    pins.add(vector[0])
                failures = Counter()
                seen = set()
                for ref in evidence.document["tables"]:
                    try:
                        for part in evidence.parts(ref):
                            path = within(store, part["uri"])
                            if (path, part["hash"]) in seen:
                                continue
                            seen.add((path, part["hash"]))
                            if not path.is_file() or sha(path) != part["hash"]:
                                failures[ref["name"]] += 1
                    except Exception as exc:
                        failures[ref["name"] + "_" + type(exc).__name__] += 1
                emit(
                    "input_graph",
                    store=store.name,
                    id=evidence.publication_id,
                    checked=len(seen),
                    failures=failures,
                )
            except Exception as exc:
                emit("input_error", store=store.name, id=identity, error=type(exc).__name__)
    for pin in pins:
        if isinstance(pin, str) and hex_id.fullmatch(pin):
            try:
                silver(pin)
            except Exception as exc:
                emit("silver_error", id=pin, error=type(exc).__name__)

    for folder, identity in (
        ("operations", head["publication_id"]),
        ("publications", head["publication_id"]),
    ):
        try:
            path = within(published, f"{folder}/{identity}.json")
            validate(path)
            emit(
                "head_record",
                folder=folder,
                state=json.loads(path.read_bytes()).get("state", "verified"),
            )
        except Exception as exc:
            emit("head_record", folder=folder, error=type(exc).__name__)
    invalid = {}
    checkpoints = {}
    alternates = [p for p in root.rglob("_delta_log") if p.is_dir()]
    for ref in head["tables"]:
        name = ref["name"]
        location = within(published, ref["uri"])
        log = location / "_delta_log"
        corrupt = []
        cps = []
        broken = []
        for file in log.glob("*.json"):
            if file.stem.isdigit():
                try:
                    validate(file)
                except Exception:
                    corrupt.append(int(file.stem))
        for file in sorted(log.glob("*.checkpoint*.parquet")):
            try:
                decode(file)
                if file.name.count(".") == 2:
                    cps.append(int(file.name.split(".")[0]))
            except Exception:
                broken.append(file.name)
        try:
            last = json.loads((log / "_last_checkpoint").read_bytes())["version"]
        except Exception as exc:
            last = type(exc).__name__
        emit(
            "delta",
            table=name,
            pin=ref["delta_version"],
            bad=sorted(corrupt),
            checkpoints=cps[-8:],
            last=last,
            broken=broken,
            receipt=(published / ref["receipt_reference"]).is_file(),
        )
        invalid[ref["uri"]] = corrupt
        checkpoints[ref["uri"]] = cps
        for cp in reversed(cps):
            if cp > ref["delta_version"]:
                continue
            try:
                trial = DeltaTable(str(location), version=cp)
                if trial.metadata().id != ref["table_id"] or trial.version() != cp:
                    raise ValueError
                report = files(trial.file_uris(), location)
                if cp == cps[-1] or not report.get("bad"):
                    emit("checkpoint_state", table=name, version=cp, **report)
                if not report.get("bad"):
                    break
            except Exception as exc:
                if cp == cps[-1]:
                    emit("checkpoint_error", table=name, version=cp, error=type(exc).__name__)
        for backup in sorted(root.glob("*backup*")):
            for alternative in (backup, backup / "quarantine", backup / "published"):
                other = alternative / ref["uri"]
                if not other.is_dir() or not other.resolve().is_relative_to(root):
                    continue
                try:
                    copy = DeltaTable(str(other))
                    emit(
                        "backup_table",
                        table=name,
                        kind=alternative.name,
                        same_id=copy.metadata().id == ref["table_id"],
                        version=copy.version(),
                        **files(copy.file_uris(), other),
                    )
                except Exception as exc:
                    emit(
                        "backup_unreadable",
                        table=name,
                        kind=alternative.name,
                        error=type(exc).__name__,
                    )
        for version in sorted(corrupt):
            for folder in alternates:
                other = folder / f"{version:020d}.json"
                if folder.parent.name != location.name or not other.is_file():
                    continue
                if not other.resolve().is_relative_to(root) or other.samefile(log / other.name):
                    continue
                try:
                    validate(other)
                    emit("candidate_only", table=name, version=version, hash=sha(other))
                except Exception:
                    pass

    tested = {}
    reasons = Counter()
    best = {}

    def check(snap, ref):
        key = digest(ref)
        if key in tested:
            return tested[key]
        name = ref["name"]
        try:
            table = snap.table(name)
            uris = table.file_uris()
            snap._verify_files(name, uris)
            result = files(uris, within(published, ref["uri"]))
            if result.get("bad"):
                raise ValueError("unreadable parquet")
            if name not in best:
                best[name] = ref["delta_version"]
                emit(
                    "latest_table",
                    table=name,
                    pin=best[name],
                    publication=snap.publication_id,
                    created=snap.manifest["created_at"],
                    **result,
                )
            tested[key] = result
        except Exception as exc:
            tested[key] = None
            reasons[name + "_" + type(exc).__name__] += 1
        return tested[key]

    def blocked(ref):
        version = ref["delta_version"]
        uri = ref["uri"]
        floor = max((c for c in checkpoints.get(uri, []) if c <= version), default=-1)
        return any(floor < v <= version or v == version for v in invalid.get(uri, []))

    current = head["publication_id"]
    manifest_ids = []
    index = {}
    for file in (published / "publications").glob("*.json"):
        if not hex_id.fullmatch(file.stem):
            continue
        try:
            doc = json.loads(file.read_bytes())
            if {r["name"] for r in doc["tables"]} != set(INDUSTRIAL):
                continue
            if doc["publication_id"] != file.stem or doc.pop("manifest_hash") != digest(doc):
                raise ValueError
            index[file.stem] = doc["previous_publication_id"]
            if doc["created_at"] <= head["created_at"]:
                manifest_ids.append((doc["created_at"], file.stem))
        except Exception as exc:
            reasons["manifest_" + type(exc).__name__] += 1
    lineage = set()
    while current in index and current not in lineage:
        lineage.add(current)
        current = index[current]
    emit("manifest_set", industrial=len(manifest_ids), chain=len(lineage), boundary=current)
    found = False
    detached = False
    for created, identity in sorted(manifest_ids, reverse=True):
        if identity not in lineage and detached:
            continue
        try:
            snap = Snapshot.open(
                published,
                publication_id=identity,
                require_gold_contract=True,
                scoped=True,
                table_cache_size=0,
            )
            refs = snap.manifest["tables"]
            blocked_names = [r["name"] for r in refs if blocked(r)]
            if identity == head["publication_id"]:
                emit("head_blockers", names=blocked_names)
            reports = {}
            for ref in refs:
                name = ref["name"]
                if (
                    identity != head["publication_id"]
                    and blocked_names
                    and (name in best or name in blocked_names)
                ):
                    continue
                reports[name] = check(snap, ref)
            if set(reports) == set(INDUSTRIAL) and all(reports.values()):
                emit(
                    "common_readable",
                    id=identity,
                    created=created,
                    ancestor=identity in lineage,
                    versions={r["name"]: r["delta_version"] for r in refs},
                    size=sum(r.get("bytes", 0) for r in reports.values()),
                    scores=reports["quality_scores"],
                )
                if identity in lineage:
                    found = True
                    break
                detached = True
            if blocked_names:
                reasons["blocked_chain"] += 1
        except Exception as exc:
            reasons["snapshot_" + type(exc).__name__] += 1
    emit("frontier", found=found, detached=detached, latest_individual=best, reasons=reasons)
    for ref in head["tables"]:
        location = within(published, ref["uri"])
        candidates = (p for p in location.rglob("*.parquet") if "_delta_log" not in p.parts)
        emit("unfiltered_physical_only", table=ref["name"], **files(candidates, location))
    emit("diagnostic_only", startup_authorized=False)


if sys.argv[1:] == ["frontier"]:
    frontier()
    sys.exit(0)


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
