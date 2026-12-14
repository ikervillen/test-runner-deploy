"""Six Delta tables. Intermediate facts stay in memory for the cycle that needs them."""

from __future__ import annotations

import shutil
from pathlib import Path

from .common import IntegrityError, digest
from .contracts import CONTRACTS, Contract
from .schemas import KEYS, SCHEMAS, schema

INDUSTRIAL = (
    "quality_scores",
    "score_components",
    "calculation_bases",
    "mia_references",
    "productions",
    "processing_state",
)
FREE_BYTES = 5 * 1024**3
FOLDED = {
    "score_components": ("quality_score_components",),
    "calculation_bases": (
        "inspection_bases",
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


PACKED: dict = {}


def _register(name: str, fields: list[str], sources: tuple[str, ...]) -> None:
    packed = _typed(fields, sources)
    PACKED[name] = packed
    if name not in SCHEMAS:
        SCHEMAS[name] = packed
        KEYS[name] = ("base_id",)
        CONTRACTS[name] = Contract("result", "Industrial Gold row")


def _typed(fields: list[str], sources: tuple[str, ...]):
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
            import pyarrow as pa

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
                if field not in fields:
                    fields.append(field)
        _register(target, fields, sources)


_ensure()


def _rows(tables, name):
    spilled = getattr(tables, "spilled", ())
    if name in spilled:
        return list(tables.store.iter_rows(name))
    return list(tables.get(name) or ())


def packed_schema(name: str):
    _ensure()
    return PACKED.get(name)


def _pack(target: str, kind: str, row: dict) -> dict:
    packed: dict[str, object] = {field: None for field in PACKED[target].names}
    packed.update({key: value for key, value in row.items() if key in packed})
    packed["base_kind"] = kind
    packed["base_id"] = digest([kind, *(row.get(key) for key in KEYS.get(kind, ()))])
    return packed


def fold(tables) -> dict:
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
    for target, sources in FOLDED.items():
        stored[target] = [
            _pack(target, source, row) for source in sources for row in _rows(tables, source)
        ]
    withdrawn = getattr(tables, "withdrawn_scores", ())
    if withdrawn:

        class _Folded(dict):
            withdrawn_scores: tuple[str, ...] = ()

        out = _Folded(stored)
        out.withdrawn_scores = withdrawn
        return out
    return stored


def legacy_rows(parent_rows: list[dict], name: str) -> list[dict]:
    """Read one retired table from the typed rows that replaced it."""
    fields = SCHEMAS[name].names
    return [
        {field: row.get(field) for field in fields}
        for row in parent_rows
        if row.get("base_kind") == name
    ]


def require_free(path: Path) -> None:
    if shutil.disk_usage(path).free < FREE_BYTES:
        raise IntegrityError("Free space would fall below 5 GiB")


def persisted_names(manifest: dict) -> set[str]:
    return {row["name"] for row in manifest.get("tables", [])}


def readable(manifest: dict) -> set[str]:
    """Names a reader can ask for. Folded rows answer under their previous names."""
    names = persisted_names(manifest)
    if "calculation_bases" in names:
        names.update(LEGACY)
    return names


def migrate(root: Path) -> dict:
    """Rewrite one Gold directory onto the six tables, then delete the retired ones."""
    from .publications import Publisher, Snapshot

    root = root.resolve(strict=True)
    require_free(root)
    current = Snapshot.open(root, require_gold_contract=False, scoped=True)
    if persisted_names(current.manifest) == set(INDUSTRIAL):
        return {"status": "INDUSTRIAL", "tables": list(INDUSTRIAL)}
    loaded = {
        ref["name"]: current.rows(ref["name"], max_rows=2**31) for ref in current.manifest["tables"]
    }
    stored = fold(loaded)
    before = {
        row["id_resultado"]: row.get("total_penalty")
        for row in loaded.get("quality_scores", [])
        if row.get("vigente") is not False
    }
    destination = root.with_name(root.name + ".six")
    destination.mkdir(exist_ok=True)
    require_free(destination)
    Publisher(
        destination,
        environment=current.manifest["environment"],
        plant=current.manifest["plant"],
    ).publish(
        current,
        stored,
        config_id=current.manifest.get("config_id") or "industrial-migration",
        cutoff=current.manifest.get("created_at") or "2026-11-24T10:20:00",
        coverage=list(current.manifest.get("coverage") or []),
    )
    migrated = Snapshot.open(destination, require_gold_contract=True, scoped=True)
    after = {
        row["id_resultado"]: row.get("total_penalty")
        for row in migrated.rows("quality_scores", max_rows=2**31)
        if row.get("vigente") is not False
    }
    if before != after:
        raise IntegrityError("Migrated scores differ from the Delta source")
    require_free(root)
    removed = []
    for ref in current.manifest["tables"]:
        if ref["name"] in INDUSTRIAL:
            continue
        path = root / ref["uri"]
        if path.is_dir():
            shutil.rmtree(path)
            removed.append(ref["name"])
    return {
        "status": "MIGRATED",
        "tables": list(INDUSTRIAL),
        "removed": removed,
        "scores": len(after),
        "output": str(destination),
    }
