"""Six Delta tables. Intermediate facts stay in memory for the cycle that needs them."""

from __future__ import annotations

import shutil
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import portalocker
import pyarrow as pa
from deltalake import (
    CommitProperties,
    DeltaTable,
    Transaction,
    WriterProperties,
    write_deltalake,
)

from .common import IntegrityError, atomic_json, digest, read_json, within
from .contracts import CONTRACT_VERSION, CONTRACTS, Contract
from .schemas import KEYS, SCHEMAS, check_row, schema

INDUSTRIAL = (
    "quality_scores",
    "score_components",
    "calculation_bases",
    "mia_references",
    "productions",
    "processing_state",
)
FREE_BYTES = 5 * 1024**3
LEGACY_CONTRACT_ID = "cbe74286ffae344459c87d455b8cd0f3b80796c4a0a6f2b3e97f409c9dcb8039"
INDUSTRIAL_PREFIX = "tables/industrial"
BASES = "calculation_bases"
BASES_URI = f"{INDUSTRIAL_PREFIX}/calculation_bases-v2"
BASES_BLOCK = "base_block"
TRANSIENT_BASES = "inspection_bases"
BASE_COLUMNS_OMITTED = {
    "plant_key",
    "machine_key",
    "model_key",
    "defect_key",
    "date_key",
}
DETAIL_COMPONENTS = frozenset(("aql_score_details", "zc_score_details"))
COMPONENT_VALUES = ("score", "peso", "contribucion")
FOLDED = {
    "score_components": ("quality_score_components",),
    "calculation_bases": (
        "mia_window_exposures",
        "mia_window_bases",
        "ar_window_exposures",
        "ar_window_bases",
        "zc_window_bases",
        "mia_score_details",
        "aql_score_details",
        "dar_score_details",
        "zc_score_details",
    ),
    "mia_references": (
        "mia_reference_sets",
        "mia_reference_members",
        "mia_reference_values",
    ),
    "productions": ("productions", "production_assignments", "production_capacity"),
    "processing_state": ("publication_scope_status", "production_calculation_state"),
}
LEGACY = {name: table for table, names in FOLDED.items() for name in names}
OMITTED = {
    TRANSIENT_BASES,
    "mia_rejections",
    "mia_inspections",
    "ar_intervals",
    "zc_observations",
    "zc_production_links",
    "defect_catalog",
    "ar_status_catalog",
    "ar_type_catalog",
    "model_segment_catalog",
    "segment_catalog",
    "dar_profile_members",
    "dim_plant",
    "dim_date",
    "dim_machine",
    "dim_model",
    "dim_defect",
}


def industrial_id() -> str:
    return digest(["gold-industrial-v1", *INDUSTRIAL])


PACKED: dict[str, pa.Schema] = {}


def _register(name: str, fields: list[str], sources: tuple[str, ...]) -> None:
    packed = _typed(fields, sources)
    if name == BASES:
        packed = packed.append(pa.field(BASES_BLOCK, pa.string(), nullable=False))
    PACKED[name] = packed
    if name not in SCHEMAS:
        SCHEMAS[name] = packed
        KEYS[name] = ("base_id",)
        CONTRACTS[name] = Contract("result", "Industrial Gold row")


def _typed(fields: list[str], sources: tuple[str, ...]) -> pa.Schema:
    pieces = ["base_kind:S", "base_id:S"]
    seen = {"base_kind", "base_id"}
    for field in fields:
        if field in seen:
            continue
        seen.add(field)
        source = next(
            (SCHEMAS[table].field(field) for table in sources if field in SCHEMAS[table].names),
            None,
        )
        nullable = "?"
        kind = "S"
        if source is not None:
            kind = (
                "I"
                if pa.types.is_integer(source.type)
                else "F"
                if pa.types.is_floating(source.type)
                else "B"
                if pa.types.is_boolean(source.type)
                else "T"
                if pa.types.is_timestamp(source.type)
                else "D"
                if pa.types.is_date(source.type)
                else "S"
            )
        pieces.append(f"{field}:{kind}{nullable}")
    return schema(" ".join(pieces))


def _ensure() -> None:
    if "calculation_bases" in SCHEMAS:
        return
    for target, sources in FOLDED.items():
        fields: list[str] = []
        for source in sources:
            for field in SCHEMAS[source].names:
                if target == BASES and field in BASE_COLUMNS_OMITTED:
                    continue
                if field not in fields:
                    fields.append(field)
        _register(target, fields, sources)


_ensure()
LEGACY_TABLES = frozenset(CONTRACTS) - (frozenset(PACKED) - {"productions"})
_OLD_BASES_KINDS = (TRANSIENT_BASES, *FOLDED[BASES])
OLD_BASES_SCHEMA = _typed(
    list(dict.fromkeys(field for kind in _OLD_BASES_KINDS for field in SCHEMAS[kind].names)),
    _OLD_BASES_KINDS,
)


def _rows(tables, name):
    spilled = getattr(tables, "spilled", ())
    if name in spilled:
        return list(tables.store.iter_rows(name))
    return list(tables.get(name) or ())


def packed_schema(name: str):
    _ensure()
    return PACKED.get(name)


def base_block(instant: datetime) -> str:
    return instant.strftime("%Y-%m-%d-%H")


def component_key(kind, row):
    return row["id_resultado"], row["categoria"] if kind == "aql_score_details" else "ZC"


def component_values(rows):
    return {
        (row["id_resultado"], row["componente"]): tuple(row[field] for field in COMPONENT_VALUES)
        for row in rows
        if row["componente"] != "MIA" and row["componente"] != "DAR"
    }


def _pack(
    target: str, kind: str, row: dict, *, starts=None, parts=None, legacy_bases=False
) -> dict:
    physical = OLD_BASES_SCHEMA if target == BASES and legacy_bases else PACKED[target]
    packed: dict[str, object] = dict.fromkeys(physical.names)
    packed.update({key: value for key, value in row.items() if key in packed})
    packed["base_kind"] = kind
    packed["base_id"] = digest([kind, *(row.get(key) for key in KEYS.get(kind, ()))])
    if target == BASES and not legacy_bases:
        instant = row.get("inicio") or (starts or {}).get(row.get("id_resultado"))
        packed[BASES_BLOCK] = base_block(instant) if instant else "undated"
        if (
            parts
            and kind in DETAIL_COMPONENTS
            and parts.get(component_key(kind, row))
            == tuple(row.get(field) for field in COMPONENT_VALUES)
        ):
            packed.update(dict.fromkeys(COMPONENT_VALUES))
    return packed


def fold(tables, *, legacy_bases=False) -> dict:
    """Project one calculation onto the six persisted tables."""
    _ensure()
    productions = {row["id_produccion"]: row for row in _rows(tables, "productions")}
    scopes = {row.get("scope_id"): row for row in _rows(tables, "publication_scope_status")}
    scores = []
    for row in _rows(tables, "quality_scores"):
        production = productions.get(row.get("id_produccion"), {})
        scope = scopes.get(row.get("id_resultado"), {})
        scores.append(
            {
                **row,
                "linea": production.get("linea"),
                "id_maquina_fenix": production.get("id_maquina_fenix"),
                "codigo_modelo_botella": production.get("codigo_modelo_botella"),
                "estado": scope.get("estado") or row.get("estado"),
                "motivo": scope.get("reason_code") or row.get("motivo"),
                "revision": row.get("revision") or row["id_resultado"],
                "vigente": row.get("vigente") is not False,
                "basis_publication_id": None,
            }
        )
    stored = {"quality_scores": scores}
    starts = {row["id_resultado"]: row["inicio"] for row in scores}
    components = _rows(tables, "quality_score_components")
    parts = component_values(components)
    for target, sources in FOLDED.items():
        if target == BASES and legacy_bases:
            sources = _OLD_BASES_KINDS
        stored[target] = [
            _pack(target, source, row, starts=starts, parts=parts, legacy_bases=legacy_bases)
            for source in sources
            for row in (
                components if source == "quality_score_components" else _rows(tables, source)
            )
            if legacy_bases or keep_base(source, row)
        ]
    withdrawn = getattr(tables, "withdrawn_scores", ())
    if withdrawn:

        class _Folded(dict):
            withdrawn_scores: tuple[str, ...] = ()

        out = _Folded(stored)
        out.withdrawn_scores = withdrawn
        return out
    return stored


def keep_base(name, row):
    # A zero numerator neither enters a reference sample nor produces a MIA detail.
    return name != "mia_window_bases" or row["rechazos"] > 0


def legacy_rows(parent_rows: list[dict], name: str) -> list[dict]:
    """Read one retired table from the typed rows that replaced it."""
    fields = SCHEMAS[name].names
    return [
        {field: row.get(field) for field in fields}
        for row in parent_rows
        if row.get("base_kind") == name
    ]


def require_free(path: Path, minimum: int = FREE_BYTES) -> None:
    if shutil.disk_usage(path).free < minimum:
        raise IntegrityError("Free space would fall below 5 GiB")


def persisted_names(manifest: dict) -> set[str]:
    return {row["name"] for row in manifest.get("tables", [])}


def is_industrial(manifest: dict) -> bool:
    return (manifest.get("contract") or {}).get("id") == industrial_id() and persisted_names(
        manifest
    ) == set(INDUSTRIAL)


def readable(manifest: dict) -> set[str]:
    """Names a reader can ask for. Folded rows answer under their previous names."""
    names = persisted_names(manifest)
    if "calculation_bases" in names:
        names.update(LEGACY)
        if any(ref["name"] == BASES and ref["uri"] != BASES_URI for ref in manifest["tables"]):
            names.add(TRANSIENT_BASES)
    return names


def _manifest_uris(root: Path, publication_id: str | None) -> set[str]:
    if not isinstance(publication_id, str):
        return set()
    path = root / "publications" / f"{publication_id}.json"
    if not path.is_file():
        return set()
    try:
        manifest = read_json(path)
    except (OSError, ValueError, IntegrityError):
        return set()
    return {ref["uri"] for ref in manifest.get("tables", []) if ref.get("uri")}


def _protected_uris(root: Path, manifest: dict) -> set[str]:
    protected = {ref["uri"] for ref in manifest.get("tables", []) if ref.get("uri")}
    operations = root / "operations"
    if operations.is_dir():
        for path in sorted(operations.glob("*.json")):
            try:
                state = read_json(path)
            except (OSError, ValueError, IntegrityError):
                continue
            if state.get("state") == "ACKNOWLEDGED":
                continue
            protected.update(_manifest_uris(root, state.get("base_publication_id")))
            protected.update(_manifest_uris(root, state.get("source_publication_id")))
            for group in ("receipts", "completed_tables"):
                for ref in (state.get(group) or {}).values():
                    if isinstance(ref, dict) and ref.get("uri"):
                        protected.add(ref["uri"])
    readers = root / "readers"
    if readers.is_dir():
        for path in sorted(readers.glob("*.json")):
            try:
                pin = read_json(path)
            except (OSError, ValueError, IntegrityError):
                continue
            if isinstance(pin, dict):
                protected.update(_manifest_uris(root, pin.get("publication_id")))
    leases = root / "leases"
    if leases.is_dir():
        now = datetime.now(UTC)
        for path in sorted(leases.glob("*.json")):
            try:
                lease = read_json(path)
                expires = datetime.fromisoformat(lease["expires_at"])
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=UTC)
                active = expires > now
            except (OSError, ValueError, KeyError, TypeError, IntegrityError):
                active = True
            if active and isinstance(lease, dict):
                protected.update(_manifest_uris(root, lease.get("publication_id")))
    return protected


def _cleanup_retired(
    root: Path, retired_refs: list[dict], active_manifest: dict
) -> tuple[list[str], list[str]]:
    protected = _protected_uris(root, active_manifest)
    protected_paths = [within(root, uri).resolve() for uri in protected]
    removed: list[str] = []
    deferred: list[str] = []
    for ref in retired_refs:
        uri = ref.get("uri")
        name = ref.get("name", "")
        if not uri:
            continue
        path = within(root, uri).resolve()
        if uri in protected or any(
            target == path or path in target.parents for target in protected_paths
        ):
            deferred.append(name)
            continue
        if path.is_dir():
            shutil.rmtree(path)
            removed.append(name)
    return removed, deferred


def _verified_ref(root: Path, name: str, ref: dict | None, rel: str, operation_id: str) -> bool:
    if not isinstance(ref, dict):
        return False
    if ref.get("name") != name or ref.get("uri") != rel or ref.get("operation_id") != operation_id:
        return False
    from .publications import Snapshot

    try:
        Snapshot(root, {"tables": [ref]}).table(name)
    except (OSError, ValueError, KeyError, IntegrityError):
        return False
    return True


def _stream_quality_scores(current, batch_size: int) -> Iterator[pa.RecordBatch]:
    source_names = persisted_names(current.manifest)
    prod_meta: dict[str, tuple[Any, Any, Any]] = {}
    if "productions" in source_names:
        for batch in current.batches(
            "productions",
            columns=["id_produccion", "linea", "id_maquina_fenix", "codigo_modelo_botella"],
            batch_size=batch_size,
            max_rows=2**31,
            _physical=True,
        ):
            for row in batch.to_pylist():
                prod_meta[row["id_produccion"]] = (
                    row["linea"],
                    row["id_maquina_fenix"],
                    row["codigo_modelo_botella"],
                )
    scope_meta: dict[str, tuple[Any, Any]] = {}
    if "publication_scope_status" in source_names:
        for batch in current.batches(
            "publication_scope_status",
            columns=["scope_id", "source", "estado", "reason_code"],
            batch_size=batch_size,
            max_rows=2**31,
            _physical=True,
        ):
            for row in batch.to_pylist():
                if row["source"] == "quality_scores":
                    scope_meta[row["scope_id"]] = (row["estado"], row["reason_code"])
    dataset = (
        current.table("quality_scores").to_pyarrow_dataset()
        if "quality_scores" in source_names
        else None
    )
    target_schema = SCHEMAS["quality_scores"]

    def generate() -> Iterator[pa.RecordBatch]:
        if dataset is None:
            return
        scanner = dataset.scanner(batch_size=batch_size, use_threads=False)
        for batch in scanner.to_batches():
            enriched = []
            for row in batch.to_pylist():
                prod = prod_meta.get(row.get("id_produccion"), (None, None, None))
                scope = scope_meta.get(row["id_resultado"], (None, None))
                enriched.append(
                    check_row(
                        "quality_scores",
                        {
                            **row,
                            "linea": prod[0],
                            "id_maquina_fenix": prod[1],
                            "codigo_modelo_botella": prod[2],
                            "estado": scope[0] or row.get("estado"),
                            "motivo": scope[1] or row.get("motivo"),
                            "revision": row.get("revision") or row["id_resultado"],
                            "vigente": row.get("vigente") is not False,
                        },
                    )
                )
            if enriched:
                yield pa.RecordBatch.from_pylist(enriched, schema=target_schema)

    return generate()


def _stream_packed(current, target: str, batch_size: int) -> Iterator[pa.RecordBatch]:
    source_names = persisted_names(current.manifest)
    target_schema = PACKED[target]
    starts = _score_starts(current, batch_size) if target == BASES else None
    parts = _score_parts(current, batch_size) if target == BASES else None
    # Resolve Delta datasets before write_deltalake enters its Tokio runtime.
    datasets = [
        (source, current.table(source).to_pyarrow_dataset())
        for source in FOLDED[target]
        if source in source_names
    ]

    def generate() -> Iterator[pa.RecordBatch]:
        for source, dataset in datasets:
            scanner = dataset.scanner(batch_size=batch_size, use_threads=False)
            for batch in scanner.to_batches():
                packed = [
                    _pack(target, source, row, starts=starts, parts=parts)
                    for row in batch.to_pylist()
                    if keep_base(source, row)
                ]
                if packed:
                    yield pa.RecordBatch.from_pylist(packed, schema=target_schema)

    return generate()


def _score_starts(current, batch_size):
    if "quality_scores" not in persisted_names(current.manifest):
        return {}
    return {
        row["id_resultado"]: row["inicio"]
        for batch in current.batches(
            "quality_scores",
            columns=["id_resultado", "inicio"],
            batch_size=batch_size,
            max_rows=2**31,
        )
        for row in batch.to_pylist()
    }


def _score_parts(current, batch_size):
    names = readable(current.manifest)
    if "quality_score_components" not in names:
        return {}
    return component_values(
        row
        for batch in current.batches(
            "quality_score_components",
            columns=["id_resultado", "componente", *COMPONENT_VALUES],
            batch_size=batch_size,
            max_rows=2**31,
        )
        for row in batch.to_pylist()
    )


def _verify_equivalence(root: Path, current, completed: dict[str, dict], batch_size: int) -> int:
    score_fields = [
        "id_resultado",
        "total_penalty",
        "normalized_score",
        "evaluated_weight",
        "config_id",
        "formula_version",
        "reference_id",
        "basis_publication_id",
        "corte",
        "estado_interpretacion",
    ]
    source_names = persisted_names(current.manifest)
    before: dict[str, tuple[Any, ...]] = {}
    if "quality_scores" in source_names:
        source_schema = pa.schema(current.table("quality_scores").schema().to_arrow())
        read_cols = [
            *(name for name in score_fields if name in source_schema.names),
            *(["vigente"] if "vigente" in source_schema.names else []),
        ]
        for batch in current.batches(
            "quality_scores",
            columns=read_cols,
            batch_size=batch_size,
            max_rows=2**31,
            _physical=True,
        ):
            for row in batch.to_pylist():
                before[row["id_resultado"]] = (
                    row.get("vigente") is not False,
                    *(row.get(k) for k in score_fields[1:]),
                )

    after_ref = completed["quality_scores"]
    after_dt = DeltaTable(str(within(root, after_ref["uri"])), version=after_ref["delta_version"])
    after: dict[str, tuple[Any, ...]] = {}
    scanner = after_dt.to_pyarrow_dataset().scanner(
        columns=[*score_fields, "vigente"],
        batch_size=batch_size,
        use_threads=False,
    )
    for batch in scanner.to_batches():
        for row in batch.to_pylist():
            after[row["id_resultado"]] = (
                row["vigente"],
                *(row[k] for k in score_fields[1:]),
            )
    if before != after:
        raise IntegrityError("Migrated scores differ from the Delta source")

    for target, sources in FOLDED.items():
        expected: Counter[str] = Counter()
        for source in sources:
            if source not in source_names:
                continue
            key_col = KEYS[source][0]
            columns = [key_col, "rechazos"] if source == "mia_window_bases" else [key_col]
            for batch in current.batches(
                source,
                columns=columns,
                batch_size=batch_size,
                max_rows=2**31,
                _physical=True,
            ):
                if source == "mia_window_bases":
                    expected[source] += sum(value > 0 for value in batch["rechazos"].to_pylist())
                else:
                    expected[source] += batch.num_rows
        target_ref = completed[target]
        target_dt = DeltaTable(
            str(within(root, target_ref["uri"])), version=target_ref["delta_version"]
        )
        actual: Counter[str] = Counter()
        tscanner = target_dt.to_pyarrow_dataset().scanner(
            columns=["base_kind"],
            batch_size=batch_size,
            use_threads=False,
        )
        for batch in tscanner.to_batches():
            for kind in batch.column("base_kind").to_pylist():
                actual[kind] += 1
        if {k: v for k, v in expected.items() if v} != {k: v for k, v in actual.items() if v}:
            raise IntegrityError(f"Migrated row counts differ for {target}")
    return len(after)


def _sync_live_receipt(root: Path, previous_id: str, migrated_id: str) -> None:
    for path in (root / "lanes" / "live.json", root / "score-policy" / "effective.json"):
        if not path.is_file():
            continue
        try:
            receipt = read_json(path)
        except (OSError, ValueError, IntegrityError):
            continue
        if isinstance(receipt, dict) and receipt.get("publication_id") == previous_id:
            receipt["publication_id"] = migrated_id
            atomic_json(path, receipt)


def acknowledge_promoted_migration(root, path, journal):
    """Finish the durable handoff when the process stopped just after promotion."""
    from .publications import Snapshot, envelope

    identity = journal["operation_id"]
    if (
        not (root / "current.json").is_file()
        or not (root / "publications" / f"{identity}.json").is_file()
    ):
        return
    _, head = envelope(root)
    if not is_industrial(head):
        return
    snap = Snapshot.open(root, publication_id=identity, require_gold_contract=True, scoped=True)
    if (
        not is_industrial(snap.manifest)
        or snap.manifest.get("previous_publication_id") != journal["source_publication_id"]
        or {ref["name"]: ref for ref in snap.manifest["tables"]} != journal["completed_tables"]
    ):
        raise IntegrityError("Migrated snapshot does not match its journal")
    _sync_live_receipt(root, journal["source_publication_id"], identity)
    journal.update(state="ACKNOWLEDGED", migrated_publication_id=identity)
    atomic_json(path, journal)


def migrate(
    root: Path,
    *,
    batch_size: int = 4096,
    min_free_bytes: int = FREE_BYTES,
    cleanup: bool = True,
    failpoint: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Incrementally, resumably migrate a legacy Gold store in place onto the six Delta tables."""
    from .publications import RETENTION, Snapshot, envelope, promote, reference

    root = root.resolve(strict=True)
    require_free(root, min_free_bytes)
    current = Snapshot.open(root, require_gold_contract=True, scoped=True)
    if is_industrial(current.manifest):
        removed: list[str] = []
        deferred: list[str] = []
        if cleanup:
            operations = root / "operations"
            if operations.is_dir():
                for path in sorted(operations.glob("migrate-*.json")):
                    try:
                        record = read_json(path)
                    except (OSError, ValueError, IntegrityError):
                        continue
                    if (
                        record.get("kind") == "industrial-migration"
                        and record.get("state") == "ACKNOWLEDGED"
                        and record.get("retired_refs")
                    ):
                        done, later = _cleanup_retired(
                            root, record["retired_refs"], current.manifest
                        )
                        removed.extend(done)
                        deferred.extend(later)
                        if done or len(later) != len(record["retired_refs"]):
                            record["retired_refs"] = [
                                ref
                                for ref in record["retired_refs"]
                                if ref.get("name") in set(later)
                            ]
                            atomic_json(path, record)
        return {
            "status": "INDUSTRIAL",
            "publication_id": current.publication_id,
            "tables": list(INDUSTRIAL),
            "removed": removed,
            "deferred": deferred,
        }

    operations = root / "operations"
    if operations.is_dir():
        for path in sorted(operations.glob("*.json")):
            state = read_json(path)
            if state.get("state") != "ACKNOWLEDGED" and state.get("kind") != "industrial-migration":
                raise IntegrityError(
                    "Recover the pending operation before migrating to six Delta tables"
                )

    operation_id = digest(["gold-industrial-migrate-v1", current.publication_id, industrial_id()])
    journal_path = operations / f"migrate-{current.publication_id}.json"
    if journal_path.is_file():
        journal = read_json(journal_path)
        if (
            journal.get("source_publication_id") != current.publication_id
            or journal.get("operation_id") != operation_id
        ):
            raise IntegrityError("Conflicting migration journal for this publication")
    else:
        journal = {
            "kind": "industrial-migration",
            "operation_id": operation_id,
            "source_publication_id": current.publication_id,
            "base_publication_id": current.publication_id,
            "state": "IN_PROGRESS",
            "completed_tables": {},
            "retired_refs": [
                {"name": ref["name"], "uri": ref["uri"]}
                for ref in current.manifest["tables"]
                if ref.get("uri")
            ],
        }
        atomic_json(journal_path, journal)

    completed: dict[str, dict] = dict(journal.get("completed_tables") or {})
    resumed: list[str] = []
    writer_props = WriterProperties(compression="ZSTD")
    for name in INDUSTRIAL:
        rel = BASES_URI if name == BASES else f"{INDUSTRIAL_PREFIX}/{name}"
        if _verified_ref(root, name, completed.get(name), rel, operation_id):
            resumed.append(name)
            continue
        require_free(root, min_free_bytes)
        target = within(root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target_schema = SCHEMAS["quality_scores"] if name == "quality_scores" else PACKED[name]
        batches = (
            _stream_quality_scores(current, batch_size)
            if name == "quality_scores"
            else _stream_packed(current, name, batch_size)
        )
        properties = CommitProperties(
            custom_metadata={"gold_operation_id": operation_id},
            app_transactions=[Transaction(f"gold:{operation_id}:{name}", 1)],
        )
        reader = pa.RecordBatchReader.from_batches(target_schema, batches)
        write_deltalake(
            target,
            reader,
            mode="overwrite",
            schema_mode="overwrite",
            configuration=RETENTION,
            writer_properties=writer_props,
            partition_by=[BASES_BLOCK] if name == BASES else None,
            target_file_size=2 * 1024 * 1024 if name == BASES else 48 * 1024 * 1024,
            commit_properties=properties,
        )
        dt = DeltaTable(str(target))
        ref = reference(root, name, rel, dt.version(), operation_id)
        completed[name] = ref
        journal["completed_tables"] = completed
        atomic_json(journal_path, journal)
        if failpoint is not None:
            failpoint(f"migrate:{name}")

    score_count = _verify_equivalence(root, current, completed, batch_size)
    if failpoint is not None:
        failpoint("migrate:before_promote")

    with portalocker.Lock(root / "writer.lock", timeout=60):
        pointer, latest_manifest = envelope(root)
        if is_industrial(latest_manifest):
            return {
                "status": "INDUSTRIAL",
                "publication_id": pointer["publication_id"],
                "tables": list(INDUSTRIAL),
                "removed": [],
                "deferred": [],
            }
        if pointer["publication_id"] != current.publication_id:
            raise IntegrityError("Publication changed during industrial migration")
        promoted = promote(
            root,
            [completed[name] for name in INDUSTRIAL],
            environment=current.manifest["environment"],
            plant=current.manifest["plant"],
            input_id=current.manifest["input_publication_id"],
            operation_id=operation_id,
            generation=pointer["generation"] + 1,
            previous=current.publication_id,
            coverage=list(current.manifest.get("coverage") or []),
            dependencies=[],
            contract={"version": CONTRACT_VERSION, "id": industrial_id()},
        )
        _sync_live_receipt(root, current.publication_id, promoted["publication_id"])

    migrated = Snapshot.open(root, require_gold_contract=True, scoped=True)
    journal["state"] = "ACKNOWLEDGED"
    journal["migrated_publication_id"] = migrated.publication_id
    atomic_json(journal_path, journal)

    removed = []
    deferred = []
    if cleanup:
        removed, deferred = _cleanup_retired(root, journal["retired_refs"], migrated.manifest)
        journal["retired_refs"] = [
            ref for ref in journal["retired_refs"] if ref.get("name") in set(deferred)
        ]
        atomic_json(journal_path, journal)

    return {
        "status": "MIGRATED",
        "publication_id": migrated.publication_id,
        "source_publication_id": current.publication_id,
        "tables": list(INDUSTRIAL),
        "resumed": resumed,
        "removed": removed,
        "deferred": deferred,
        "scores": score_count,
    }
