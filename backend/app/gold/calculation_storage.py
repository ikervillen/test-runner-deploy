"""Incremental writes and checked cutover of industrial calculation bases."""

import shutil
from collections import Counter

import portalocker
import pyarrow as pa
from deltalake import CommitProperties, DeltaTable, Transaction, WriterProperties, write_deltalake

from .common import IntegrityError, atomic_json, digest, read_json, within
from .industrial import (
    BASES,
    BASES_BLOCK,
    BASES_URI,
    FREE_BYTES,
    PACKED,
    TRANSIENT_BASES,
    _pack,
    _score_parts,
    _score_starts,
    _sync_live_receipt,
    base_block,
    keep_base,
)

MIGRATION = "industrial-base-blocks"
OLD_BASES_URIS = frozenset(("tables/calculation_bases", "tables/industrial/calculation_bases"))


def _batches(dataset):
    return dataset.scanner(batch_size=2048, use_threads=False).to_batches()


def _fingerprint(batches):
    counts = Counter()
    fingerprint = 0
    for batch in batches:
        for row in batch.to_pylist():
            counts[row["base_kind"]] += 1
            fingerprint = (fingerprint + int(digest(row), 16)) % (1 << 256)
    return {"fingerprint": f"{fingerprint:064x}", "rows": dict(counts)}


def _project(dataset, starts, parts):
    for batch in _batches(dataset):
        rows = []
        for row in batch.to_pylist():
            kind = row["base_kind"]
            if kind == TRANSIENT_BASES or not keep_base(kind, row):
                continue
            projected = _pack(BASES, kind, row, starts=starts, parts=parts)
            if projected["base_id"] != row["base_id"]:
                raise IntegrityError("Cannot reproduce a calculation base identity")
            rows.append(projected)
        if rows:
            yield pa.RecordBatch.from_pylist(rows, schema=PACKED[BASES])


def upgrade(root, current):
    """Keep the original publication readable until all retained payloads compare equal."""
    from .maintenance import _carried_dependencies, _local_file
    from .publications import RETENTION, envelope, promote, reference

    original = current.ref(BASES)
    if original["uri"] == BASES_URI:
        return False
    if original["uri"] not in OLD_BASES_URIS:
        raise IntegrityError("Unexpected calculation bases storage path")
    operation = digest([MIGRATION, current.publication_id])
    path = root / "operations" / f"bases-{operation}.json"
    for pending in path.parent.glob("*.json"):
        if pending != path and read_json(pending).get("state") != "ACKNOWLEDGED":
            raise IntegrityError("Recover the pending Gold publication before moving its bases")
    journal = {
        "kind": MIGRATION,
        "state": "PREPARED",
        "operation_id": operation,
        "base_publication_id": current.publication_id,
        "retired_refs": [{"name": BASES, "uri": original["uri"]}],
    }
    source = current.table(BASES)
    active_bytes = sum(_local_file(uri).stat().st_size for uri in source.file_uris())
    target = within(root, BASES_URI)
    copying = not (target / "_delta_log").is_dir()
    # A second full copy must leave the 5 GiB reserve. Defer it, without a new
    # PREPARED journal, so Live and deletion of already accredited tables continue.
    if copying and shutil.disk_usage(root).free < FREE_BYTES + max(64 * 1024**2, active_bytes):
        return False
    if not path.is_file():
        atomic_json(path, journal)
    dataset = source.to_pyarrow_dataset()
    starts = _score_starts(current, 2048)
    parts = _score_parts(current, 2048)
    if copying:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_deltalake(
            target,
            pa.RecordBatchReader.from_batches(PACKED[BASES], _project(dataset, starts, parts)),
            mode="error",
            partition_by=[BASES_BLOCK],
            configuration=RETENTION,
            target_file_size=2 * 1024 * 1024,
            writer_properties=WriterProperties(compression="ZSTD"),
            commit_properties=CommitProperties(
                custom_metadata={"gold_operation_id": operation},
                app_transactions=[Transaction(f"gold:{operation}:{BASES}", 1)],
            ),
        )
    table = DeltaTable(str(target))
    if table.history(1)[0].get("gold_operation_id") != operation:
        raise IntegrityError("Existing compact bases do not belong to this migration")
    expected = _fingerprint(_project(dataset, starts, parts))
    if _fingerprint(_batches(table.to_pyarrow_dataset())) != expected:
        raise IntegrityError("Compact storage changed accredited calculation bases")
    ref = reference(root, BASES, BASES_URI, table.version(), operation)
    after_bytes = sum(_local_file(uri).stat().st_size for uri in table.file_uris())
    journal.update(
        state="VERIFIED",
        receipt=ref,
        verified=expected,
        previous_active_bytes=active_bytes,
        compact_active_bytes=after_bytes,
    )
    atomic_json(path, journal)
    with portalocker.Lock(root / "writer.lock", timeout=60):
        pointer, manifest = envelope(root)
        if pointer["publication_id"] != current.publication_id:
            raise IntegrityError("Gold publication changed during the bases cutover")
        refs = {row["name"]: row for row in manifest["tables"]}
        refs[BASES] = ref
        promote(
            root,
            list(refs.values()),
            environment=manifest["environment"],
            plant=manifest["plant"],
            input_id=manifest["input_publication_id"],
            operation_id=operation,
            generation=pointer["generation"] + 1,
            previous=current.publication_id,
            coverage=manifest["coverage"],
            dependencies=_carried_dependencies(manifest, refs),
            contract=manifest["contract"],
        )
        acknowledge_upgrade(root, path, journal)
    return True


def acknowledge_upgrade(root, path, journal):
    from .publications import envelope

    operation = journal["operation_id"]
    if (
        journal.get("state") != "VERIFIED"
        or not (root / "publications" / f"{operation}.json").is_file()
    ):
        return
    _, head = envelope(root)
    if head["publication_id"] != operation:
        return
    refs = {row["name"]: row for row in head["tables"]}
    if refs.get(BASES) != journal["receipt"] or (
        head["previous_publication_id"] != journal["base_publication_id"]
    ):
        raise IntegrityError("Compact bases publication does not match the verified cutover")
    _sync_live_receipt(root, journal["base_publication_id"], operation)
    journal.update(state="ACKNOWLEDGED", migrated_publication_id=operation)
    atomic_json(path, journal)


def write_blocks(
    current, table, properties, writer, *, hours=(), withdrawals=(), results=(), starts=None
):
    """Compare exact keys in the owned blocks before deciding whether to write."""
    incoming = {row["base_id"]: row for row in table.to_pylist()}
    if len(incoming) != table.num_rows:
        raise IntegrityError("Repeated calculation base in the same publication")
    owned = set(hours)
    replaced_details = set(withdrawals) | set(results)
    starts = starts or {}
    blocks = {row[BASES_BLOCK] for row in incoming.values()}
    blocks.update(base_block(instant) for _, instant in owned)
    blocks.update(
        base_block(starts[key]) if key in starts else "undated" for key in replaced_details
    )
    if not blocks:
        return "reuse"

    pending = dict(incoming)
    edits = []
    dataset = current.to_pyarrow_dataset(
        file_pruning_predicate=[(BASES_BLOCK, "in", sorted(blocks))]
    )
    for batch in dataset.scanner(batch_size=2048, use_threads=False).to_batches():
        for old in batch.to_pylist():
            identity = old["base_id"]
            if identity in pending:
                row = pending.pop(identity)
                if row != old:
                    edits.append({**row, "remove_base": False})
            elif old["id_resultado"] in replaced_details or (
                old["tipo_ventana"] == "HOUR"
                and (old["id_produccion"], old["inicio"]) in owned
                and old["id_resultado"] is None
            ):
                edits.append({**old, "remove_base": True})

    if not edits:
        if not pending:
            return "reuse"
        properties.max_commit_retries = 0
        write_deltalake(
            current,
            pa.Table.from_pylist(list(pending.values()), schema=table.schema),
            mode="append",
            writer_properties=writer,
            target_file_size=2 * 1024 * 1024,
            commit_properties=properties,
        )
        return "append"

    edits.extend({**row, "remove_base": False} for row in pending.values())
    source = pa.Table.from_pylist(
        edits, schema=table.schema.append(pa.field("remove_base", pa.bool_(), nullable=False))
    )
    from .publications import _sql_in

    touched = _sql_in(BASES_BLOCK, sorted(set(source[BASES_BLOCK].to_pylist())))
    updates = {column: f's."{column}"' for column in table.schema.names}
    (
        current.merge(
            source,
            f"t.base_id = s.base_id AND {touched}",
            source_alias="s",
            target_alias="t",
            writer_properties=writer,
            commit_properties=properties,
        )
        .when_matched_delete(predicate="s.remove_base")
        .when_matched_update(updates, predicate="NOT s.remove_base")
        .when_not_matched_insert(updates, predicate="NOT s.remove_base")
        .execute()
    )
    return "block_merge"
