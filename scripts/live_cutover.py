"""Offline admission for the pinned Gold engine. No independent deletion path."""

import hashlib
import json
import sys
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread

import portalocker
import pyarrow.dataset as ds
from app.gold import business_history as history
from app.gold import industrial as ind
from app.gold import industrial_independence as business
from app.gold import maintenance as maint
from app.gold.calculation_storage import MIGRATION, OLD_BASES_URIS, acknowledge_upgrade, upgrade
from app.gold.common import atomic_json, canonical, live_epoch, read_json
from app.gold.publications import Snapshot, envelope
from deltalake import DeltaTable

if __package__:
    from .cutover_equivalence import differences, verify_batch
else:
    from cutover_equivalence import differences, verify_batch


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


BATCH = 2048


_status = {}


def events(table, stage, records, released=0, **extra):
    global _status
    _status = dict(
        current_table=table,
        phase=stage,
        records=records,
        physical_bytes_released=released,
        files_removed=_status.get("files_removed", 0) + extra.pop("files", 0),
        discrepancies=extra.pop("discrepancies", 0),
        **extra,
    )
    print(json.dumps(_status), flush=True)


@contextmanager
def heartbeat():
    _status.clear()
    events("Gold", "open", 0)
    done = Event()

    def pulse():
        while not done.wait(5):
            print(json.dumps(_status), flush=True)

    reporter = Thread(target=pulse, daemon=True)
    reporter.start()
    try:
        yield
    finally:
        done.set()
        reporter.join()


def signature(row):
    # Per-key equality only. Never accumulate a table digest or persist hashes.
    return hashlib.sha256(canonical({k: v for k, v in row.items() if v is not None})).digest()


@contextmanager
def packed_writes():
    # The legacy productions view shares its name with the packed physical
    # table. Limit the writer schema override to this isolated offline process.
    original = history.SCHEMAS
    try:
        history.SCHEMAS = {**original, **ind.PACKED}
        yield
    finally:
        history.SCHEMAS = original


def new_rows(before, head, name):
    dataset = head.table(name).to_pyarrow_dataset()
    fragments = [f for f in dataset.get_fragments() if f.path not in before]
    require(before.issubset(dataset.files) and fragments, f"Unexpected Delta replacement: {name}")
    head._verify_files(name, [head.root / head.ref(name)["uri"] / f.path for f in fragments])
    return (
        ds.FileSystemDataset(fragments, dataset.schema, dataset.format, dataset.filesystem)
        .scanner(batch_size=BATCH, use_threads=False)
        .to_batches()
    )


def actual(head, name, batches=None, *, released=0):
    key = "id_resultado" if name == "quality_scores" else "base_id"
    index = {}
    last = time.monotonic()
    if batches is None:
        batches = head.batches(name, _physical=True, batch_size=BATCH, max_rows=2**31)
    for batch in batches:
        for row in batch.to_pylist():
            identity = row[key]
            require(
                identity and identity not in index, f"Duplicate or absent {name} key: {identity}"
            )
            index[identity] = signature(row)
        if time.monotonic() - last >= 5:
            events(name, "index", len(index), released)
            last = time.monotonic()
    return index


class RemainingSources:
    """Expose surviving legacy datasets and use industrial parent keys after retirement."""

    def __init__(self, source, head, existing):
        self.source, self.head, self.existing = source, head, existing
        self.manifest = {
            "tables": [
                r
                for r in source.manifest["tables"]
                if r["name"] in existing
                or r["name"]
                in {
                    "quality_scores",
                    "quality_score_components",
                    "productions",
                    "publication_scope_status",
                }
            ]
        }

    def table(self, name):
        require(name in self.existing, f"Missing legacy dataset {name}")
        return self.source.table(name)

    def batches(self, name, **kwargs):
        if name in self.existing:
            return self.source.batches(name, **kwargs)
        kwargs.pop("_physical", None)
        return self.head.batches(name, **kwargs)


def transfer(root, head, source, name, progress, released):
    progress(name, "index", 0, head)
    index = actual(head, name, released=released)
    key = "id_resultado" if name == "quality_scores" else "base_id"
    if name != "quality_scores":
        source.manifest["tables"] = [
            ref
            for ref in source.manifest["tables"]
            if ref["name"] in source.existing or ref["name"] not in ind.FOLDED[name]
        ]
    batches = (
        ind._stream_quality_scores(source, BATCH)
        if name == "quality_scores"
        else ind._stream_packed(source, name, BATCH)
    )
    added = count = 0
    pending = {}
    last = time.monotonic()

    def flush():
        nonlocal head, added
        if not pending:
            return
        before = set(head.table(name).to_pyarrow_dataset().files)
        with packed_writes():
            history._append(root, head, {name: pending})
        head = snapshot(root)
        recovered = actual(head, name, new_rows(before, head, name))
        require(
            recovered == {k: signature(v) for k, v in pending.items()}, f"Append differs: {name}"
        )
        added += len(pending)
        pending.clear()
        progress(name, "appended", count, head, added)

    for batch in batches:
        for row in batch.to_pylist():
            identity = row[key]
            if identity in index:
                if index[identity] != signature(row):
                    rows = head.rows(
                        name,
                        expression=ds.field(key).cast("string") == identity,
                        _physical=True,
                        max_rows=2,
                    )
                    diff = differences(row, rows[0]) if len(rows) == 1 else {"matches": len(rows)}
                    events(
                        name,
                        "mismatch",
                        count,
                        released,
                        discrepancies=1,
                        score_id=row.get("id_resultado"),
                        key=identity,
                        fields=json.loads(json.dumps(diff or {"duplicate": identity}, default=str)),
                    )
                    raise RuntimeError(f"Full row equivalence failed: {name} {identity}")
            else:
                pending[identity] = row
            index[identity] = None  # a second source row must fail, even if identical
            count += 1
        if len(pending) >= BATCH:
            flush()
        if time.monotonic() - last >= 5:
            progress(name, "compare", count, head, added)
            last = time.monotonic()
    flush()
    progress(name, "matched", count, head, added)
    return head, added


def snapshot(root, identity=None):
    return Snapshot.open(
        root, publication_id=identity, require_gold_contract=True, table_cache_size=6, scoped=True
    )


def validate_target(target):
    refs = target.manifest["tables"]
    require(
        ind.is_industrial(target.manifest)
        and len(refs) == 6
        and all(
            ref["uri"]
            == (ind.BASES_URI if ref["name"] == ind.BASES else f"tables/industrial/{ref['name']}")
            for ref in refs
        ),
        "Industrial contract or locations differ",
    )


def check_source(root, state, head):
    # Only the two endpoints of the transaction, never the publication chain.
    require(
        state.get("kind") == "industrial-migration" and state["state"] == "ACKNOWLEDGED",
        "Invalid migration journal",
    )
    migrated = envelope(root, state["migrated_publication_id"])[1]
    require(
        migrated["previous_publication_id"] == state["source_publication_id"]
        and state["completed_tables"] == {r["name"]: r for r in migrated["tables"]},
        "Unrelated migration journal",
    )
    for name in ind.INDUSTRIAL:
        old, current = state["completed_tables"][name], head.ref(name)
        require(
            old["table_id"] == current["table_id"]
            and old["delta_version"] <= current["delta_version"],
            f"Unrelated industrial table: {name}",
        )
    source = snapshot(root, state["source_publication_id"])
    require(ind.persisted_names(source.manifest) == set(ind.LEGACY_TABLES), "Unexpected source")
    for ref in source.manifest["tables"]:
        require(ref["uri"] == "tables/" + ref["name"], "Unexpected source path")
    return source


def report(root, initial, blockers, reason):
    pending = []
    for name in sorted(ind.LEGACY_TABLES):
        path = root / "tables" / name
        if path.exists() or path.is_symlink():
            pending.append(name)
            state = "PENDING"
        else:
            state = "REMOVED" if name in initial else "ALREADY_ABSENT"
        print(
            json.dumps(
                dict(
                    table=name,
                    state=state,
                    dependencies=sorted(blockers.get(name) or [reason])
                    if state == "PENDING"
                    else [],
                )
            ),
            flush=True,
        )
    return pending


def dependencies(root, head):
    protected = defaultdict(set)
    pins = maint._pinned_publications(root, head, previous=False, archive_chain=False)
    for pin in pins:
        for ref in envelope(root, pin)[1]["tables"]:
            for name in ind.LEGACY_TABLES:
                if ref["uri"].rstrip("/") == f"tables/{name}" or ref["uri"].startswith(
                    f"tables/{name}/"
                ):
                    protected[name].add("publication:" + pin)
    return protected


@heartbeat()
def run(root, deadline):
    worker = root.parent / "checkpoint"
    require(read_json(worker / "identity.json").get("lane") == "live", "Not Live")
    require(live_epoch() is not None, "Missing T0")
    require(len(ind.LEGACY_TABLES) == 36, "Unexpected legacy contract")
    initial = {n for n in ind.LEGACY_TABLES if (root / "tables" / n).exists()}
    blockers = {}
    reason = "verification incomplete"

    def budget():
        require(time.monotonic() < deadline, "Time budget exhausted; resume from journals")

    def check_readers():
        readers = list((root / "readers").glob("*.json")) + [
            p for p in (root / "leases").glob("*.json") if maint._live_lease(p, datetime.now(UTC))
        ]
        require(not readers, "Pinned reader: " + ",".join(p.name for p in readers))

    try:
        with portalocker.Lock(worker / "worker.lock", timeout=0):
            check_readers()
            pending = maint._pending_operations(root)
            require(len(pending) <= 1, "Conflicting pending operations")
            for path, state in pending:
                kind = state.get("kind")
                reason = "operation:" + path.name
                if kind == history.OPERATION:
                    with packed_writes():
                        history.resume(root, path, state)
                elif kind == MIGRATION:
                    acknowledge_upgrade(root, path, state)
                elif kind == "industrial-migration":
                    ind.acknowledge_promoted_migration(root, path, state)
                else:
                    raise RuntimeError("Original writer must resume " + path.name)
            budget()
            head = snapshot(root)
            if not ind.is_industrial(head.manifest):
                ind.migrate(
                    root, cleanup=False, failpoint=lambda stage: events(stage, "migrating", 0)
                )
            else:
                upgrade(root, head)
            require(not maint._pending_operations(root), "Unfinished publication")
            head = snapshot(root)
            validate_target(head)
            journals = list((root / "operations").glob("migrate-*.json"))
            require(len(journals) == 1 or not initial, "Missing or ambiguous source transaction")
            source = (
                check_source(root, read_json(journals[0]), head)
                if initial.difference(ind.OMITTED)
                else None
            )
            for name in ind.INDUSTRIAL:
                table = head.table(name)
                require(
                    table.version() == DeltaTable(str(root / head.ref(name)["uri"])).version(),
                    f"Unpublished industrial changes: {name}",
                )
            progress_path = root / "group-cutover.json"
            released = recovered = 0

            def progress(name, stage, count, current, added=0):
                budget()
                record = dict(
                    table=name,
                    phase=stage,
                    records=count,
                    publication=current.publication_id,
                    added=added,
                    physical_bytes_released=released,
                )
                atomic_json(progress_path, record)
                events(name, stage, count, released, added=added)

            def retire(names):
                nonlocal blockers, released
                if not names:
                    return
                with (
                    portalocker.Lock(root / "live.priority.lock", timeout=0),
                    portalocker.Lock(root / "pipeline.lock", timeout=0),
                    portalocker.Lock(root / "writer.lock", timeout=0),
                ):
                    check_readers()
                    require(not maint._pending_operations(root), "Pending operation")
                    require(
                        envelope(root)[1]["publication_id"] == head.publication_id, "Head moved"
                    )
                    blockers = dependencies(root, head.manifest)
                    for name in sorted(set(names) - blockers.keys()):
                        path = root / "tables" / name
                        if not path.exists():
                            continue
                        # All sources except this one stay pinned, including the old bases layout.
                        pins = {f"tables/{other}" for other in ind.LEGACY_TABLES if other != name}
                        pins.update(OLD_BASES_URIS)
                        progress(name, "retiring", 0, head)
                        while path.exists():
                            budget()
                            sweep = maint._LiveSweep(time.monotonic() + 30, time.time())
                            maint._retire_live_tables(root, pins, sweep)
                            released += sweep.physical
                            events(name, "retiring", 0, released, files=sweep.files)
                            require(
                                sweep.files or not path.exists(), "Protected or unretired: " + name
                            )
                        progress(name, "removed", 0, head)

            # This is a delete-in-progress marker, not a proof cache. It never
            # authorizes a different group or a different published generation.
            intent = root / "retiring-group.json"
            resuming = []

            def handoff(names):
                atomic_json(intent, dict(publication=head.publication_id, sources=sorted(names)))

            if initial and intent.is_file():
                saved = read_json(intent)
                if saved["sources"]:
                    require(
                        saved["publication"] == head.publication_id, "Interrupted removal differs"
                    )
                    resuming = saved["sources"]

            # All six groups feed the same score. No physical removal until
            # the last dependent result has passed the original calculation.
            groups = [
                ("quality_scores", "score_components", ind.BASES),
                ("mia_references",),
                ("productions",),
                ("processing_state",),
            ]
            for group in groups:
                names = {n for target in group for n in ind.FOLDED.get(target, (target,))}
                existing = names & initial
                if not existing or resuming == sorted(names):
                    for target in group:
                        progress(target, "industrial", 0, head)
                    continue
                require(source is not None, "Unidentified source")
                for name in sorted(existing):
                    ref = source.ref(name)
                    table = DeltaTable(str(root / ref["uri"]))
                    require(
                        table.metadata().id == ref["table_id"]
                        and table.version() == ref["delta_version"],
                        f"Unpublished legacy changes: {name}",
                    )
                for target in group:
                    available = set(ind.FOLDED.get(target, (target,))) & existing
                    if not available:
                        progress(target, "industrial", 0, head)
                        continue
                    reason = f"comparing {target}"
                    inputs = RemainingSources(source, head, initial)
                    head, added = transfer(root, head, inputs, target, progress, released)
                    recovered += added

            reason = "six-table replay"
            configs = {}
            batch = []
            verified = 0
            floor = live_epoch()
            progress("processing_state", "scope_index", 0, head)
            scopes = {}
            for block in head.batches("publication_scope_status", batch_size=BATCH, max_rows=2**31):
                for scope in block.to_pylist():
                    if scope["source"] != "quality_scores":
                        continue
                    identity = scope["scope_id"]
                    require(
                        identity not in scopes, f"Duplicate publication_scope_status: {identity}"
                    )
                    scopes[identity] = scope
            progress("quality_scores", "replay", 0, head)
            for block in head.batches(
                "quality_scores", batch_size=business.BATCH, max_rows=2**31, _physical=True
            ):
                for row in block.to_pylist():
                    if row.get("vigente") is False or row["corte"] <= floor:
                        scopes.pop(row["id_resultado"], None)
                        continue
                    batch.append(row)
                    if len(batch) == business.BATCH:
                        verified += verify_batch(root, head, batch, configs, scopes)
                        progress("quality_scores", "replay", verified, head)
                        batch.clear()
            if batch:
                verified += verify_batch(root, head, batch, configs, scopes)
                progress("quality_scores", "replay", verified, head)
            missing = [
                key
                for key, scope in scopes.items()
                if scope["estado"] == "READY"
                and scope["period_end"] is not None
                and scope["period_end"] > floor
            ]
            if missing:
                for key in missing:
                    events(
                        "quality_scores",
                        "missing",
                        verified,
                        released,
                        discrepancies=len(missing),
                        score_id=key,
                        fields=["quality_scores.id_resultado"],
                    )
                raise RuntimeError(f"Missing quality_scores for {len(missing)} READY scopes")
            cert = dict(
                schema_id=history.SCHEMA,
                floor=floor.isoformat(),
                verified=verified,
                recovered=recovered,
            )
            previous = head.manifest.get("business_history") or {}
            if any(previous.get(k) != cert[k] for k in ("schema_id", "floor", "verified")):
                history._append(root, head, {}, certificate=cert)
                head = snapshot(root)
                require(head.manifest.get("business_history") == cert, "Unconfirmed history")
            validate_target(head)
            reason = "retirement incomplete"
            for group in groups:
                names = {n for target in group for n in ind.FOLDED.get(target, (target,))}
                if initial.intersection(names):
                    require(
                        not names.intersection(dependencies(root, head.manifest)), "Protected group"
                    )
                    handoff(names)
                    retire(names)
                    handoff(set())
            retire(set(ind.OMITTED))
            require(
                not any((root / "tables" / n).exists() for n in ind.LEGACY_TABLES),
                "Protected legacy sources remain",
            )
            check_readers()
            require(not maint._pending_operations(root), "Pending operation")
            require(envelope(root)[1]["publication_id"] == head.publication_id, "Head moved")
            if maint._technical_floor(root) != head.publication_id:
                atomic_json(
                    root / "technical-retention.json",
                    {
                        "schema_id": "gold-offline-technical-floor-v1",
                        "publication_id": head.publication_id,
                    },
                )
            require(
                maint._technical_floor(root) == head.publication_id, "Unconfirmed technical floor"
            )
            progress("quality_scores", "complete", verified, head, recovered)
    except Exception as exc:
        events(
            _status["current_table"],
            "blocked",
            _status["records"],
            released=_status["physical_bytes_released"],
            discrepancies=_status.get("discrepancies") or 1,
            error=str(exc),
        )
        reason = f"{reason}: {exc}"
        raise
    finally:
        remaining = report(root, initial, blockers, reason)
    require(not remaining, "Remaining legacy directories")
    print("VERIFIED: 6 industrial tables, 0 pending legacy directories", flush=True)


if __name__ == "__main__":
    run(Path(sys.argv[1]) / "published", time.monotonic() + int(sys.argv[2]))
