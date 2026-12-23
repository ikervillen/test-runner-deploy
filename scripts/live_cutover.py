"""Offline admission for the pinned Gold engine. No independent deletion path."""

import hashlib
import json
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import portalocker
from app.gold import business_history as history
from app.gold import industrial as ind
from app.gold import maintenance as maint
from app.gold.calculation_storage import MIGRATION, acknowledge_upgrade, upgrade
from app.gold.common import atomic_json, canonical, digest, live_epoch, read_json
from app.gold.publications import Snapshot, envelope


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def progress(phase, **details):
    print(json.dumps({"phase": phase, **details}, default=str), flush=True)


def fingerprint(batches):
    count = total = squares = 0
    modulus = 2**521 - 1
    started = last = time.monotonic()
    for batch in batches:
        for row in batch.to_pylist():
            value = int.from_bytes(hashlib.sha256(canonical(row)).digest(), "big")
            count += 1
            total = (total + value) % modulus
            squares = (squares + value * value) % modulus
        now = time.monotonic()
        if now - last >= 15:
            progress("fingerprint", rows=count, seconds=round(now-started, 1))
            last = now
    return [count, digest([total, squares])]


def actual(snapshot, name):
    return fingerprint(
        snapshot.table(name)
        .to_pyarrow_dataset()
        .scanner(batch_size=1024, use_threads=False, batch_readahead=1, fragment_readahead=1)
        .to_batches()
    )


def snapshot(root, identity=None):
    return Snapshot.open(
        root, publication_id=identity, require_gold_contract=True, table_cache_size=0, scoped=True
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


def prove(root, journal):
    target = snapshot(root, journal["migrated_publication_id"])
    validate_target(target)
    source_id = journal["source_publication_id"]
    require(
        ind.is_industrial(target.manifest)
        and target.manifest["previous_publication_id"] == source_id
        and journal["completed_tables"] == {r["name"]: r for r in target.manifest["tables"]},
        "Migration journal differs from publication",
    )
    receipt = root / ("verified-cutover-" + target.publication_id + ".json")
    proof = {
        "source": source_id,
        "target": target.publication_id,
        "manifest": target.manifest["manifest_hash"],
        "tables": {},
    }
    if receipt.exists():
        prior = read_json(receipt)
        require(
            all(prior.get(k) == proof[k] for k in ("source", "target", "manifest"))
            and set(prior.get("tables", {})) == set(ind.INDUSTRIAL),
            "Migration proof identity changed",
        )
        # Delta versions are immutable. Reuse the completed proof for this exact
        # manifest, checking that its referenced files still exist.
        for name in ind.INDUSTRIAL:
            table = target.table(name)
            require(
                all(maint._local_file(uri).is_file() for uri in table.file_uris()),
                f"Previously verified files missing: {name}",
            )
            progress("proof_reused", table=name)
        return
    source = snapshot(root, source_id)
    require(ind.persisted_names(source.manifest) == set(ind.LEGACY_TABLES), "Unexpected source")
    for name in ind.INDUSTRIAL:
        progress("proof_start", table=name)
        batches = (
            ind._stream_quality_scores(source, 1024)
            if name == "quality_scores"
            else ind._stream_packed(source, name, 1024)
        )
        expected = fingerprint(batches)
        require(actual(target, name) == expected, f"Full row equivalence failed: {name}")
        proof["tables"][name] = expected
        print("verified", name, expected[0], flush=True)
    atomic_json(receipt, proof)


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
                ind.migrate(root, cleanup=False)
            else:
                upgrade(root, head)
            require(not maint._pending_operations(root), "Unfinished publication")
            reason = "unverified migration"
            journals = list((root / "operations").glob("migrate-*.json"))
            require(journals or not initial, "Legacy data without migration journal")
            for path in journals:
                state = read_json(path)
                require(
                    state.get("kind") == "industrial-migration"
                    and state["state"] == "ACKNOWLEDGED",
                    "Invalid migration journal",
                )
                progress("proof_begin", journal=path.name)
                prove(root, state)
            reason = "business_history incomplete"
            budget()
            progress("history_begin")
            result = history.advance(root, seconds=45)
            print(
                json.dumps(
                    {
                        "history": result.get("status"),
                        "verified": result.get("verified"),
                        "recovered": result.get("recovered"),
                    }
                ),
                flush=True,
            )
            reason = result["status"]
            require(reason == "INDEPENDENT", reason)
            head = snapshot(root)
            cert = head.manifest["business_history"]
            require(
                cert.get("schema_id") == history.SCHEMA
                and cert.get("floor") == live_epoch().isoformat()
                and isinstance(cert.get("verified"), int),
                "Invalid history certificate",
            )
            validate_target(head)
            # History may append revisions, but must never replace migrated files.
            for path in journals:
                target = snapshot(root, read_json(path)["migrated_publication_id"])
                for name in ind.INDUSTRIAL:
                    require(
                        set(target.table(name).file_uris()).issubset(head.table(name).file_uris()),
                        f"Lost migrated files: {name}",
                    )
            before = {name: actual(head, name) for name in ind.INDUSTRIAL}
            blockers = dependencies(root, head.manifest)
            require(not blockers, "Legacy dependencies still pinned")
            reason = "retirement incomplete"
            plan = {}
            while True:
                budget()
                check_readers()
                require(not maint._pending_operations(root), "Pending operation")
                require(envelope(root)[1]["publication_id"] == head.publication_id, "Head moved")
                result = maint.maintain_live(root, seconds=30, phase=0, offline=True, plan=plan)
                reason = result["status"]
                require(
                    reason in {"MAINTAINED", "PARTIAL"} and not result.get("isolated_dependencies"),
                    "Retention blocked: " + reason,
                )
                remaining = [n for n in ind.LEGACY_TABLES if (root / "tables" / n).exists()]
                if not remaining:
                    break
                require(
                    result["files"] or reason == "PARTIAL", "Protected or unretired legacy tables"
                )
            after = snapshot(root)
            require(
                after.publication_id == head.publication_id
                and all(actual(after, n) == before[n] for n in ind.INDUSTRIAL),
                "Industrial data changed during retirement",
            )
            require(
                maint._technical_floor(root) == head.publication_id, "Unconfirmed technical floor"
            )
    except Exception as exc:
        reason = f"{reason}: {exc}"
        raise
    finally:
        remaining = report(root, initial, blockers, reason)
    require(not remaining, "Remaining legacy directories")
    print("VERIFIED: 6 industrial tables, 0 pending legacy directories", flush=True)


def install_progress():
    # Instrument the pinned engine without changing its calculation logic.
    from app.gold import industrial_independence as independent

    def trace_rows(fn, phase):
        def traced(*args, **kwargs):
            name = next((arg for arg in reversed(args) if isinstance(arg, str)), "")
            started = last = time.monotonic()
            count = 0
            for row in fn(*args, **kwargs):
                count += 1
                now = time.monotonic()
                if now - last >= 15:
                    progress(phase, table=name, rows=count, seconds=round(now-started, 1))
                    last = now
                yield row
            if time.monotonic() - started >= 15:
                progress(phase + "_end", table=name, rows=count,
                         seconds=round(time.monotonic()-started, 1))
        return traced

    independent._legacy_rows = trace_rows(independent._legacy_rows, "legacy_scan")
    independent._unfolded_rows = trace_rows(independent._unfolded_rows, "publication_scan")
    original_verify = independent._verify_batch
    def verify_batch(root, head, scores, configs):
        progress("verify_batch_start", scores=len(scores))
        result = original_verify(root, head, scores, configs)
        progress("verify_batch_done", verified=result)
        return result
    independent._verify_batch = verify_batch


if __name__ == "__main__":
    install_progress()
    run(Path(sys.argv[1]) / "published", time.monotonic() + int(sys.argv[2]))
