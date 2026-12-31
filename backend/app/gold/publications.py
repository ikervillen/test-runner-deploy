"""Pinned, verified Delta inputs and recoverable multi-table Gold publication.

Only this producer writes metadata. Readers never connect to active ingestion SQLite.
Local atomic replacement and an OS-backed writer lock are prerequisites, not assumed
cross-volume or object-store transactions.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Any

import portalocker
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.fs as fs
from deltalake import CommitProperties, DeltaTable, write_deltalake
from deltalake.transaction import Transaction

from app.infrastructure.query_work import active_query, query_checkpoint

from .common import (
    IntegrityError,
    atomic_json,
    canonical,
    digest,
    immutable_json,
    read_json,
    utc_now,
    within,
)
from .memory import memory_stage
from .mia_fact_write import replace_rejections
from .schemas import KEYS, SCHEMAS, check_row, make_table, partition_columns, schema_id
from .write_telemetry import (
    allocated_bytes,
    commit_metrics,
    legacy_scope_metrics,
    publication_metrics,
)

MANIFEST_SCHEMA = "quality-publication-v1"
POINTER_SCHEMA = "quality-pointer-v1"
RETENTION = {
    "delta.enableExpiredLogCleanup": "true",
    "delta.logRetentionDuration": "interval 7 days",
    "delta.deletedFileRetentionDuration": "interval 7 days",
}
PENDING_INDEX = "pending-operations.json"


def _operations_stamp(folder):
    files = list(folder.glob("*.json")) if folder.is_dir() else []
    latest = max((path.stat().st_mtime_ns for path in files), default=0)
    return {"count": len(files), "mtime_ns": latest}


def remember_pending(root, operation_id, state):
    """Keep a compact pending-operation index beside the publication pointer."""
    path = root / PENDING_INDEX
    identities = []
    if path.is_file():
        try:
            identities = list(read_json(path).get("operation_ids", []))
        except (OSError, ValueError, IntegrityError):
            identities = []
    identities = [item for item in identities if item != operation_id]
    if state != "ACKNOWLEDGED":
        identities.append(operation_id)
    atomic_json(
        path,
        {
            "schema_id": "gold-pending-operations-v1",
            "operation_ids": sorted(set(identities)),
            "stamp": _operations_stamp(root / "operations"),
        },
    )


def pending_journals(root):
    """Return pending journals from the compact index, rebuilding it if inconsistent."""
    folder = root / "operations"
    index = root / PENDING_INDEX
    stamp = _operations_stamp(folder)
    if index.is_file() and folder.is_dir():
        try:
            record = read_json(index)
            identities = record["operation_ids"]
            paths = [folder / f"{identity}.json" for identity in identities]
            if record.get("stamp") == stamp and all(path.is_file() for path in paths):
                return paths
        except (OSError, ValueError, KeyError, TypeError, IntegrityError):
            pass
    paths = sorted(folder.glob("*.json")) if folder.is_dir() else []
    pending = []
    for path in paths:
        if read_json(path).get("state") != "ACKNOWLEDGED":
            pending.append(path.stem)
    if folder.is_dir() or pending:
        atomic_json(
            root / PENDING_INDEX,
            {
                "schema_id": "gold-pending-operations-v1",
                "operation_ids": pending,
                "stamp": _operations_stamp(folder),
            },
        )
    return [folder / f"{identity}.json" for identity in pending]


def _begin_preparation(root, operation, input_id, base_id, cutoff):
    """Record the operation before revision replay so a crash is recoverable."""
    folder = root / "operations"
    folder.mkdir(parents=True, exist_ok=True)
    journal = folder / f"{operation}.json"
    if journal.is_file():
        state = read_json(journal)
        if state.get("state") == "PREPARING" and (
            state.get("input_publication_id") != input_id
            or state.get("base_publication_id") != base_id
        ):
            raise IntegrityError("Prepared operation inputs or base publication changed")
        return
    pending = [
        path
        for path in folder.glob("*.json")
        if path != journal and read_json(path).get("state") != "ACKNOWLEDGED"
    ]
    if pending:
        raise IntegrityError("Recover the pending operation before publishing another input")
    atomic_json(
        journal,
        {
            "operation_id": operation,
            "input_publication_id": input_id,
            "base_publication_id": base_id,
            "cutoff": cutoff,
            "state": "PREPARING",
            "receipts": {},
        },
    )
    remember_pending(root, operation, "PREPARING")


def _packed_update(tables, legacy, industrial, pack):
    """Map a partial legacy publish onto the six physical tables."""
    from .industrial import component_values, keep_base

    packed: dict = {}
    starts = {row["id_resultado"]: row["inicio"] for row in tables.get("quality_scores", ())}
    parts = component_values(tables.get("quality_score_components", ()))
    for name, values in tables.items():
        if name in industrial:
            packed.setdefault(name, []).extend(values)
            continue
        parent = legacy.get(name)
        if parent is None:
            continue
        packed.setdefault(parent, []).extend(
            pack(parent, name, row, starts=starts, parts=parts)
            for row in values
            if keep_base(name, row)
        )
    for name in tables:
        parent = legacy.get(name)
        if parent is not None:
            packed.setdefault(parent, [])
    if not hasattr(tables, "withdrawn_scores"):
        return packed

    class _Update(dict):
        pass

    out = _Update(packed)
    out.withdrawn_scores = tables.withdrawn_scores
    out.spilled = frozenset()
    return out


def _expected_contract(rows, previous) -> dict[str, str]:
    from .contracts import CONTRACT_VERSION, contract_id
    from .industrial import INDUSTRIAL, industrial_id

    previous_id = (previous or {}).get("contract", {}).get("id")
    industrial = set(rows) == set(INDUSTRIAL) or (
        previous_id == industrial_id() and set(rows) <= set(INDUSTRIAL)
    )
    return {"version": CONTRACT_VERSION, "id": industrial_id() if industrial else contract_id()}


def _writer(name: str):
    from deltalake import WriterProperties

    from .industrial import INDUSTRIAL

    if name not in INDUSTRIAL:
        return None
    return WriterProperties(compression="ZSTD")


_SCOPE_FIELDS = (
    "scope_id",
    "id_produccion",
    "source",
    "origin",
    "period_start",
    "period_end",
    "estado",
    "reason_code",
)


def _same_scope(row, accepted) -> bool:
    def instant(value):
        return value.isoformat() if hasattr(value, "isoformat") else value

    return all(instant(row.get(key)) == instant(accepted.get(key)) for key in _SCOPE_FIELDS)


def has_publication(root: Path) -> bool:
    return (root / "current.json").is_file()


def envelope(root: Path, publication_id: str | None = None) -> tuple[dict, dict]:
    pointer = read_json(root / "current.json")
    if pointer.get("schema_id") != POINTER_SCHEMA:
        raise IntegrityError("Unsupported publication pointer")
    relative = (
        pointer["manifest_uri"] if publication_id is None else f"publications/{publication_id}.json"
    )
    manifest = read_json(within(root, relative))
    stored = manifest.pop("manifest_hash", None)
    if manifest.get("schema_id") != MANIFEST_SCHEMA or digest(manifest) != stored:
        raise IntegrityError("Manifest hash/schema verification failed")
    manifest["manifest_hash"] = stored
    if publication_id is None and (
        stored != pointer["manifest_hash"]
        or manifest["publication_id"] != pointer["publication_id"]
    ):
        raise IntegrityError("Pointer and immutable manifest differ")
    return pointer, manifest


def _delta_open(path, *, table, **kwargs):
    with memory_stage("delta_open", table=table):
        return DeltaTable(path, **kwargs)


def table_revisions(snapshot, *names):
    refs = (snapshot.ref(name) for name in names)
    return tuple((ref["table_id"], ref["delta_version"], ref["operation_id"]) for ref in refs)


class MissingDeltaData(IntegrityError):
    """The confirmed Delta receipt is valid but a candidate Parquet is absent."""

    def __init__(self, ref: dict, path: Path) -> None:
        self.details = {
            "table": ref["name"],
            "delta_uri": ref["uri"],
            "delta_version": ref["delta_version"],
            "missing_file": path.as_posix(),
        }
        super().__init__(
            f"{ref['name']} v{ref['delta_version']}: referenced Delta data is missing: {path}"
        )


@dataclass(frozen=True)
class Snapshot:
    root: Path
    manifest: dict
    _verified_tables: dict = field(default_factory=dict, compare=False, repr=False)
    _scoped: bool = field(default=False, compare=False, repr=False)
    _table_cache_size: int | None = field(default=None, compare=False, repr=False)
    _table_lock: Any = field(default_factory=Lock, compare=False, repr=False)
    _shared_tables: Any = field(default=None, compare=False, repr=False)

    @classmethod
    def open(
        cls,
        root: Path,
        *,
        publication_id: str | None = None,
        require_gold_contract: bool = False,
        scoped: bool = False,
        table_cache_size: int | None = None,
        shared_tables=None,
    ) -> Snapshot:
        root = root.resolve(strict=True)
        _, manifest = envelope(root, publication_id)
        snapshot = cls(
            root,
            manifest,
            _scoped=scoped,
            _table_cache_size=table_cache_size,
            _shared_tables=shared_tables if scoped else None,
        )
        if require_gold_contract:
            from .contracts import CONTRACT_VERSION, CONTRACTS, contract_id
            from .industrial import INDUSTRIAL, LEGACY_CONTRACT_ID, LEGACY_TABLES, industrial_id

            accepted = {
                contract_id(): set(CONTRACTS),
                LEGACY_CONTRACT_ID: set(LEGACY_TABLES),
                industrial_id(): set(INDUSTRIAL),
            }
            names = {r["name"] for r in manifest["tables"]}
            identity = (manifest.get("contract") or {}).get("id")
            if manifest.get("contract", {}).get("version") != CONTRACT_VERSION or (
                identity not in accepted
            ):
                raise IntegrityError("Gold contract version/fingerprint is incompatible")
            if names != accepted[identity]:
                raise IntegrityError("Gold contract requires every declared table")
        if len({r["name"] for r in manifest["tables"]}) != len(manifest["tables"]):
            raise IntegrityError("Duplicate table name in publication")
        versions = {r["name"]: r["delta_version"] for r in manifest["tables"]}
        for dependency in manifest.get("dependencies", []):
            if any(versions.get(k) != v for k, v in dependency["input_versions"].items()):
                raise IntegrityError("Derived dependencies belong to incompatible source versions")
        if not snapshot._scoped:
            for ref in manifest["tables"]:
                snapshot.table(ref["name"])
        return snapshot

    @property
    def publication_id(self) -> str:
        return self.manifest["publication_id"]

    def ref(self, name: str) -> dict:
        result = next((r for r in self.manifest["tables"] if r["name"] == name), None)
        if result is None:
            from .industrial import LEGACY, OMITTED

            parent = LEGACY.get(name)
            if parent is not None:
                result = next((r for r in self.manifest["tables"] if r["name"] == parent), None)
                if result is not None:
                    return {**result, "name": name}
            if name in OMITTED and any(
                row["name"] == "calculation_bases" for row in self.manifest["tables"]
            ):
                return {
                    "name": name,
                    "table_id": name,
                    "delta_version": 0,
                    "operation_id": self.publication_id,
                    "uri": "",
                }
        if result is None:
            raise IntegrityError(f"Missing confirmed source: {name}")
        return result

    def table(self, name: str) -> DeltaTable:
        query_checkpoint(table=name)
        with self._table_lock:
            return self._table(name)

    def _table(self, name: str) -> DeltaTable:
        if name in self._verified_tables:
            cached = self._verified_tables.pop(name)
            self._verified_tables[name] = cached
            return cached
        ref = self.ref(name)
        table = (
            self._open_table(name, ref)
            if self._shared_tables is None
            else self._shared_tables.get_or_compute(
                (self.root, digest(ref)), lambda: self._open_table(name, ref)
            )[0]
        )
        if self._table_cache_size != 0:
            if (
                self._table_cache_size is not None
                and len(self._verified_tables) >= self._table_cache_size
            ):
                self._verified_tables.pop(next(iter(self._verified_tables)))
            self._verified_tables[name] = table
        return table

    def _open_table(self, name, ref) -> DeltaTable:
        table = _delta_open(
            str(within(self.root, ref["uri"])), table=name, version=ref["delta_version"]
        )
        if table.metadata().id != ref["table_id"]:
            raise IntegrityError(f"{name}: Delta table identity changed")
        if schema_id(pa.schema(table.schema().to_arrow())) != ref["schema_id"]:
            raise IntegrityError(f"{name}: Delta schema differs from publication")
        # history() may include later commits even on a version-pinned object.
        log = within(self.root, ref["uri"]) / "_delta_log" / f"{ref['delta_version']:020d}.json"
        if log.exists():
            with log.open(encoding="utf-8") as stream:
                commit: dict[str, Any] = next(
                    (
                        obj["commitInfo"]
                        for line in stream
                        if "commitInfo" in (obj := json.loads(line))
                    ),
                    {},
                )
        else:
            history = table.history(1)
            if not history or history[0].get("version") != ref["delta_version"]:
                raise IntegrityError(f"{name}: confirming commit metadata is unavailable")
            commit = history[0]
        if commit.get(ref["operation_field"]) != ref["operation_id"]:
            raise IntegrityError(f"{name}: commit is not the confirmed operation")
        receipt = read_json(within(self.root, ref["receipt_reference"]))
        if (receipt.get("operation_id"), receipt.get("table_id"), receipt.get("delta_version")) != (
            ref["operation_id"],
            ref["table_id"],
            ref["delta_version"],
        ):
            raise IntegrityError(f"{name}: receipt does not confirm the committed version")
        if not self._scoped:
            self._verify_files(name, table.file_uris())
        return table

    def _verify_files(self, name, paths):
        for uri in paths:
            path = Path(uri).resolve()
            if not path.is_relative_to(self.root):
                raise IntegrityError(f"{name}: referenced Delta data is missing/outside store")
            if not path.is_file():
                if path.exists():
                    raise IntegrityError(f"{name}: referenced Delta data is not a regular file")
                raise MissingDeltaData(self.ref(name), path.relative_to(self.root))

    def batches(
        self,
        name: str,
        *,
        columns: list[str] | None = None,
        expression: ds.Expression | None = None,
        batch_size: int = 8192,
        max_rows: int = 250_000,
        file_pruning_predicate=None,
        on_scan=None,
        on_decode=None,
        on_candidates=None,
        on_files=None,
        pushdown: bool | ds.Expression = False,
        _physical: bool = False,
        detail_components=None,
        project_before_filter=False,
    ) -> Iterator[pa.RecordBatch]:
        count = 0
        query_checkpoint(table=name)
        from .industrial import (
            BASE_COLUMNS_OMITTED,
            BASES,
            BASES_URI,
            COMPONENT_VALUES,
            DETAIL_COMPONENTS,
            LEGACY,
            OMITTED,
            TRANSIENT_BASES,
        )

        physical = {row["name"] for row in self.manifest["tables"]}
        six = "calculation_bases" in physical
        if not _physical and six and name == "defect_catalog" and name not in physical:
            from .defect_labels import projected_rows

            rows = projected_rows(self.root, self.manifest.get("input_publication_id"))
            if len(rows) > max_rows:
                raise IntegrityError(f"{name}: per-scope row budget exceeded; split the scope")
            for batch in make_table(name, rows).to_batches(max_chunksize=batch_size):
                if on_decode is not None:
                    on_decode(batch.num_rows)
                batch = batch if expression is None else batch.filter(expression)
                if batch.num_rows:
                    if on_scan is not None:
                        on_scan(batch.num_rows)
                    yield batch if columns is None else batch.select(columns)
            return
        if not _physical and six and name not in physical and name in {*LEGACY, *OMITTED}:
            legacy_inspections = name == TRANSIENT_BASES and self.ref(BASES)["uri"] != BASES_URI
            if name in OMITTED and not legacy_inspections:
                return
            from .schemas import SCHEMAS

            physical_name = BASES if legacy_inspections else LEGACY[name]
            kind = ds.field("base_kind").cast("string") == name
            wanted = columns or [field.name for field in SCHEMAS[name]]
            component_columns = (
                set(wanted) & set(COMPONENT_VALUES)
                if name in DETAIL_COMPONENTS and self.ref(BASES)["uri"] == BASES_URI
                else set()
            )
            # The kind test is a string. Pushing it fails on the string_view
            # values Delta MERGE writes, so only the caller's predicate is pushed.
            excluded = (
                (set(wanted) & BASE_COLUMNS_OMITTED)
                - set(pa.schema(self.table(BASES).schema().to_arrow()).names)
                if physical_name == BASES and set(wanted) & BASE_COLUMNS_OMITTED
                else set()
            )
            read_columns = [column for column in wanted if column not in excluded]
            if component_columns:
                read_columns = list(
                    dict.fromkeys(
                        [*read_columns, "id_resultado"]
                        + (["categoria"] if name == "aql_score_details" else [])
                    )
                )
            for batch in self.batches(
                physical_name,
                columns=read_columns,
                expression=kind if expression is None else kind & expression,
                batch_size=batch_size,
                max_rows=max_rows,
                file_pruning_predicate=file_pruning_predicate,
                on_scan=on_scan,
                on_decode=on_decode,
                on_candidates=on_candidates,
                on_files=on_files,
                pushdown=expression if pushdown is True else pushdown,
                _physical=True,
            ):
                if component_columns:
                    batch = self._restore_detail_components(
                        name, batch, component_columns, detail_components
                    )
                if excluded:
                    batch = pa.RecordBatch.from_arrays(
                        [
                            pa.nulls(batch.num_rows, type=SCHEMAS[name].field(column).type)
                            if column in excluded
                            else batch[column]
                            for column in wanted
                        ],
                        names=wanted,
                    )
                yield batch.select(wanted)
            return
        # The predicate prunes by partition value and by file statistics before decoding.
        # Timestamp pushdown skips the rest of a table. String filters stay after the
        # read: Arrow 23 has no kernel for string_view comparisons written by Delta MERGE.
        table = self.table(name)
        protocol = table.protocol() if self._scoped else None
        if (
            protocol is not None
            and protocol.min_reader_version == 1
            and not protocol.reader_features
            and not table.metadata().partition_columns
        ):
            # The Delta log already chose the candidate files. An unpartitioned
            # reader-v1 table needs no per-column Arrow partition expressions.
            paths: list[str] | tuple[()] = table.file_uris(
                file_pruning_predicate=file_pruning_predicate
            )
            if on_candidates is not None:
                on_candidates(len(paths))
            self._verify_files(name, paths)
            dataset = ds.dataset(
                paths,
                schema=pa.schema(table.schema().to_arrow()),
                format="parquet",
                filesystem=fs.LocalFileSystem(),
            )
        else:
            dataset = table.to_pyarrow_dataset(file_pruning_predicate=file_pruning_predicate)
            paths = dataset.files if self._scoped or on_candidates is not None else ()
            if on_candidates is not None:
                on_candidates(len(paths))
            if self._scoped:
                parent = within(self.root, self.ref(name)["uri"])
                paths = [str(parent / uri) for uri in paths]
                self._verify_files(name, paths)
        if self._scoped and on_files is not None:
            on_files(paths)
        work = active_query.get()
        readahead = (
            {"batch_readahead": 1, "fragment_readahead": 1} if work and work.analytical else {}
        )
        scanner = dataset.scanner(
            columns=columns if expression is None or project_before_filter else None,
            filter=(expression if pushdown else None) if isinstance(pushdown, bool) else pushdown,
            batch_size=batch_size,
            # Single-threaded on purpose: batch order feeds float sums and input hashes,
            # and parity with the frozen legacy reference depends on that order.
            use_threads=False,
            **readahead,
        )
        for batch in scanner.to_batches():
            query_checkpoint(batch.nbytes, name)
            if on_decode is not None:
                on_decode(batch.num_rows)
            # Arrow 23 cannot prune every statistics kind written by Delta MERGE.
            if expression is not None:
                batch = batch.filter(expression)
                if columns is not None:
                    batch = batch.select(columns)
            if (
                six
                and not _physical
                and name in LEGACY
                and LEGACY[name] == name
                and "base_kind" in batch.schema.names
            ):
                batch = batch.filter(ds.field("base_kind").cast("string") == name)
            if batch.num_rows == 0:
                continue
            count += batch.num_rows
            if on_scan is not None:
                on_scan(batch.num_rows)
            if count > max_rows:
                raise IntegrityError(f"{name}: per-scope row budget exceeded; split the scope")
            yield batch

    def rows(self, name: str, **kwargs) -> list[dict]:
        return [r for batch in self.batches(name, **kwargs) for r in batch.to_pylist()]

    def _restore_detail_components(self, name, batch, columns, components):
        from .industrial import COMPONENT_VALUES, component_key, component_values

        if not any(batch[field].null_count for field in columns):
            return batch
        rows = batch.to_pylist()
        missing = [row for row in rows if any(row[field] is None for field in columns)]
        if components is None:
            identities = sorted({row["id_resultado"] for row in missing})
            components = self.rows(
                "quality_score_components",
                columns=["id_resultado", "componente", *COMPONENT_VALUES],
                expression=ds.field("id_resultado").cast("string").isin(identities),
                file_pruning_predicate=[("id_resultado", "in", identities)],
            )
        parts = component_values(components)
        for row in missing:
            values = parts.get(component_key(name, row))
            if values is None:
                raise IntegrityError(f"{name}: compact detail has no accredited score component")
            for column, value in zip(COMPONENT_VALUES, values, strict=True):
                if column in columns and row[column] is None:
                    row[column] = value
        return pa.RecordBatch.from_pylist(rows, schema=batch.schema)


def reference(
    root: Path,
    name: str,
    relative: str,
    version: int,
    operation_id: str,
    *,
    operation_field: str = "gold_operation_id",
) -> dict:
    """Producer-side receipt, only after its accepted commit has been confirmed.

    Ingestion must call this at its confirmation boundary; a consumer cannot infer
    accepted business data merely by finding the highest Delta version.
    """
    table = DeltaTable(str(within(root, relative)), version=version)
    return _receipt(root, name, relative, table, operation_id, operation_field)


def _receipt(root, name, relative, table, operation_id, operation_field="gold_operation_id"):
    version = table.version()
    receipt = {
        "operation_id": operation_id,
        "table_id": table.metadata().id,
        "delta_version": version,
    }
    uri = f"receipts/{digest([name, receipt])}.json"
    immutable_json(within(root, uri), receipt)
    return {
        "name": name,
        "table_id": table.metadata().id,
        "uri": relative,
        "delta_version": version,
        "schema_id": schema_id(pa.schema(table.schema().to_arrow())),
        "operation_id": operation_id,
        "operation_field": operation_field,
        "receipt_reference": uri,
    }


def promote_cas(root: Path, our_refs: list[dict], *, lock_timeout: float = 60, **kwargs) -> dict:
    """Point the current publication at our commits without hiding the other lane.

    The pointer is the registry. It is swapped only while this process holds it,
    for the write itself. If another lane committed a later version of a table we
    also wrote, the caller repeats the merge. The score is not rebuilt.
    """
    our = {ref["name"]: ref for ref in our_refs}
    declared_dependencies = kwargs.pop("dependencies", [])
    deadline = time.monotonic() + lock_timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise portalocker.exceptions.LockException("The publication pointer stayed busy")
        with portalocker.Lock(root / "writer.lock", timeout=min(5, remaining)):
            kwargs.pop("generation", None)
            kwargs.pop("previous", None)
            pointer = None
            merged = {}
            if (root / "current.json").exists():
                pointer, manifest = envelope(root)
                merged = {ref["name"]: ref for ref in manifest["tables"]}
            for name, ref in our.items():
                target = within(root, ref["uri"])
                if (
                    pointer
                    and (target / "_delta_log").exists()
                    and _delta_open(str(target), table=name).version() != ref["delta_version"]
                ):
                    raise CommitConflict(name)
                merged[name] = ref
            from .contracts import CONTRACTS

            dependencies = [
                {
                    "table": name,
                    "input_versions": {
                        parent: merged[parent]["delta_version"]
                        for parent in CONTRACTS[name].parents
                        if parent in merged
                    },
                }
                for name in sorted(merged)
            ]
            return promote(
                root,
                list(merged.values()),
                generation=pointer["generation"] + 1 if pointer else 1,
                previous=pointer["publication_id"] if pointer else None,
                dependencies=dependencies + [d for d in declared_dependencies if d.get("kind")],
                **kwargs,
            )


class CommitConflict(IntegrityError):
    """Our hour landed, then another commit moved that table. Repeat the merge."""


def promote(
    root: Path,
    refs: list[dict],
    *,
    environment: str,
    plant: str,
    input_id: str | None,
    operation_id: str,
    generation: int,
    previous: str | None,
    coverage: list[dict],
    dependencies: list[dict] | None = None,
    source_mode: str = "confirmed",
    contract: dict | None = None,
    business_history: dict | None = None,
) -> dict:
    manifest: dict[str, Any] = {
        "schema_id": MANIFEST_SCHEMA,
        "publication_id": operation_id,
        "environment": environment,
        "plant": plant,
        "created_at": utc_now(),
        "previous_publication_id": previous,
        "input_publication_id": input_id,
        "tables": sorted(refs, key=lambda r: r["name"]),
        "coverage": coverage,
        "dependencies": dependencies or [],
        "source_mode": source_mode,
    }
    if contract is not None:
        manifest["contract"] = contract
    path = root / "publications" / f"{operation_id}.json"
    if business_history is None and previous:
        parent = root / "publications" / f"{previous}.json"
        if parent.is_file():
            business_history = read_json(parent).get("business_history")
    if business_history is not None:
        manifest["business_history"] = business_history
    if path.exists():
        existing = read_json(path)
        for key in (
            "tables",
            "input_publication_id",
            "coverage",
            "dependencies",
            "contract",
            "business_history",
        ):
            if existing.get(key) != manifest.get(key):
                raise IntegrityError("Same publication ID has different contents")
        manifest = existing
    else:
        manifest["manifest_hash"] = digest(manifest)
        immutable_json(path, manifest)
    pointer = {
        "schema_id": POINTER_SCHEMA,
        "generation": generation,
        "publication_id": operation_id,
        "manifest_uri": f"publications/{operation_id}.json",
        "manifest_hash": manifest["manifest_hash"],
    }
    atomic_json(root / "current.json", pointer)
    return manifest


def commit_scope(
    replace_ids: set[str] | None,
    hours: tuple[tuple[str, datetime], ...] | None,
) -> dict:
    """Identity of a commit. A full publication is the empty scope."""
    scope: dict = {}
    if replace_ids:
        scope["productions"] = sorted(replace_ids)
    if hours:
        scope["hours"] = [
            f"{production_id}|{start.isoformat(timespec='seconds')}"
            for production_id, start in sorted(hours)
        ]
    return scope


# Facts are not keyed by the clock hour. Their own time column limits the delete
# to the hour being rewritten, so a previous hour stays stored.
_FACT_TIME = {
    "mia_rejections": "periodo_inicio",
    "mia_inspections": "periodo_inicio",
    "inspection_bases": "periodo_inicio",
    "ar_intervals": "fecha_on",
}


def _sql_in(column: str, values: list[str]) -> str:
    if any("'" in value or "\\" in value for value in values):
        raise IntegrityError("Identifier cannot be used as a delete predicate")
    quoted = ", ".join(f"'{value}'" for value in values)
    return f't."{column}" IN ({quoted})'


def chunk_delete_predicate(
    name: str,
    replace_ids: set[str] | None,
    hours: tuple[tuple[str, datetime], ...] | None = None,
    result_ids: tuple[str, ...] | None = None,
    bounds: tuple[tuple[str, datetime, datetime], ...] | None = None,
) -> str | None:
    """How a chunk removes its own stale rows and leaves every other hour stored.

    An empty string deletes every unmatched row, which is the full publication.
    None keeps unmatched rows: a fact table has no hour columns, so deleting by
    production would remove hours this commit did not recalculate.
    """
    columns = set(SCHEMAS[name].names)
    if bounds and name in _FACT_TIME and "id_produccion" in columns:
        column = _FACT_TIME[name]
        parts = []
        for production_id, left, right in bounds:
            opened = left.strftime("%Y-%m-%d %H:%M:%S")
            closed = right.strftime("%Y-%m-%d %H:%M:%S")
            parts.append(
                f"({_sql_in('id_produccion', [production_id])} "
                f"AND t.\"{column}\" >= timestamp '{opened}' "
                f"AND t.\"{column}\" < timestamp '{closed}')"
            )
        return parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")"
    if bounds is not None and not hours:
        return None
    if hours and {"id_produccion", "inicio", "tipo_ventana"} <= columns:
        grouped: dict[datetime, list[str]] = {}
        for production_id, start in hours:
            grouped.setdefault(start, []).append(production_id)
        parts = []
        for start, identities in sorted(grouped.items()):
            stamp = start.strftime("%Y-%m-%d %H:%M:%S")
            parts.append(
                f"({_sql_in('id_produccion', sorted(set(identities)))} "
                f"AND t.\"inicio\" = timestamp '{stamp}')"
            )
        body = parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")"
        return f"{body} AND t.\"tipo_ventana\" = 'HOUR'"
    if hours and name in _FACT_TIME and "id_produccion" in columns:
        column = _FACT_TIME[name]
        parts = []
        for production_id, start in sorted(set(hours)):
            end = start + timedelta(hours=1)
            opened = start.strftime("%Y-%m-%d %H:%M:%S")
            closed = end.strftime("%Y-%m-%d %H:%M:%S")
            parts.append(
                f"({_sql_in('id_produccion', [production_id])} "
                f"AND t.\"{column}\" >= timestamp '{opened}' "
                f"AND t.\"{column}\" < timestamp '{closed}')"
            )
        return parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")"
    if hours and result_ids and "id_resultado" in columns:
        return _sql_in("id_resultado", sorted(set(result_ids)))
    if not replace_ids or hours:
        return "" if not replace_ids and not hours else None
    if "id_produccion" not in columns:
        return None
    return _sql_in("id_produccion", sorted(replace_ids))


_SCOPE_MERGE_MAX_KEYS = 128


def _changed_scope_keys(table, rows, *, complete, telemetry=None):
    """Return a bounded set of upserts, or None when the existing writer is needed."""
    remaining = {}
    for row in rows:
        remaining[row["scope_id"]] = canonical(row)
    changed = set()
    if telemetry is not None:
        telemetry.update(rows_compared_unchanged=0, comparison_outcome="eligible")
    if not remaining and not complete:
        return changed
    if not complete and len(remaining) > _SCOPE_MERGE_MAX_KEYS:
        if telemetry is not None:
            telemetry["comparison_outcome"] = "limit"
        return None
    pruning = None if complete else [("scope_id", "in", list(remaining))]
    scanner = table.to_pyarrow_dataset(file_pruning_predicate=pruning).scanner(use_threads=False)
    for batch in scanner.to_batches():
        for row in batch.to_pylist():
            key = row["scope_id"]
            expected = remaining.pop(key, None)
            if expected is None:
                if complete:
                    if telemetry is not None:
                        telemetry["comparison_outcome"] = "withdrawal"
                    return None  # An authoritative snapshot withdraws this key.
            elif expected != canonical(row):
                changed.add(key)
                if len(changed) > _SCOPE_MERGE_MAX_KEYS:
                    if telemetry is not None:
                        telemetry.update(comparison_outcome="limit", changed_keys_min=len(changed))
                    return None
            elif telemetry is not None:
                telemetry["rows_compared_unchanged"] += 1
        if not complete and not remaining:
            break
    if len(changed) + len(remaining) > _SCOPE_MERGE_MAX_KEYS:
        if telemetry is not None:
            telemetry.update(
                comparison_outcome="limit", changed_keys_min=len(changed) + len(remaining)
            )
        return None
    changed.update(remaining)
    if telemetry is not None:
        telemetry.update(
            changed_keys=len(changed),
            compared_inserted=len(remaining),
            compared_updated=len(changed) - len(remaining),
        )
    if any("'" in key or "\\" in key for key in changed):
        if telemetry is not None:
            telemetry["comparison_outcome"] = "unsupported_key"
        return None
    return changed


class Publisher:
    """One active writer. Journal contains receipts/hashes, never business rows."""

    def __init__(
        self,
        root: Path,
        *,
        environment: str,
        plant: str,
        failpoint: Callable[[str], None] | None = None,
        verified_base: Snapshot | None = None,
    ):
        self.root = root.resolve()
        self.environment, self.plant = environment, plant
        self.failpoint = failpoint or (lambda _: None)
        self.verified_base = verified_base

    def _verify_receipts(self, refs):
        base = self.verified_base
        verified = (
            {
                ref["name"]: ref
                for ref in base.manifest["tables"]
                if ref["name"] in base._verified_tables
            }
            if base and base.root == self.root
            else {}
        )
        for ref in refs:
            if verified.get(ref["name"]) != ref:
                Snapshot(self.root, {"tables": [ref]}).table(ref["name"])

    def publish(
        self,
        snapshot: Snapshot,
        tables: dict[str, list[dict]],
        *,
        config_id: str,
        cutoff: str,
        coverage: list[dict],
        replacement_scopes: dict[str, dict[str, list]] | None = None,
        replace_ids: set[str] | None = None,
        hours: tuple[tuple[str, datetime], ...] | None = None,
        result_ids: tuple[str, ...] | None = None,
        fact_bounds: tuple[tuple[str, datetime, datetime], ...] | None = None,
        lock_timeout: float = 0,
    ) -> dict:
        from .contracts import CONTRACTS, validate
        from .industrial import INDUSTRIAL, LEGACY, _pack, fold, industrial_id

        if set(tables) == set(CONTRACTS):
            validate(tables, complete=True)
            tables = fold(tables)
        elif (self.root / "current.json").exists():
            _, previous = envelope(self.root)
            if (previous.get("contract") or {}).get("id") == industrial_id() and not set(
                tables
            ) <= set(INDUSTRIAL):
                tables = _packed_update(tables, LEGACY, INDUSTRIAL, _pack)
        if (
            self.root == snapshot.root
            or self.root.is_relative_to(snapshot.root)
            or snapshot.root.is_relative_to(self.root)
        ):
            raise IntegrityError("Gold output and Silver input must be disjoint")
        if (
            snapshot.manifest["environment"] != self.environment
            or snapshot.manifest["plant"] != self.plant
        ):
            raise IntegrityError("Input environment/plant does not match Gold configuration")
        from .defect_labels import publish_input

        publish_input(self.root, snapshot)
        self.root.mkdir(parents=True, exist_ok=True)
        # Delta commits run outside this lock. Only the publication pointer is swapped here.
        return self._publish(
            snapshot,
            tables,
            config_id,
            cutoff,
            coverage,
            replacement_scopes or {},
            replace_ids,
            hours,
            result_ids,
            fact_bounds,
        )

    def _publish_stream(
        self,
        snapshot,
        rows,
        config_id,
        cutoff,
        coverage,
        replace_ids=None,
        hours=None,
        result_ids=None,
        fact_bounds=None,
    ):
        """Publish from the spill file, one batch of 1000 rows at a time."""
        from .contracts import CONTRACTS, ordered, validate

        began = time.perf_counter()
        validate(rows, complete=set(rows) == set(CONTRACTS))
        validation_ms = round((time.perf_counter() - began) * 1000, 2)
        scope = commit_scope(replace_ids, hours)
        operation = digest(["gold-v1", snapshot.publication_id, config_id, cutoff, scope])
        pointer_path = self.root / "current.json"
        pointer, previous = envelope(self.root) if pointer_path.exists() else (None, None)
        if not pointer or pointer["publication_id"] != operation:
            _begin_preparation(
                self.root,
                operation,
                snapshot.publication_id,
                previous["publication_id"] if previous else None,
                cutoff,
            )
        if previous and (
            previous["environment"] != self.environment or previous["plant"] != self.plant
        ):
            raise IntegrityError("Existing Gold store belongs to a different environment/plant")
        expected_contract = _expected_contract(rows, previous)
        if previous and previous.get("contract") != expected_contract:
            raise IntegrityError(
                "Existing Gold contract differs; use an isolated output and validate migration"
            )
        prior_names = {r["name"] for r in previous["tables"]} if previous else set()
        affected = set(rows)
        for name in ordered():
            if any(parent in affected for parent in CONTRACTS[name].parents):
                affected.add(name)
        omitted = (affected & prior_names) - rows.keys()
        if omitted:
            raise IntegrityError(
                f"Dependent tables must be recalculated together: {sorted(omitted)}"
            )
        previous_scores = {}
        if (
            previous
            and "quality_scores" in rows
            and "quality_scores" in prior_names
            and (fact_bounds is None or result_ids)
        ):
            import pyarrow.dataset as ds

            select = list(result_ids) if fact_bounds is not None and result_ids else None
            previous_scores = {
                r["id_resultado"]: r
                for r in Snapshot(self.root, previous, _scoped=select is not None).rows(
                    "quality_scores",
                    expression=ds.field("id_resultado").cast("string").isin(select)
                    if select
                    else None,
                    file_pruning_predicate=[("id_resultado", "in", select)] if select else None,
                )
            }
        previous_scopes = {}
        if (
            previous
            and "publication_scope_status" in rows
            and "publication_scope_status" in prior_names
        ):
            import pyarrow.dataset as ds

            if "publication_scope_status" in getattr(rows, "spilled", ()):
                scope_ids = [
                    row["scope_id"] for row in rows.store.iter_rows("publication_scope_status")
                ]
            else:
                scope_ids = [row["scope_id"] for row in rows["publication_scope_status"]]
            if scope_ids:
                previous_scopes = {
                    row["scope_id"]: row
                    for row in Snapshot(self.root, previous, _scoped=True).rows(
                        "publication_scope_status",
                        expression=ds.field("scope_id").cast("string").isin(scope_ids),
                        file_pruning_predicate=[("scope_id", "in", scope_ids)],
                    )
                }

        live = getattr(snapshot, "document", {}).get("lane") == "live"
        journal = self.root / "operations" / f"{operation}.json"
        existing_state = read_json(journal) if journal.is_file() else None
        if existing_state and existing_state.get("state") == "PREPARING":
            existing_state = None
        previous_journal = (
            self.root / "operations" / f"{previous['publication_id']}.json"
            if live and previous
            else None
        )
        previous_state = (
            read_json(previous_journal) if previous_journal and previous_journal.is_file() else {}
        )
        same_config = previous_state.get("publication_config_id") == config_id
        fact_scope_hash = digest([scope, fact_bounds, result_ids])
        reuse_basis = bool(existing_state and existing_state.get("reuse_score_basis"))

        def prepared(name):
            source = rows.store.iter_rows(name) if name in rows.spilled else rows[name]
            for raw in source:
                row = dict(raw)
                if name == "quality_scores":
                    from .industrial import INDUSTRIAL

                    accepted = previous_scores.get(row["id_resultado"])
                    if set(rows) == set(INDUSTRIAL):
                        row["basis_publication_id"] = None
                    elif row.get("basis_publication_id") is None:
                        row["basis_publication_id"] = (
                            accepted["basis_publication_id"]
                            if reuse_basis and accepted
                            else operation
                        )
                    if accepted and all(
                        row.get(k) == v for k, v in accepted.items() if k != "fecha_calculo"
                    ):
                        row["fecha_calculo"] = accepted["fecha_calculo"]
                elif name == "publication_scope_status":
                    accepted = previous_scopes.get(row["scope_id"])
                    if accepted and _same_scope(row, accepted):
                        row["evidence_reference"] = accepted["evidence_reference"]
                        row["last_successful_discovery"] = accepted["last_successful_discovery"]
                yield check_row(name, row)

        def content_hash(name) -> str:
            hasher = hashlib.sha256()
            count = 0
            for row in prepared(name):
                hasher.update(canonical(row))
                hasher.update(b"\0")
                count += 1
            hasher.update(str(count).encode())
            return hasher.hexdigest()

        names = ordered(rows)
        hashes = {name: content_hash(name) for name in names if name != "quality_scores"}
        if "quality_scores" in rows:
            # The previous basis is reusable only with identical evidence, configuration
            # and table payloads, including details, references, coverage and withdrawals.
            if existing_state is None:
                reuse_basis = bool(
                    same_config
                    and previous_state.get("fact_scope_hash") == fact_scope_hash
                    and not getattr(rows, "withdrawn_scores", ())
                    and all(
                        previous_state["table_hashes"].get(name) == value
                        for name, value in hashes.items()
                    )
                )
            hashes["quality_scores"] = content_hash("quality_scores")
        if pointer and pointer["publication_id"] == operation:
            journal = self.root / "operations" / f"{operation}.json"
            if journal.exists():
                state = read_json(journal)
                if state["table_hashes"] != hashes:
                    raise IntegrityError("Repeated operation produced different data")
                if state["state"] != "ACKNOWLEDGED":
                    state["state"] = "ACKNOWLEDGED"
                    atomic_json(journal, state)
                    remember_pending(self.root, operation, "ACKNOWLEDGED")
            return {"status": "UNCHANGED", "publication_id": operation}
        if existing_state is not None:
            state = existing_state
            if state["table_hashes"] != hashes:
                raise IntegrityError("Recovery inputs or transformation changed")
            if state["state"] == "ACKNOWLEDGED":
                raise IntegrityError(
                    "Operation was already published and has been superseded; "
                    "replaying it would roll the current pointer back"
                )
        else:
            if (self.root / "publications" / f"{operation}.json").is_file():
                raise IntegrityError("Operation was already published and has been superseded")
            pending = [
                p
                for p in pending_journals(self.root)
                if p != journal or read_json(p).get("state") != "PREPARING"
            ]
            if pending and hours is None and fact_bounds is None:
                raise IntegrityError(
                    "Recover the pending operation before publishing another input"
                )
            state = {
                "operation_id": operation,
                "input_publication_id": snapshot.publication_id,
                "state": "PREPARED",
                "table_hashes": hashes,
                "receipts": {},
            }
            if live:
                state.update(
                    publication_config_id=config_id,
                    fact_scope_hash=fact_scope_hash,
                    reuse_score_basis=reuse_basis,
                )
            atomic_json(journal, state)
            remember_pending(self.root, operation, "PREPARED")
        self.failpoint("prepared")
        evidence = {}
        dependencies = independent_dependencies(
            self.root, snapshot, telemetry=evidence, head=previous
        )
        prior_refs = {r["name"]: r for r in previous["tables"]} if previous else {}
        writes = {}
        withdrawn_scores = getattr(rows, "withdrawn_scores", ())
        for name in names:
            table_start = time.perf_counter()
            timings = {}
            strategy = "recovered"
            rel = prior_refs[name]["uri"] if name in prior_refs else f"tables/{name}"
            target = within(self.root, rel)
            bounded_mia = (
                name == "mia_rejections"
                and fact_bounds is not None
                and (bool(fact_bounds) or not hours)
                and getattr(snapshot, "document", {}).get("lane") == "live"
            )
            withdrawals = withdrawn_scores if "id_resultado" in SCHEMAS[name].names else ()
            scoped_hash = digest(
                [hashes[name], scope, withdrawals] if withdrawals else [hashes[name], scope]
            )
            ref = state["receipts"].get(name)
            if ref is None:
                after = None
                current = (
                    _delta_open(str(target), table=name)
                    if (target / "_delta_log").exists()
                    else None
                )
                last = current.history(1)[0] if current else {}
                delete_predicate = chunk_delete_predicate(
                    name, replace_ids, hours, result_ids, fact_bounds
                )
                if withdrawals:
                    withdrawn = _sql_in("id_resultado", list(withdrawals))
                    if delete_predicate is None:
                        delete_predicate = withdrawn
                    elif delete_predicate:
                        delete_predicate = f"({delete_predicate}) OR ({withdrawn})"
                full_scope_snapshot = not scope and fact_bounds is None
                if current is not None and last.get("gold_operation_id") != operation:
                    accepted = prior_refs.get(name)
                    if accepted is None:
                        raise IntegrityError(
                            "Existing output has no published owner; "
                            "restore its pointer before writing"
                        )
                    same_version = current.version() == accepted["delta_version"]
                    if not same_version and hours is None and fact_bounds is None:
                        raise IntegrityError(
                            "Output changed outside the pending confirmed operation"
                        )
                changed_keys = None
                if (
                    name == "publication_scope_status"
                    and current is not None
                    and last.get("gold_operation_id") != operation
                    and current.version() == prior_refs[name]["delta_version"]
                    and (full_scope_snapshot or delete_predicate in (None, ""))
                ):
                    compare_start = time.perf_counter()
                    changed_keys = _changed_scope_keys(
                        current,
                        prepared(name),
                        complete=full_scope_snapshot or delete_predicate == "",
                        telemetry=timings,
                    )
                    timings["compare_ms"] = round((time.perf_counter() - compare_start) * 1000, 2)
                if last.get("gold_operation_id") == operation:
                    after = current
                    if last.get("gold_content_hash") != scoped_hash:
                        raise IntegrityError("Existing commit has different transformation content")
                elif (
                    name != "publication_scope_status"
                    # The legacy hash has no fact_bounds. Equal input rows do not
                    # certify that this operation has the same withdrawals.
                    and not bounded_mia
                    and last.get("gold_content_hash") == scoped_hash
                ):
                    if name not in prior_refs:
                        raise IntegrityError(
                            "Unreferenced existing output requires explicit recovery"
                        )
                    ref = prior_refs[name]
                    strategy = "reuse"
                elif changed_keys is not None and not changed_keys:
                    ref = prior_refs[name]
                    strategy = "reuse"
                else:
                    properties = CommitProperties(
                        custom_metadata={
                            "gold_operation_id": operation,
                            "gold_content_hash": scoped_hash,
                        },
                        app_transactions=[Transaction(f"gold:{operation}:{name}", 1)],
                    )
                    if current is None:
                        strategy = "create"
                        write_deltalake(
                            target,
                            _batch_reader(name, prepared(name)),
                            mode="error",
                            partition_by=partition_columns(name),
                            configuration=RETENTION,
                            writer_properties=_writer(name),
                            target_file_size=48 * 1024 * 1024,
                            commit_properties=properties,
                        )
                    elif changed_keys and timings.get("compared_inserted") == len(changed_keys):
                        strategy = "append"
                        # These keys were checked on this exact Delta version.
                        properties.max_commit_retries = 0
                        write_deltalake(
                            current,
                            _batch_reader(
                                name,
                                (row for row in prepared(name) if row["scope_id"] in changed_keys),
                            ),
                            mode="append",
                            commit_properties=properties,
                        )
                    elif (
                        name == "publication_scope_status"
                        and full_scope_snapshot
                        and changed_keys is None
                    ):
                        strategy = "overwrite"
                        # A full scope snapshot is authoritative. Stream its replacement directly.
                        write_deltalake(
                            target,
                            _batch_reader(name, prepared(name)),
                            mode="overwrite",
                            commit_properties=properties,
                        )
                    elif bounded_mia:
                        strategy = "bounded_replace"
                        with memory_stage("delta_replace_mia", table=name):
                            timings.update(
                                replace_rejections(
                                    current,
                                    partial(prepared, name),
                                    fact_bounds,
                                    properties,
                                    rows.store.path.parent,
                                    partial(_batch_reader, name),
                                )
                            )
                        if not timings["replacement_written"]:
                            ref = prior_refs[name]
                            strategy = "reuse"
                    else:
                        strategy = "sparse_merge" if changed_keys is not None else "merge"
                        join = " AND ".join(f't."{k}" = s."{k}"' for k in KEYS[name])
                        changed = " OR ".join(
                            f'(t."{k}" IS DISTINCT FROM s."{k}")' for k in SCHEMAS[name].names
                        )
                        before_version = current.version()
                        sparse_data = None
                        if changed_keys is not None:
                            sparse_data = make_table(
                                name, [r for r in prepared(name) if r["scope_id"] in changed_keys]
                            )
                            join += " AND " + _sql_in("scope_id", sorted(changed_keys))
                            delete_predicate = None
                        from deltalake.exceptions import CommitFailedError

                        merge_start = time.perf_counter()
                        for _attempt in range(8):
                            data = (
                                sparse_data
                                if sparse_data is not None
                                else _batch_reader(name, prepared(name))
                            )
                            merge = (
                                current.merge(
                                    data,
                                    join,
                                    source_alias="s",
                                    target_alias="t",
                                    commit_properties=properties,
                                    streamed_exec=sparse_data is None,
                                )
                                .when_matched_update_all(predicate=changed)
                                .when_not_matched_insert_all()
                            )
                            if delete_predicate is not None:
                                delete = merge.when_not_matched_by_source_delete
                                merge = (
                                    delete()
                                    if delete_predicate == ""
                                    else delete(predicate=delete_predicate)
                                )
                            try:
                                with memory_stage("delta_merge", table=name):
                                    merge.execute()
                                break
                            except CommitFailedError:
                                if _attempt == 7:
                                    raise
                                current = _delta_open(str(target), table=name)
                                if sparse_data is not None and current.version() != before_version:
                                    raise
                            finally:
                                del merge
                        timings["merge_wall_ms"] = round(
                            (time.perf_counter() - merge_start) * 1000, 2
                        )
                        after = _delta_open(str(target), table=name)
                        if after.version() == before_version:
                            if name not in prior_refs:
                                raise IntegrityError("No-op commit has no confirmed output receipt")
                            ref = prior_refs[name]
                    self.failpoint(f"commit:{name}")
                if ref is None:
                    if after is None:
                        after = _delta_open(str(target), table=name)
                    ref = _receipt(self.root, name, rel, after, operation)
                state["receipts"][name] = ref
                atomic_json(journal, state)
            timings["strategy"] = strategy
            timings["table_ms"] = round((time.perf_counter() - table_start) * 1000, 2)
            writes[name] = (target, prior_refs.get(name), timings)
            prior_refs[name] = ref
        if (
            existing_state is None
            and same_config
            and pointer is not None
            and previous is not None
            and previous["coverage"] == coverage
            and all(prior_refs[name]["operation_id"] != operation for name in writes)
        ):
            journal.unlink()
            return {
                "status": "UNCHANGED",
                "publication_id": pointer["publication_id"],
                "write_telemetry": publication_metrics(
                    _write_metrics(writes, prior_refs, operation),
                    {},
                    round((time.perf_counter() - began) * 1000, 2),
                    validation_ms=validation_ms,
                ),
            }
        return self._finish(
            snapshot,
            prior_refs,
            state,
            journal,
            operation,
            coverage,
            expected_contract,
            dependencies,
            evidence,
            writes,
            began,
            validation_ms,
        )

    def _publish(
        self,
        snapshot,
        rows,
        config_id,
        cutoff,
        coverage,
        scopes,
        replace_ids=None,
        hours=None,
        result_ids=None,
        fact_bounds=None,
    ):
        from .contracts import CONTRACTS, ordered, validate
        from .industrial import BASES, BASES_BLOCK, BASES_URI, INDUSTRIAL, OLD_BASES_SCHEMA

        if getattr(rows, "spilled", None) or (fact_bounds is not None and hasattr(rows, "spilled")):
            if scopes:
                raise IntegrityError("A spilled publication has no partial replacement scope")
            return self._publish_stream(
                snapshot,
                rows,
                config_id,
                cutoff,
                coverage,
                replace_ids,
                hours,
                result_ids,
                fact_bounds,
            )
        began = time.perf_counter()
        ordered(rows)
        for name, values in rows.items():
            make_table(name, values)
        operation = digest(["gold-v1", snapshot.publication_id, config_id, cutoff, scopes])
        pointer_path = self.root / "current.json"
        pointer, previous = envelope(self.root) if pointer_path.exists() else (None, None)
        if not pointer or pointer["publication_id"] != operation:
            _begin_preparation(
                self.root,
                operation,
                snapshot.publication_id,
                previous["publication_id"] if previous else None,
                cutoff,
            )
        if previous and (
            previous["environment"] != self.environment or previous["plant"] != self.plant
        ):
            raise IntegrityError("Existing Gold store belongs to a different environment/plant")
        expected_contract = _expected_contract(rows, previous)
        if previous and previous.get("contract") != expected_contract:
            raise IntegrityError(
                "Existing Gold contract differs; use an isolated output and validate migration"
            )
        _validate_scopes(rows, scopes)
        prior_names = {r["name"] for r in previous["tables"]} if previous else set()
        # A parent revision cannot silently relabel unchanged derived data as current.
        affected = set(rows)
        for name in ordered():
            if any(parent in affected for parent in CONTRACTS[name].parents):
                affected.add(name)
        omitted = (affected & prior_names) - rows.keys()
        if omitted:
            raise IntegrityError(
                f"Dependent tables must be recalculated together: {sorted(omitted)}"
            )
        candidate = {}
        old_snapshot = Snapshot(self.root, previous) if previous else None
        for name in prior_names | rows.keys():
            if name not in rows or name in scopes:
                old_rows = old_snapshot.rows(name) if name in prior_names else []
                if name in rows:
                    scope = scopes[name]
                    old_rows = [r for r in old_rows if not all(r[k] in v for k, v in scope.items())]
                candidate[name] = [*old_rows, *rows.get(name, [])]
            else:
                candidate[name] = rows[name]
        validation_start = time.perf_counter()
        validate(candidate, complete=set(candidate) == set(CONTRACTS))
        validation_ms = round((time.perf_counter() - validation_start) * 1000, 2)
        old_scores = {}
        if previous:
            prior_by_name = {r["name"]: r for r in previous["tables"]}
            if "quality_scores" in rows and "quality_scores" in prior_by_name:
                identities = sorted(
                    {row["id_resultado"] for row in rows["quality_scores"]}
                    | set(getattr(rows, "withdrawn_scores", ()))
                )
                old = (
                    Snapshot(self.root, previous, _scoped=True).rows(
                        "quality_scores",
                        expression=ds.field("id_resultado").cast("string").isin(identities),
                        file_pruning_predicate=[("id_resultado", "in", identities)],
                    )
                    if identities
                    else []
                )
                by_id = {r["id_resultado"]: r for r in old}
                old_scores = by_id
                for row in rows["quality_scores"]:
                    accepted = by_id.get(row["id_resultado"])
                    if accepted and all(
                        row.get(k) == v for k, v in accepted.items() if k != "fecha_calculo"
                    ):
                        row["fecha_calculo"] = accepted["fecha_calculo"]
                if (
                    previous.get("business_history")
                    and "processing_state" in rows
                    and pointer["publication_id"] != operation
                ):
                    from .business_history import previous_revisions

                    rows["processing_state"].extend(
                        previous_revisions(
                            self.root,
                            Snapshot(self.root, previous, _scoped=True),
                            old_scores,
                            rows,
                            cutoff,
                        )
                    )
            if "processing_state" in rows and "processing_state" in prior_by_name:
                scope_ids = sorted(
                    {
                        row.get("scope_id")
                        for row in rows["processing_state"]
                        if row.get("base_kind") == "publication_scope_status"
                        and row.get("scope_id")
                    }
                )
                old_scopes = {}
                if scope_ids:
                    old_scopes = {
                        r["scope_id"]: r
                        for r in Snapshot(self.root, previous, _scoped=True).rows(
                            "publication_scope_status",
                            expression=ds.field("scope_id").cast("string").isin(scope_ids),
                            file_pruning_predicate=[("scope_id", "in", scope_ids)],
                        )
                    }
                for row in rows["processing_state"]:
                    if row.get("base_kind") != "publication_scope_status":
                        continue
                    accepted = old_scopes.get(row.get("scope_id"))
                    if accepted and _same_scope(row, accepted):
                        row["evidence_reference"] = accepted["evidence_reference"]
                        row["last_successful_discovery"] = accepted["last_successful_discovery"]
        # Validate all tables before allowing the first write.
        tables = {name: make_table(name, values) for name, values in rows.items()}
        if (
            previous
            and BASES in tables
            and not tables[BASES].num_rows
            and any(ref["name"] == BASES and ref["uri"] != BASES_URI for ref in previous["tables"])
        ):
            tables[BASES] = pa.Table.from_pylist([], schema=OLD_BASES_SCHEMA)
        hashes = {name: digest(values) for name, values in rows.items()}
        if pointer and pointer["publication_id"] == operation:
            journal = self.root / "operations" / f"{operation}.json"
            if journal.exists():
                state = read_json(journal)
                if state["table_hashes"] != hashes:
                    raise IntegrityError("Repeated operation produced different data")
                state["state"] = "ACKNOWLEDGED"
                atomic_json(journal, state)
                remember_pending(self.root, operation, "ACKNOWLEDGED")
            return {"status": "UNCHANGED", "publication_id": operation}
        journal = self.root / "operations" / f"{operation}.json"
        if journal.exists():
            state = read_json(journal)
            if state.get("state") == "PREPARING":
                if state.get("base_publication_id") != (
                    previous["publication_id"] if previous else None
                ):
                    raise IntegrityError("Preparation base publication changed")
                state.update(state="PREPARED", table_hashes=hashes, receipts={})
                atomic_json(journal, state)
                remember_pending(self.root, operation, "PREPARED")
            elif state["table_hashes"] != hashes:
                raise IntegrityError("Recovery inputs or transformation changed")
            if state["state"] == "ACKNOWLEDGED":
                raise IntegrityError(
                    "Operation was already published and has been superseded; "
                    "replaying it would roll the current pointer back"
                )
        else:
            if (self.root / "publications" / f"{operation}.json").is_file():
                raise IntegrityError("Operation was already published and has been superseded")
            pending = [
                p
                for p in pending_journals(self.root)
                if p != journal or read_json(p).get("state") != "PREPARING"
            ]
            if pending and not (hours or fact_bounds):
                raise IntegrityError(
                    "Recover the pending operation before publishing another input"
                )
            state = {
                "operation_id": operation,
                "input_publication_id": snapshot.publication_id,
                "state": "PREPARED",
                "table_hashes": hashes,
                "receipts": {},
            }
            atomic_json(journal, state)
            remember_pending(self.root, operation, "PREPARED")
        self.failpoint("prepared")
        evidence = {}
        dependencies = independent_dependencies(
            self.root, snapshot, telemetry=evidence, head=previous
        )
        prior_refs = {r["name"]: r for r in previous["tables"]} if previous else {}
        writes = {}
        withdrawn_scores = getattr(rows, "withdrawn_scores", ())
        for name in ordered(tables):
            table_start = time.perf_counter()
            strategy = "recovered"
            timings = {}
            table = tables[name]
            keys = ("base_id",) if "base_id" in table.schema.names else KEYS[name]
            rel = (
                prior_refs[name]["uri"]
                if name in prior_refs
                else BASES_URI
                if name == BASES and BASES_BLOCK in table.schema.names
                else f"tables/{name}"
            )
            target = within(self.root, rel)
            scope = scopes.get(name, {})
            predicate = None
            if scope:
                parts = []
                for column, values in sorted(scope.items()):
                    if column not in SCHEMAS[name].names or not values:
                        raise IntegrityError(
                            "Replacement scope needs known columns and explicit values"
                        )

                    def literal(value):
                        if type(value) is int:
                            return str(value)
                        if isinstance(value, str):
                            return "'" + value.replace("'", "''") + "'"
                        raise IntegrityError("Scope values must be exact strings or integers")

                    parts.append(f't."{column}" IN ({", ".join(literal(v) for v in values)})')
                predicate = " AND ".join(parts)
            elif hours is not None or fact_bounds is not None or replace_ids:
                predicate = chunk_delete_predicate(
                    name, replace_ids, hours, result_ids, fact_bounds
                )
            else:
                predicate = ""
            withdrawals = withdrawn_scores if "id_resultado" in SCHEMAS[name].names else ()
            if withdrawals:
                withdrawn = _sql_in("id_resultado", list(withdrawals))
                if predicate is None:
                    predicate = withdrawn
                elif predicate:
                    predicate = f"({predicate}) OR ({withdrawn})"
            scoped_hash = digest(
                [hashes[name], scope, withdrawals] if withdrawals else [hashes[name], scope]
            )
            ref = state["receipts"].get(name)
            if ref is None:
                after = None
                current = (
                    _delta_open(str(target), table=name)
                    if (target / "_delta_log").exists()
                    else None
                )
                last = current.history(1)[0] if current else {}
                if current is not None and last.get("gold_operation_id") != operation:
                    accepted = prior_refs.get(name)
                    if accepted is None:
                        raise IntegrityError(
                            "Existing output has no published owner; "
                            "restore its pointer before writing"
                        )
                    same_version = current.version() == accepted["delta_version"]
                    if not same_version and not (hours or fact_bounds):
                        raise IntegrityError(
                            "Output changed outside the pending confirmed operation"
                        )
                if last.get("gold_operation_id") == operation:
                    after = current
                    if last.get("gold_content_hash") != scoped_hash:
                        raise IntegrityError("Existing commit has different transformation content")
                elif last.get("gold_content_hash") == scoped_hash:
                    # Unchanged data reuses its receipt/version without another Delta commit.
                    if name not in prior_refs:
                        raise IntegrityError(
                            "Unreferenced existing output requires explicit recovery"
                        )
                    ref = prior_refs[name]
                    strategy = "reuse"
                else:
                    properties = CommitProperties(
                        custom_metadata={
                            "gold_operation_id": operation,
                            "gold_content_hash": scoped_hash,
                        },
                        app_transactions=[Transaction(f"gold:{operation}:{name}", 1)],
                    )
                    incremental = None
                    if (
                        current is not None
                        and previous is not None
                        and name in INDUSTRIAL
                        and name != BASES
                        and (
                            predicate is None
                            or (hours and name in {"quality_scores", "score_components"})
                        )
                        and prior_refs[name]["delta_version"] == current.version()
                    ):
                        from .sparse_writes import hour_score_ids, write_rows

                        base = Snapshot(self.root, previous, _scoped=True)
                        owned = None
                        if predicate is not None and name == "score_components" and result_ids:
                            owned = ("id_resultado", set(result_ids) | set(withdrawals))
                        if predicate is not None and name == "quality_scores":
                            ids = hour_score_ids(base, hours) | set(withdrawals)
                            ids.update(table["id_resultado"].to_pylist())
                            owned = ("id_resultado", ids)
                        if predicate is not None and owned is None:
                            owned = ("id_resultado", set())
                        incremental = write_rows(
                            base,
                            current,
                            name,
                            table,
                            keys,
                            properties,
                            _writer(name),
                            scope=owned,
                        )
                    if incremental:
                        strategy = incremental
                        if strategy == "reuse":
                            ref = prior_refs[name]
                    elif current is None:
                        strategy = "create"
                        write_deltalake(
                            target,
                            table,
                            mode="error",
                            partition_by=[BASES_BLOCK]
                            if BASES_BLOCK in table.schema.names
                            else partition_columns(name),
                            configuration=RETENTION,
                            writer_properties=_writer(name),
                            target_file_size=2 * 1024 * 1024 if name == BASES else 48 * 1024 * 1024,
                            commit_properties=properties,
                        )
                    elif (
                        name == BASES
                        and BASES_BLOCK in table.schema.names
                        and not scope
                        and (predicate is None or hours)
                    ):
                        from .calculation_storage import write_blocks

                        with memory_stage("delta_base_blocks", table=name):
                            strategy = write_blocks(
                                current,
                                table,
                                properties,
                                _writer(name),
                                hours=hours or (),
                                withdrawals=withdrawals,
                                results=[
                                    row["id_resultado"] for row in rows.get("quality_scores", ())
                                ],
                                starts={
                                    row["id_resultado"]: row["inicio"]
                                    for row in (
                                        *old_scores.values(),
                                        *rows.get("quality_scores", ()),
                                    )
                                },
                            )
                        if strategy == "reuse":
                            ref = prior_refs[name]
                    else:
                        strategy = "merge"
                        names = table.schema.names
                        join = " AND ".join(f't."{k}" = s."{k}"' for k in keys)
                        if predicate is None and keys == ("base_id",) and 0 < table.num_rows <= 256:
                            # Packed keys are stable hashes. A bounded target predicate
                            # lets Delta skip unrelated files even with a small source.
                            join += " AND " + _sql_in("base_id", table["base_id"].to_pylist())
                        changed = " OR ".join(f'(t."{k}" IS DISTINCT FROM s."{k}")' for k in names)
                        delete_scope = predicate
                        # Equal rows are not updated. Unmatched rows stay unless this
                        # commit owns their hour or an explicit replacement scope.
                        before_version = current.version()
                        merger = (
                            current.merge(
                                table,
                                join,
                                source_alias="s",
                                target_alias="t",
                                writer_properties=_writer(name),
                                commit_properties=properties,
                            )
                            .when_matched_update_all(predicate=changed)
                            .when_not_matched_insert_all()
                        )
                        merge_start = time.perf_counter()
                        with memory_stage("delta_merge", table=name):
                            if delete_scope is None:
                                merger.execute()
                            else:
                                merger.when_not_matched_by_source_delete(
                                    predicate=delete_scope or None
                                ).execute()
                        del merger
                        timings["merge_wall_ms"] = round(
                            (time.perf_counter() - merge_start) * 1000, 2
                        )
                        after = _delta_open(str(target), table=name)
                        if after.version() == before_version:
                            if name not in prior_refs:
                                raise IntegrityError("No-op commit has no confirmed output receipt")
                            ref = prior_refs[name]
                    self.failpoint(f"commit:{name}")
                if ref is None:
                    if after is None:
                        after = _delta_open(str(target), table=name)
                    ref = _receipt(self.root, name, rel, after, operation)
                state["receipts"][name] = ref
                atomic_json(journal, state)
            timings["strategy"] = strategy
            timings["table_ms"] = round((time.perf_counter() - table_start) * 1000, 2)
            writes[name] = (target, prior_refs.get(name), timings)
            prior_refs[name] = ref
        return self._finish(
            snapshot,
            prior_refs,
            state,
            journal,
            operation,
            coverage,
            expected_contract,
            dependencies,
            evidence,
            writes,
            began,
            validation_ms,
        )

    def _finish(
        self,
        snapshot,
        prior_refs,
        state,
        journal,
        operation,
        coverage,
        expected_contract,
        dependencies,
        evidence,
        writes,
        began,
        validation_ms,
    ):
        # Each receipt is already durable. A retry verifies those receipts again
        # until the atomic pointer swap, without a second intermediate journal.
        self._verify_receipts(prior_refs.values())
        self.failpoint("verified")
        manifest = promote_cas(
            self.root,
            list(prior_refs.values()),
            environment=self.environment,
            plant=self.plant,
            input_id=snapshot.publication_id,
            operation_id=operation,
            coverage=coverage,
            dependencies=dependencies,
            contract=expected_contract,
        )
        self.failpoint("promoted")
        state["state"] = "ACKNOWLEDGED"
        atomic_json(journal, state)
        remember_pending(self.root, operation, "ACKNOWLEDGED")
        # Delta log reads and allocation stats are telemetry, never a publication barrier.
        metrics = _write_metrics(writes, prior_refs, operation)
        _capture_live_archive(self.root)
        return {
            "status": "PUBLISHED",
            "publication_id": manifest["publication_id"],
            "tables": len(prior_refs),
            "write_telemetry": publication_metrics(
                metrics,
                evidence,
                round((time.perf_counter() - began) * 1000, 2),
                validation_ms=validation_ms,
            ),
            **(
                {
                    "publication_scope_status_write": legacy_scope_metrics(
                        metrics["publication_scope_status"]
                    )
                }
                if "publication_scope_status" in writes
                else {}
            ),
        }


def _write_metrics(writes, refs, operation):
    return {
        name: {**commit_metrics(target, refs[name], previous, operation), **timings}
        for name, (target, previous, timings) in writes.items()
    }


def _capture_live_archive(root) -> None:
    """Record the archive watermark without making it part of publication."""
    try:
        from .live_retention import note_capture

        note_capture(root)
    except Exception as exc:
        try:
            from .live_retention import record_failure

            record_failure(root, exc)
        except Exception:
            return


def _batch_reader(name: str, rows: Iterator[dict]):
    """Arrow batches of 1000 prepared rows, or an empty table when the family is empty."""
    iterator = iter(rows)
    try:
        first = next(iterator)
    except StopIteration:
        return pa.Table.from_pylist([], schema=SCHEMAS[name])

    def batches():
        buffer = [first]
        for row in iterator:
            buffer.append(row)
            if len(buffer) == 1000:
                yield pa.RecordBatch.from_pylist(buffer, schema=SCHEMAS[name])
                buffer = []
        if buffer:
            yield pa.RecordBatch.from_pylist(buffer, schema=SCHEMAS[name])

    return pa.RecordBatchReader.from_batches(SCHEMAS[name], batches())


def _validate_scopes(rows, scopes):
    """Check every scope before the first commit, including tables ordered last."""
    if not set(scopes).issubset(rows):
        raise IntegrityError("Replacement scope has no corresponding output table")
    for name, scope in scopes.items():
        if not scope:
            raise IntegrityError("Replacement scope cannot be empty")
        for column, values in scope.items():
            if column not in SCHEMAS[name].names or not values:
                raise IntegrityError("Replacement scope needs known columns and explicit values")
            if any(type(value) not in {str, int} for value in values):
                raise IntegrityError("Scope values must be exact strings or integers")
        if any(any(r[k] not in v for k, v in scope.items()) for r in rows[name]):
            raise IntegrityError("Output row falls outside its declared replacement scope")


def _independent_pin(snapshot):
    return [
        {
            "kind": "independent-input",
            "input_versions": {},
            "evidence_id": snapshot.publication_id,
            "lane": snapshot.document["lane"],
        }
    ]


def _is_independent_input(snapshot) -> bool:
    return (
        hasattr(snapshot, "document")
        and snapshot.document.get("schema_id") == "quality-independent-input-v1"
    )


def install_independent_evidence(root, snapshot, *, telemetry=None, head=None):
    """Copy and accredit input evidence before calculation or publication."""
    if not _is_independent_input(snapshot):
        return []
    from .evidence import MAX_MANIFEST_BYTES, Evidence, checked_file, evidence_files
    from .evidence_storage import publish_reference
    from .fragment_index import FragmentIndex

    target = root / "evidence"
    target.mkdir(parents=True, exist_ok=True)
    published_index = FragmentIndex(target)
    seen = set()
    if telemetry is not None:
        telemetry.update(
            new_links=0,
            existing_links=0,
            new_copies=0,
            existing_copies=0,
            new_physical_bytes=0,
            accredited_subtrees=0,
            new_tree_pages=0,
        )

    def copy(item):
        uri = item["uri"]
        if uri in seen:
            return
        seen.add(uri)
        kind = publish_reference(snapshot.root, target, item)
        if telemetry is None:
            return
        if kind.endswith("_link"):
            telemetry[f"{kind}s"] += 1
        else:
            telemetry[f"{kind.removesuffix('_copy')}_copies"] += 1
        if kind == "new_copy" and telemetry["new_physical_bytes"] is not None:
            try:
                size = allocated_bytes(target / uri)
            except OSError:
                size = None
            telemetry["new_physical_bytes"] = (
                None if size is None else telemetry["new_physical_bytes"] + size
            )

    def copy_item(item):
        if not isinstance(item, dict):
            return
        if item.get("parts_root"):
            copy_tree(item["parts_root"])
            return
        if "family_roots" in item:
            for node in item["family_roots"].values():
                if node:
                    copy_tree(node)
            return
        if "uri" in item:
            copy(item)
        for part in item.get("parts", ()):
            copy_item(part)
        for page in item.get("parts_pages", ()):
            copy(page)

    def copy_tree(ref, prior=None):
        pending = [(ref, prior, False)]
        while pending:
            node, previous, expanded = pending.pop()
            if node["hash"] in verified_trees:
                continue
            marker = within(target, f"index/ack/{node['hash']}.json")
            if marker.is_file() and read_json(marker) != node:
                raise IntegrityError("Gold fragment accreditation differs")
            # A store without a publication pointer has never run collection.
            if previous == node or (not has_head and within(target, node["uri"]).is_file()):
                checked_file(target, node)
                verified_trees.add(node["hash"])
                if telemetry is not None:
                    telemetry["accredited_subtrees"] += 1
                continue
            if not expanded:
                pending.append((node, previous, True))
                prior_page = published_index.page(previous) if previous else {}
                page = snapshot.index.page(node)
                children = page.get("children", {})
                prior_children = prior_page.get("children", {})
                for key, child in reversed(list(children.items())):
                    pending.append((child, prior_children.get(key), False))
                continue
            # A detached page may survive a bounded collection pass after a child is
            # removed. Only the current published tree proves descendants are live.
            page = snapshot.index.page(node)
            for part in page.get("parts", []):
                copy(part)
            copy(node)
            verified_trees.add(node["hash"])
            if telemetry is not None:
                telemetry["new_tree_pages"] += 1

    prior_tables = {}
    verified_trees: set[str] = set()
    if head is None and (root / "current.json").is_file():
        _, head = envelope(root)
    has_head = head is not None
    if head:
        for dependency in head.get("dependencies", []):
            if dependency.get("kind") == "independent-input":
                if dependency["evidence_id"] == snapshot.publication_id:
                    Evidence.read_manifest(target, snapshot.publication_id)
                    return [dependency]
                _, prior = Evidence.read_manifest(target, dependency["evidence_id"])
                prior_tables = {ref["name"]: ref for ref in prior["tables"]}
                break
    for ref in snapshot.document["tables"]:
        prior_ref = prior_tables.get(ref["name"], {})
        if ref.get("parts_root"):
            copy_tree(ref["parts_root"], prior_ref.get("parts_root"))
        elif "family_roots" in ref:
            for family, node in ref["family_roots"].items():
                if node:
                    copy_tree(node, prior_ref.get("family_roots", {}).get(family))
        else:
            for item in evidence_files(ref):
                copy_item(item)
    for ref in snapshot.wire_document["tables"]:
        for page in ref.get("parts_pages", []):
            publish_reference(snapshot.root, target, page)
    manifest_name = f"{snapshot.publication_id}.json"
    if (snapshot.root / manifest_name).is_file():
        publish_reference(
            snapshot.root, target, {"uri": manifest_name, "hash": snapshot.publication_id}
        )
    else:
        immutable_json(target / manifest_name, snapshot.wire_document, max_bytes=MAX_MANIFEST_BYTES)
    Evidence.open(target, snapshot.publication_id)
    return _independent_pin(snapshot)


def independent_dependencies(root, snapshot, *, telemetry=None, head=None):
    """A Gold pointer can refer only to evidence already copied and verified locally."""
    if not _is_independent_input(snapshot):
        return []
    from .evidence import Evidence

    target = root / "evidence"
    if head is None and (root / "current.json").is_file():
        _, head = envelope(root)
    if head:
        for dependency in head.get("dependencies", []):
            if (
                dependency.get("kind") == "independent-input"
                and dependency["evidence_id"] == snapshot.publication_id
            ):
                Evidence.read_manifest(target, snapshot.publication_id)
                return [dependency]
    try:
        Evidence.read_manifest(target, snapshot.publication_id)
    except FileNotFoundError:
        return install_independent_evidence(root, snapshot, telemetry=telemetry, head=head)
    return _independent_pin(snapshot)
