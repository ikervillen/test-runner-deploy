"""Replace only the changed temporal scope of the Live MIA rejection table."""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from datetime import timedelta
from functools import reduce
from operator import or_

import pyarrow.dataset as ds
from deltalake import write_deltalake
from deltalake.writer import WriterProperties

from .common import canonical
from .memory import memory_stage

TIME = "periodo_inicio"
OBS = "id_observacion"
BATCH_ROWS = 1024
TARGET_FILE_BYTES = 16 * 1024**2
INDEX_BYTES = 256 * 1024**2


def _literal(value):
    return "'" + value.replace("'", "''") + "'"


def _timestamp(value):
    # Delta's kernel compares the literal with timestamp_ntz microsecond statistics.
    return f"CAST('{value.isoformat(sep=' ')}' AS TIMESTAMP(6))"


def _intervals(values):
    merged = []
    for left, right in sorted(values):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
        elif left < right:
            merged.append((left, right))
    return merged


def replace_rejections(table, incoming, bounds, properties, directory, batch_reader):
    """Keep global observation-key upserts and production-scoped withdrawals.

    An observation's origin and period come from the Silver key, independently
    of its assigned production. A reassignment may therefore replace a row
    in another production. Match those rows through the immutable time/origin.
    """
    scope = defaultdict(set)
    for production, left, right in bounds:
        scope["id_produccion", production].add(
            (left.replace(microsecond=0), right.replace(microsecond=0))
        )
    with (
        tempfile.TemporaryDirectory(prefix="mia-rejections-", dir=directory) as work,
        closing(sqlite3.connect(work + "/keys.sqlite", check_same_thread=False)) as index,
    ):
        index.execute("PRAGMA journal_mode=OFF")  # Disposable, rebuilt from pinned evidence.
        index.execute("PRAGMA cache_size=-4096")
        page_size = index.execute("PRAGMA page_size").fetchone()[0]
        index.execute(f"PRAGMA max_page_count={INDEX_BYTES // page_size}")
        index.execute("CREATE TABLE incoming (id TEXT PRIMARY KEY, hash BLOB) WITHOUT ROWID")
        incoming_count = 0
        for row in incoming():
            stamp = row[TIME]
            floor = stamp.replace(minute=stamp.minute // 10 * 10, second=0, microsecond=0)
            scope["origen_fenix", row["origen_fenix"]].add((floor, floor + timedelta(minutes=10)))
            index.execute(
                "INSERT INTO incoming VALUES (?, ?)",
                (row[OBS], hashlib.sha256(canonical(row)).digest()),
            )
            incoming_count += 1
        index.commit()

        selectors = {key: _intervals(values) for key, values in scope.items()}
        clauses = [
            (column, identity, left, right)
            for (column, identity), intervals in sorted(selectors.items())
            for left, right in intervals
        ]
        if not clauses:
            return {
                "decoded_rows": 0,
                "scope_rows": 0,
                "candidate_files": 0,
                "incoming_rows": 0,
                "replacement_written": False,
            }
        filters = [
            [(column, "=", identity), (TIME, ">=", left), (TIME, "<", right)]
            for column, identity, left, right in clauses
        ]
        dataset = table.to_pyarrow_dataset(file_pruning_predicate=filters)
        time_field = ds.field(TIME)
        times = reduce(
            or_,
            (
                (time_field >= left) & (time_field < right)
                for left, right in _intervals({(left, right) for _, _, left, right in clauses})
            ),
        )

        work_stats = {"decoded_rows": 0, "scope_rows": 0, "candidate_files": len(dataset.files)}

        def accepted():
            scanner = dataset.scanner(
                filter=times,
                batch_size=BATCH_ROWS,
                use_threads=False,
                batch_readahead=1,
                fragment_readahead=1,
            )
            for batch in scanner.to_batches():
                work_stats["decoded_rows"] += batch.num_rows
                for row in batch.to_pylist():
                    stamp = row[TIME]
                    in_bounds = any(
                        left <= stamp < right
                        for left, right in selectors.get(
                            ("id_produccion", row["id_produccion"]), ()
                        )
                    )
                    in_origin = any(
                        left <= stamp < right
                        for left, right in selectors.get(("origen_fenix", row["origen_fenix"]), ())
                    )
                    if in_bounds or in_origin:
                        matched = index.execute(
                            "SELECT hash FROM incoming WHERE id=?", (row[OBS],)
                        ).fetchone()
                        yield row, in_bounds, matched

        matched_count = 0
        changed = False
        for row, in_bounds, match in accepted():
            work_stats["scope_rows"] += 1
            if match:
                matched_count += 1
                changed |= match[0] != hashlib.sha256(canonical(row)).digest()
            elif in_bounds:
                changed = True
        write_required = changed or matched_count != incoming_count
        if write_required:
            predicate = " OR ".join(
                f'("{column}" = {_literal(identity)} AND "{TIME}" >= {_timestamp(left)} '
                f'AND "{TIME}" < {_timestamp(right)})'
                for column, identity, left, right in clauses
            )

            def replacement():
                yield from incoming()
                for row, in_bounds, match in accepted():
                    if not in_bounds and not match:
                        yield row

            properties.max_commit_retries = 0
            with memory_stage("delta_replace_mia_write", table="mia_rejections"):
                write_deltalake(
                    table,
                    batch_reader(replacement()),
                    mode="overwrite",
                    predicate=predicate,
                    target_file_size=TARGET_FILE_BYTES,
                    writer_properties=WriterProperties(
                        max_row_group_size=4096, compression="SNAPPY"
                    ),
                    commit_properties=properties,
                )
        return {
            **work_stats,
            "incoming_rows": incoming_count,
            "replacement_written": write_required,
        }
