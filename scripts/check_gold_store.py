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


def emit(event, /, **values):
    print(event, json.dumps(values, sort_keys=True, default=str), flush=True)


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


def find_copies(roots, damaged, decode):
    """Match by name only for discovery. A different inode and valid decoding
    still require independent evidence before using a candidate.
    """
    by_name = {}
    for path in damaged:
        by_name.setdefault(path.name, []).append(path)
    if not by_name:
        return
    seen = set()
    for base in roots:
        for directory, _, names in os.walk(base, onerror=errors.append):
            for name in by_name.keys() & set(names):
                candidate = Path(directory) / name
                for path in by_name[name]:
                    if candidate == path:
                        continue
                    try:
                        if candidate.is_symlink() or not candidate.is_file():
                            continue
                        info = candidate.stat()
                        if path.exists() and path.samefile(candidate):
                            emit("same_inode", original=path, alias=candidate)
                            continue
                        key = (path, info.st_dev, info.st_ino)
                        if key in seen:
                            continue
                        seen.add(key)
                        rows, size, _ = decode(candidate)
                        checksum = sha(candidate)
                        expected = damaged[path]
                        emit(
                            "parquet_candidate",
                            original=path,
                            candidate=candidate,
                            rows=rows,
                            size=size,
                            sha256=checksum,
                            matches_evidence=bool(expected and expected == checksum),
                            usable_without_pin=False,
                        )
                    except Exception as exc:
                        emit("copy_rejected", candidate=candidate, error=type(exc).__name__)


def inspect_delta(location, ref, name, roots, decode, files):
    from deltalake import DeltaTable

    pin = ref.get("delta_version", ref.get("version"))
    log = location / "_delta_log"
    corrupt = []
    cps = []
    broken = []
    versions = set()
    for file in log.glob("*.json"):
        if file.stem.isdigit():
            version = int(file.stem)
            versions.add(version)
            try:
                validate(file)
            except Exception:
                corrupt.append(version)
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
    floor = max((c for c in cps if c <= pin), default=-1)
    if pin - floor > 1_000_000:
        raise ValueError("unbounded version range")
    gaps = [v for v in range(floor + 1, pin + 1) if v not in versions]
    emit(
        "delta",
        table=name,
        pin=pin,
        bad=sorted(corrupt),
        missing_since_checkpoint=gaps,
        checkpoints=cps,
        last=last,
        broken=broken,
        receipt_present=(published / ref["receipt_reference"]).is_file()
        if "receipt_reference" in ref
        else None,
    )
    for cp in reversed(cps):
        if cp > pin:
            continue
        try:
            trial = DeltaTable(str(location), version=cp)
            if trial.metadata().id != ref["table_id"] or trial.version() != cp:
                raise ValueError
            report = files(trial.file_uris(), location, version=cp)
            if report.get("bad"):
                emit(
                    "checkpoint_has_unreadable_data", table=name, version=cp, affected=report["bad"]
                )
            emit("checkpoint_state", table=name, version=cp, **report)
            if not report.get("bad"):
                break
        except Exception as exc:
            emit("checkpoint_error", table=name, version=cp, error=type(exc).__name__)
    for other in roots:
        if other == location or other.name != location.name:
            continue
        try:
            copy = DeltaTable(str(other))
            same = copy.metadata().id == ref["table_id"]
            emit(
                "backup_table",
                table=name,
                kind=other.parent.name,
                location=other,
                same_id=same,
                version=copy.version(),
                **files(copy.file_uris(), other, version=copy.version()),
            )
            if same and copy.version() >= pin:
                exact = DeltaTable(str(other), version=pin)
                if exact.version() == pin and exact.metadata().id == ref["table_id"]:
                    emit(
                        "backup_at_pin",
                        table=name,
                        location=other,
                        version=pin,
                        **files(exact.file_uris(), other, version=pin),
                    )
        except Exception as exc:
            emit(
                "backup_unreadable",
                table=name,
                kind=other.parent.name,
                location=other,
                error=type(exc).__name__,
            )
        for v in sorted(set(corrupt + gaps)):
            candidate = other / "_delta_log" / f"{v:020d}.json"
            try:
                if not candidate.is_file() or candidate.is_symlink():
                    continue
                original = log / candidate.name
                if original.exists() and candidate.samefile(original):
                    continue
                validate(candidate)
                emit("candidate_only", table=name, version=v, path=candidate, hash=sha(candidate))
            except Exception as exc:
                emit("copy_rejected", candidate=candidate, error=type(exc).__name__)
    return corrupt + gaps, cps


def frontier(*, exchange=Path("/exchange"), silver_store=Path("/silver")):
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

    from ingesta_delta_lake.pipeline_publications import SilverSnapshot

    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    storage = SimpleNamespace(exchange=exchange, silver=silver_store)
    from app.gold.backup import verify

    for marker in root.rglob("backup.json"):
        try:
            if marker.is_symlink() or not marker.resolve().is_relative_to(root):
                raise ValueError
            result = verify(marker.parent)
            emit("verified_backup", path=marker.parent, **result)
        except Exception as exc:
            emit("unverified_backup", path=marker.parent, error=type(exc).__name__)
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

    damaged = {}
    alternates = [
        p.parent
        for base in (root, storage.silver, storage.exchange)
        for p in base.rglob("_delta_log")
        if p.is_dir() and not p.is_symlink() and p.resolve().is_relative_to(base)
    ]

    def files(paths, store, *, version=None):
        counts = Counter()
        dates = {}
        for uri in paths:
            path = None
            try:
                path = (
                    Path(uri) if Path(uri).is_absolute() else Path(unquote(urlparse(str(uri)).path))
                ).resolve()
                if not path.is_relative_to(store) or not path.is_file():
                    raise FileNotFoundError
                rows, size, bounds = decode(path)
                counts.update(files=1, rows=rows, bytes=size)
                for key, (low, high) in bounds.items():
                    a, b = dates.get(key, (low, high))
                    dates[key] = (min(a, low), max(b, high))
            except Exception as exc:
                if path is not None and path.is_relative_to(store) and path not in damaged:
                    damaged[path] = None
                    try:
                        checksum = sha(path) if path.is_file() else None
                    except OSError:
                        checksum = None
                    emit(
                        "damaged_parquet",
                        path=path,
                        version=version,
                        error=type(exc).__name__,
                        sha256=checksum,
                    )
                counts["bad"] += 1
                counts[type(exc).__name__] += 1
        return dict(counts, dates=dates)

    silver_checked = {}
    silver_damage = {}

    def silver_check(snap, family):
        ref = snap.manifest["tables"][family]
        version = ref["version"]
        location = within(storage.silver, ref["uri"])
        key = (location, ref["table_id"], version, ref["schema_id"])
        if key not in silver_checked:
            try:
                table = snap.table(family)
                if table.version() != version:
                    raise ValueError
                silver_checked[key] = files(table.file_uris(), location, version=version)
            except Exception as exc:
                silver_checked[key] = {"failure": type(exc).__name__}
        return silver_checked[key]

    def prior_silver(snap, failed):
        # Earlier readable snapshots are replay bases, never substitutes for the requested pin.
        requested = snap.manifest
        waiting = set(failed).intersection(requested["tables"])
        visited = set()
        parent = requested["parent"]
        while waiting and parent and parent not in visited:
            visited.add(parent)
            try:
                earlier = SilverSnapshot.open(storage, publication_id=parent)
                doc = earlier.manifest
                if any(doc[k] != requested[k] for k in ("lane", "identity")):
                    raise ValueError
            except Exception as exc:
                emit("silver_chain_break", id=parent, error=type(exc).__name__)
                break
            for family in sorted(waiting):
                ref = doc["tables"].get(family)
                target = requested["tables"][family]
                if (
                    not ref
                    or ref["table_id"] != target["table_id"]
                    or ref["version"] > target["version"]
                ):
                    continue
                broken, cps = silver_damage.get(ref["uri"], ([], []))
                floor = max((c for c in cps if c <= ref["version"]), default=-1)
                if any(floor < v <= ref["version"] for v in broken):
                    continue
                try:
                    earlier.control(family)
                    result = silver_check(earlier, family)
                    if result.get("failure") or result.get("bad"):
                        continue
                    emit(
                        "silver_replay_base",
                        family=family,
                        pin=parent,
                        version=ref["version"],
                        target=target["version"],
                        confirmed=ref.get("confirmed_at"),
                        **result,
                    )
                    waiting.remove(family)
                except Exception as exc:
                    emit("silver_prior_error", family=family, error=type(exc).__name__)
            parent = doc.get("parent")
        emit(
            "silver_search",
            id=requested["publication_id"],
            unresolved=sorted(waiting),
            inspected=len(visited),
        )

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
                    ref = snap.manifest["tables"][family]
                    report.update(version=ref["version"], **silver_check(snap, family))
                    if report.get("bad") or report.get("failure"):
                        failed.append(family)
                        location = within(storage.silver, ref["uri"])
                        silver_damage[ref["uri"]] = inspect_delta(
                            location, ref, "silver/" + family, alternates, decode, files
                        )
                        physical = (
                            p for p in location.rglob("*.parquet") if "_delta_log" not in p.parts
                        )
                        emit("silver_physical_only", family=family, **files(physical, location))
                except Exception as exc:
                    errors.append(type(exc).__name__)
                    report["inspection_error"] = type(exc).__name__
                    failed.append(family)
            emit("silver_family", family=family, **report)
        emit("silver_failed", families=sorted(set(failed)))
        if failed:
            prior_silver(snap, failed)

    inspected = set()
    try:
        silver()
    except Exception as exc:
        errors.append(type(exc).__name__)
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
                                damaged[path] = part["hash"]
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
                errors.append(type(exc).__name__)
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
    for ref in head["tables"]:
        try:
            location = within(published, ref["uri"])
            invalid[ref["uri"]], checkpoints[ref["uri"]] = inspect_delta(
                location, ref, ref["name"], alternates, decode, files
            )
        except Exception as exc:
            errors.append(type(exc).__name__)
            emit("table_scan_failed", table=ref["name"], error=type(exc).__name__)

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
            result = files(uris, within(published, ref["uri"]), version=ref["delta_version"])
            snap._verify_files(name, uris)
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
    # Follow the pointer chain in commit order, even after clock adjustments.
    chain = []
    cursor = head["publication_id"]
    while cursor in lineage and len(chain) < len(lineage):
        chain.append(cursor)
        cursor = index[cursor]
    candidates_by_time = [i for _, i in sorted(manifest_ids, reverse=True) if i not in lineage]
    for identity in [*chain, *candidates_by_time]:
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
            created = snap.manifest["created_at"]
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
    # Delta add actions can identify affected objects and their original sizes.
    # A size/row-count match alone is never a certificate of identity.
    if damaged:
        for location in alternates:
            targets = {
                p.relative_to(location).as_posix() for p in damaged if p.is_relative_to(location)
            }
            if not targets:
                continue
            for log in (location / "_delta_log").glob("*.json"):
                if not log.stem.isdigit():
                    continue
                try:
                    with log.open("rb") as stream:
                        for line in stream:
                            action = json.loads(line)
                            for key in ("add", "remove"):
                                record = action.get(key) or {}
                                rel = unquote(record.get("path", ""))
                                if rel in targets:
                                    emit(
                                        "delta_link",
                                        path=location / rel,
                                        version=int(log.stem),
                                        action=key,
                                        size=record.get("size"),
                                        rows=json.loads(record.get("stats") or "{}").get(
                                            "numRecords"
                                        ),
                                    )
                except (OSError, ValueError, TypeError, AttributeError) as exc:
                    emit(
                        "link_unavailable",
                        table=location.name,
                        version=int(log.stem),
                        error=type(exc).__name__,
                    )
    for ref in head["tables"]:
        try:
            location = within(published, ref["uri"])
            candidates = (p for p in location.rglob("*.parquet") if "_delta_log" not in p.parts)
            emit("unfiltered_physical_only", table=ref["name"], **files(candidates, location))
        except Exception as exc:
            errors.append(type(exc).__name__)
            emit("physical_error", table=ref["name"], error=type(exc).__name__)
    find_copies((root, storage.silver, storage.exchange), damaged, decode)
    emit(
        "diagnostic_only",
        startup_authorized=False,
        damaged_paths=len(damaged),
        scan_errors=len(errors),
        head_tables_readable=all(tested.get(digest(ref)) for ref in head["tables"]),
    )
    if errors:
        raise ValueError("Incomplete diagnostic; startup prohibited")


if __name__ == "__main__":
    from app.gold.common import digest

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
