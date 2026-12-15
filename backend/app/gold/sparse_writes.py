"""Compare confirmed target keys before making a Delta commit."""

import pyarrow as pa
import pyarrow.dataset as ds
from deltalake import write_deltalake


def hour_score_ids(snapshot, hours):
    owners = set(hours)
    starts = list({start for _, start in owners})
    expression = ds.field("inicio").isin(pa.array(starts, type=pa.timestamp("us"))) & (
        ds.field("tipo_ventana").cast("string") == "HOUR"
    )
    return {
        row["id_resultado"]
        for batch in snapshot.batches(
            "quality_scores",
            columns=["id_resultado", "id_produccion", "inicio"],
            expression=expression,
            file_pruning_predicate=[
                [("inicio", "=", start), ("id_produccion", "=", identity)]
                for identity, start in sorted(owners)
            ],
        )
        for row in batch.to_pylist()
        if (row["id_produccion"], row["inicio"]) in owners
    }


def write_rows(snapshot, current, name, table, keys, properties, writer, *, scope=None):
    """Return None if the caller's replacement scope cannot be safely narrowed."""
    incoming = {tuple(row[key] for key in keys): row for row in table.to_pylist()}
    if scope is None and not incoming:
        return "reuse"
    if scope is not None:
        column, values = scope
        if any(value not in values for value in table[column].to_pylist()):
            return None
    elif len(keys) == 1:
        column = keys[0]
        values = {key[0] for key in incoming}
    else:
        return None
    if not values:
        return "reuse"
    # A full production recomputation has its own streamed writer and validation.
    if len(values) > 4096:
        return None
    filter_values = sorted(values)
    if any(not isinstance(value, str) for value in filter_values):
        return None
    candidates = snapshot.batches(
        name,
        expression=ds.field(column).cast("string").isin(filter_values),
        file_pruning_predicate=[(column, "in", filter_values)],
        _physical=True,
    )
    pending = dict(incoming)
    edits = []
    for batch in candidates:
        for old in batch.to_pylist():
            identity = tuple(old[key] for key in keys)
            row = pending.pop(identity, None)
            if row is not None and row != old:
                edits.append({**row, "remove_row": False})
            elif row is None and scope is not None:
                edits.append({**old, "remove_row": True})
    if not edits:
        if not pending:
            return "reuse"
        properties.max_commit_retries = 0
        write_deltalake(
            current,
            pa.Table.from_pylist(list(pending.values()), schema=table.schema),
            mode="append",
            writer_properties=writer,
            commit_properties=properties,
        )
        return "append"

    from .publications import _sql_in

    edits.extend({**row, "remove_row": False} for row in pending.values())
    source = pa.Table.from_pylist(
        edits, schema=table.schema.append(pa.field("remove_row", pa.bool_(), nullable=False))
    )
    join = " AND ".join(f't."{key}" = s."{key}"' for key in keys)
    join += " AND " + _sql_in(column, sorted(set(source[column].to_pylist())))
    values_by_column = {field: f's."{field}"' for field in table.schema.names}
    (
        current.merge(
            source,
            join,
            source_alias="s",
            target_alias="t",
            writer_properties=writer,
            commit_properties=properties,
        )
        .when_matched_delete(predicate="s.remove_row")
        .when_matched_update(values_by_column, predicate="NOT s.remove_row")
        .when_not_matched_insert(values_by_column, predicate="NOT s.remove_row")
        .execute()
    )
    return "key_merge"
