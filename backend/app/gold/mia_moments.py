"""Derived Live MIA moments over the acknowledged Gold reference vector."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from time import perf_counter
from urllib.parse import unquote

import portalocker
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .common import IntegrityError, digest, within
from .mia_statistics import LIVE_SAMPLE, Moments
from .publications import Snapshot

VALUES = "mia_reference_values"
SETS = "mia_reference_sets"
PREFIX = LIVE_SAMPLE + ":"
# A sparse Fenwick tree over hours. Only summaries are persisted; the cut's
# exact membership, values and tombstones remain in the published Delta tables.
# datetime's representable hours since year 1 fit in this range.
HORIZON = 1 << 27
BOOTSTRAP_FILES = 64
BOOTSTRAP_ROW_GROUPS = 64
BOOTSTRAP_SECONDS = 1.5
CATCH_UP_VERSIONS = 8
VALUE_COLUMNS = ["reference_id", "espacio_defecto", "codigo_defecto", "media_percent", "estado"]
SET_COLUMNS = ["reference_id", "reference_rule_id", "valor"]


def _hour(when):
    return (when.toordinal() - 1) * 24 + when.hour + 1


def _prefix(when):
    return PREFIX + when.isoformat(timespec="seconds") + ":"


def _is_sample(name):
    return name.startswith(PREFIX)


def _sample_key(identity):
    marker, model = identity[len(PREFIX) :].rsplit(":", 1)
    if len(model) != 64 or any(c not in "0123456789abcdef" for c in model):
        raise IntegrityError("Invalid published Live MIA sample identity")
    return datetime.fromisoformat(marker), model


def index_path(root: Path) -> Path:
    return root / "checkpoint" / "mia-live-moments-v1.sqlite"


def index_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    return portalocker.Lock(path.with_suffix(".lock"), timeout=0)


MOMENTS_TABLE = """
    CREATE TABLE IF NOT EXISTS moments (
        node INTEGER NOT NULL, model TEXT NOT NULL, space TEXT NOT NULL, code TEXT NOT NULL,
        n INTEGER NOT NULL, total TEXT NOT NULL, squares TEXT NOT NULL,
        PRIMARY KEY (node, model, space, code)
    ) WITHOUT ROWID
"""


class LiveMoments:
    """Resumable read index, never authoritative for samples or publication."""

    def __init__(self, path: Path | None = None, *, connection: sqlite3.Connection | None = None):
        if connection is None:
            if path is None:
                raise IntegrityError("A MIA index needs its database")
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path)
            self.db.execute("PRAGMA cache_size=-4096")
            self.db.executescript(
                """
            CREATE TABLE IF NOT EXISTS checkpoint (name TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS edges (
                name TEXT NOT NULL, hour INTEGER NOT NULL, path TEXT NOT NULL,
                row_group INTEGER NOT NULL,
                PRIMARY KEY (name,hour,path,row_group)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS edges_by_file ON edges(name,path);
                """
                + MOMENTS_TABLE
            )
        else:
            self.db = connection
        self.snapshot: Snapshot | None = None
        self.cut_reads: dict[tuple[str, datetime, datetime | None], list[dict]] = {}
        self.decoded = 0
        self.files = 0
        self.nodes_read = 0

    def apply_native(self, inserted, removed=()):
        changed = defaultdict(Moments)
        self._sum_rows(removed, -1, changed)
        self._sum_rows(inserted, 1, changed)
        self._apply_updates(changed)

    def close(self):
        self.db.close()

    def checkpoint(self, name=VALUES):
        row = self.db.execute("SELECT payload FROM checkpoint WHERE name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def _save(self, name, state):
        self.db.execute(
            "INSERT OR REPLACE INTO checkpoint VALUES (?, ?)",
            (name, json.dumps(state, sort_keys=True)),
        )

    def advance(self, snap: Snapshot | None):
        self.snapshot = snap
        self.cut_reads.clear()
        if snap is None:
            return self.checkpoint() is None
        available = {ref["name"] for ref in snap.manifest["tables"]}
        if not {VALUES, SETS} <= available:
            return False
        ready = [self._advance_table(snap, name) for name in (VALUES, SETS)]
        return all(ready)

    def _advance_table(self, snap, name):
        ref = snap.ref(name)
        table = snap.table(name)
        if table.metadata().partition_columns or table.protocol().reader_features:
            raise IntegrityError("Unsupported Delta layout for Live MIA summaries")
        state = self.checkpoint(name) or {
            "table": ref["table_id"],
            "schema": ref["schema_id"],
            "publication": snap.publication_id,
            "after": "",
            "version": None,
        }
        if (state["table"], state["schema"]) != (ref["table_id"], ref["schema_id"]):
            raise IntegrityError("MIA summary index belongs to another Delta table or schema")
        directory = within(snap.root, ref["uri"])
        if state["version"] is None and not self._bootstrap(snap, name, directory, table, state):
            return False
        target = ref["delta_version"]
        if state["version"] > target:
            # An earlier rollback pin cannot use a summary of the newer snapshot.
            return False
        stop = min(target, state["version"] + CATCH_UP_VERSIONS)
        for version in range(state["version"] + 1, stop + 1):
            self._apply_version(name, directory, version, state)
        return state["version"] == target

    def _bootstrap(self, snap, name, directory, table, state):
        if snap.publication_id != state["publication"]:
            base = Snapshot.open(snap.root, publication_id=state["publication"], scoped=True)
            table = base.table(name)
        after = state["after"]
        unfinished = state.get("next_group")
        candidates = sorted(
            uri
            for uri in table.file_uris(file_pruning_predicate=[("reference_id", ">=", PREFIX)])
            if uri > after or (uri == after and unfinished is not None)
        )
        batch = candidates[:BOOTSTRAP_FILES]
        snap._verify_files(name, batch)
        deadline = perf_counter() + BOOTSTRAP_SECONDS
        groups_left = BOOTSTRAP_ROW_GROUPS
        finished = 0
        with self.db:
            for uri in batch:
                relative = Path(uri).resolve().relative_to(directory).as_posix()
                first = unfinished if uri == after and unfinished is not None else 0
                next_group, scanned = self._add_file(
                    name,
                    directory,
                    relative,
                    update_moments=True,
                    first=first,
                    limit=groups_left,
                    deadline=deadline,
                )
                state.update(after=uri, next_group=next_group)
                groups_left -= scanned
                if next_group is not None:
                    break
                finished += 1
                if groups_left <= 0 or perf_counter() >= deadline:
                    break
            complete = len(candidates) == finished
            if complete:
                state["version"] = table.version()
            self._save(name, state)
        return complete

    def _apply_version(self, name, directory, version, state):
        log = directory / "_delta_log" / f"{version:020d}.json"
        changed = defaultdict(Moments)
        with log.open(encoding="utf-8") as stream, self.db:
            for line in stream:
                action = json.loads(line)
                for kind in ("remove", "add"):
                    file = action.get(kind)
                    if not file:
                        continue
                    if file.get("deletionVector"):
                        raise IntegrityError("Unsupported deletion vector in MIA summaries")
                    path = unquote(file["path"])
                    data_change = file.get("dataChange", True)
                    if kind == "add":
                        statistics = json.loads(file.get("stats") or "{}")
                        maximum = statistics.get("maxValues", {}).get("reference_id")
                        if maximum is None or maximum >= PREFIX:
                            self._add_file(
                                name, directory, path, update_moments=data_change, changed=changed
                            )
                    else:
                        removed = self.db.execute(
                            "DELETE FROM edges WHERE (name,path)=(?,?)", (name, path)
                        )
                        if name == VALUES and data_change and removed.rowcount:
                            self._scan_file(
                                directory,
                                path,
                                VALUE_COLUMNS,
                                lambda _, rows: self._sum_rows(rows, -1, changed),
                            )
            self._apply_updates(changed)
            state["version"] = version
            self._save(name, state)

    def _add_file(
        self,
        name,
        directory,
        path,
        *,
        update_moments,
        first=0,
        limit=None,
        deadline=None,
        changed=None,
    ):
        hours: dict[int, set[int]] = defaultdict(set)
        columns = (
            SET_COLUMNS if name == SETS else VALUE_COLUMNS if update_moments else ["reference_id"]
        )

        def add(group, rows):
            for row in rows:
                when, model = _sample_key(row["reference_id"])
                if name == SETS and (
                    row["reference_rule_id"] != LIVE_SAMPLE or digest(row["valor"]) != model
                ):
                    raise IntegrityError("Published MIA population disagrees with its identity")
                hours[group].add(_hour(when))
            # Gold's publication contract already links every value to its set.
            if name == VALUES and update_moments:
                if changed is None:
                    updates = defaultdict(Moments)
                    self._sum_rows(rows, 1, updates)
                    self._apply_updates(updates)
                else:
                    self._sum_rows(rows, 1, changed)

        progress = self._scan_file(
            directory, path, columns, add, first=first, limit=limit, deadline=deadline
        )
        self.db.executemany(
            "INSERT INTO edges VALUES (?,?,?,?)",
            ((name, hour, path, group) for group, values in hours.items() for hour in values),
        )

        return progress

    def _scan_file(
        self,
        directory,
        path,
        columns,
        consume,
        *,
        bounds=None,
        groups=None,
        first=0,
        limit=None,
        deadline=None,
    ):
        self.files += 1
        processed = 0
        with pq.ParquetFile(within(directory, path)) as source:
            requested = range(first, source.num_row_groups) if groups is None else groups
            for group in requested:
                if limit is not None and processed >= limit:
                    return group, processed
                if deadline is not None and processed and perf_counter() >= deadline:
                    return group, processed
                for batch in source.iter_batches(
                    columns=columns,
                    row_groups=[group],
                    batch_size=4096,
                    use_threads=False,
                ):
                    self.decoded += batch.num_rows
                    # MERGE emits string_view; Arrow 23 cannot take/filter those arrays.
                    if any(pa.types.is_string_view(column.type) for column in batch.columns):
                        batch = pa.record_batch(
                            [
                                pc.cast(column, "string")
                                if pa.types.is_string_view(column.type)
                                else column
                                for column in batch.columns
                            ],
                            names=batch.schema.names,
                        )
                    identity = batch["reference_id"]
                    if bounds is None:
                        mask = pc.starts_with(identity, PREFIX)
                    else:
                        mask = pc.and_(
                            pc.greater_equal(identity, bounds[0]), pc.less(identity, bounds[1])
                        )
                    consume(group, batch.filter(mask).to_pylist())

                processed += 1
        return None, processed

    @staticmethod
    def _sum_rows(rows, sign, updates):
        for row in rows:
            identity = row["reference_id"]
            if row["estado"] != "READY" or not _is_sample(identity):
                continue
            when, model = _sample_key(identity)
            key = (_hour(when), model, row["espacio_defecto"], row["codigo_defecto"])
            updates[key] += Moments.sample(row["media_percent"], sign)

    def _apply_updates(self, updates):
        by_node = defaultdict(Moments)
        for (node, *defect), moment in updates.items():
            if moment == Moments():
                continue
            while node <= HORIZON:
                by_node[node, *defect] += moment
                node += node & -node
        for key, delta in by_node.items():
            if delta == Moments():
                continue
            current = self.db.execute(
                "SELECT n,total,squares FROM moments WHERE (node,model,space,code)=(?,?,?,?)", key
            ).fetchone()
            combined = delta + _moments(current)
            if combined.n < 0 or (not combined.n and (combined.total or combined.squares)):
                raise IntegrityError("Inconsistent MIA sample changes in confirmed Gold")
            if combined.n:
                self.db.execute(
                    "INSERT OR REPLACE INTO moments VALUES (?,?,?,?,?,?,?)",
                    (*key, combined.n, str(combined.total), str(combined.squares)),
                )
            elif current:
                self.db.execute("DELETE FROM moments WHERE (node,model,space,code)=(?,?,?,?)", key)

    def before_hour(self, model, keys, when):
        node = _hour(when) - 1
        nodes = []
        while node:
            nodes.append(node)
            node -= node & -node
        values = {}
        if not nodes:
            return values
        placeholders = ",".join("?" for _ in nodes)
        rows = self.db.execute(
            "SELECT space,code,n,total,squares FROM moments "
            f"WHERE node IN ({placeholders}) AND model=?",
            (*nodes, digest(model)),
        )
        for space, code, *moment in rows:
            self.nodes_read += 1
            key = (space, code)
            if key in keys:
                values[key] = values.get(key, Moments()) + _moments(moment)
        return values

    def before_cut(self, model, keys, when):
        start = when.replace(minute=0, second=0, microsecond=0)
        values = self.before_hour(model, keys, start)
        if start < when:
            identity = digest(model)
            for row in self._range(VALUES, start, when):
                defect = (row["espacio_defecto"], row["codigo_defecto"])
                if (
                    row["estado"] == "READY"
                    and row["reference_id"].endswith(":" + identity)
                    and defect in keys
                ):
                    values[defect] = values.get(defect, Moments()) + Moments.sample(
                        row["media_percent"]
                    )
        return values

    def at_cut(self, when):
        return self._range(SETS, when, None), self._range(VALUES, when, None)

    def _range(self, name, start, end):
        key = (name, start, end)
        if key not in self.cut_reads:
            if self.snapshot is None:
                return []
            lower = _prefix(start)
            upper = _prefix(end) if end else lower[:-1] + ";"
            columns = VALUE_COLUMNS if name == VALUES else SET_COLUMNS
            if self.snapshot.manifest.get("storage") == "sqlite":
                rows = [
                    dict(row)
                    for row in self.db.execute(
                        f"SELECT {','.join(columns)} FROM {name} WHERE dead IS NULL "
                        "AND reference_id>=? AND reference_id<? ORDER BY reference_id",
                        (lower, upper),
                    )
                ]
                self.decoded += len(rows)
                self.cut_reads[key] = rows
                return rows
            directory = within(self.snapshot.root, self.snapshot.ref(name)["uri"])
            stored = self.db.execute(
                "SELECT path,row_group FROM edges WHERE (name,hour)=(?,?) ORDER BY path,row_group",
                (name, _hour(start)),
            )
            files = defaultdict(list)
            for relative, group in stored:
                files[relative].append(group)
            rows: list[dict] = []

            def collect(_group, items):
                rows.extend(items)

            for relative, groups in files.items():
                self._scan_file(
                    directory, relative, columns, collect, bounds=(lower, upper), groups=groups
                )
            self.cut_reads[key] = rows
        return self.cut_reads[key]


def _moments(row):
    return Moments(row[0], Fraction(row[1]), Fraction(row[2])) if row else Moments()


def prepare(root: Path):
    """Advance the derived index once against the current immutable publication."""
    path = index_path(root)
    with index_lock(path), closing(LiveMoments(path)) as index:
        snapshot = Snapshot.open(root, scoped=True, require_gold_contract=True)
        ready = index.advance(snapshot)
        return {
            "publication": snapshot.publication_id,
            "ready": ready,
            "rows_decoded": index.decoded,
            "parquet_candidates": index.files,
        }


if __name__ == "__main__":
    from argparse import ArgumentParser

    parser = ArgumentParser(description=prepare.__doc__)
    parser.add_argument("--root", required=True, type=Path)
    print(json.dumps(prepare(parser.parse_args().root)))
