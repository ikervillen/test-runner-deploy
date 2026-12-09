"""Typed, versioned reference projections. Unknown models never get a default profile."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

from openpyxl import load_workbook

from app.domain.text import canonical_severity

from .common import IntegrityError, digest, read_json
from .schemas import make_table


def _category_choices(path, *, first_row, severity_column):
    choices = defaultdict(set)
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        for row in book.worksheets[0].iter_rows(
            min_row=first_row,
            max_col=max(3, severity_column + 1),
            values_only=True,
        ):
            code, category = row[2], canonical_severity(row[severity_column])
            if code is None or isinstance(code, bool) or category is None:
                continue
            try:
                number = int(code)
            except (TypeError, ValueError, OverflowError):
                continue
            if isinstance(code, float) and number != code:
                continue
            choices[str(number)].add(category)
    finally:
        book.close()
    return choices


def categories(mdl: Path, severity: Path) -> dict[str, str | None]:
    """The new Fenix code is the key. Use MDL first; conflicting MDL rows stay unresolved."""
    primary = _category_choices(mdl, first_row=4, severity_column=1)
    fallback = _category_choices(severity, first_row=3, severity_column=10)
    return {
        code: next(iter(values)) if len(values) == 1 else None
        for code in sorted(primary.keys() | fallback.keys())
        if (values := primary.get(code) or fallback[code])
    }


VERSIONED_AR_SEVERITY = (
    Path(__file__).resolve().parents[3] / "config" / "ar_severity_overrides.json"
)


VERSIONED_AR_CATALOG = VERSIONED_AR_SEVERITY.with_name("ar_severity_catalog.json")


def load_independent_bundle(path: Path, *, audit: bool = False) -> dict:
    """Apply approved MDL decisions to the site's baseline on each Gold start."""
    bundle = read_json(path)
    approved = read_json(VERSIONED_AR_SEVERITY)
    if (
        approved.get("schema_id") != "quality-ar-severity-overrides-v1"
        or not isinstance(approved.get("source"), str)
        or not approved["source"]
        or not isinstance(approved.get("defect_categories"), dict)
    ):
        raise IntegrityError("Invalid versioned AR severity decisions")
    categories = approved["defect_categories"]
    if any(
        not code.isascii()
        or not code.isdigit()
        or not isinstance(value, str)
        or canonical_severity(value) != value
        for code, value in categories.items()
    ):
        raise IntegrityError("Invalid Fenix code or category in versioned AR severity decisions")
    generated = read_json(VERSIONED_AR_CATALOG)
    if generated.get("schema_id") != "quality-ar-severity-catalog-v1":
        raise IntegrityError("Invalid generated MDL severity catalog")
    resolved = generated["defect_categories"]
    if (
        not isinstance(resolved, dict)
        or not resolved
        or any(
            not code.isascii()
            or not code.isdigit()
            or (value is not None and canonical_severity(value) != value)
            for code, value in resolved.items()
        )
    ):
        raise IntegrityError("Invalid code or classification in the MDL severity catalog")
    baseline = bundle["defect_categories"]
    effective = {**baseline, **resolved, **categories}
    if audit:
        print(
            {
                "mounted_catalog": str(path),
                "mounted_categories": len(baseline),
                "effective_categories": len(effective),
                "classified": sum(v is not None for v in effective.values()),
                "changed": sum(baseline.get(k) != v for k, v in effective.items()),
                "changed_codes": [k for k in sorted(effective) if baseline.get(k) != effective[k]],
                "sources": generated["sources"],
                "remaining_without_category": sorted(k for k, v in effective.items() if v is None),
            }
        )
    return {**bundle, "defect_categories": effective}


MIA_DEFECT_FAMILY = "SIP_MP9_DEFECTO_MIA"
# LISTA_DEFECTOS reports MIA observations in zona fría (Fenix catalog ZONA=1).
MIA_COLD_ZONE = 1


def build(
    snapshot, bundle: dict, *, mia_source: tuple[str, list[dict]] | None = None
) -> tuple[dict[str, list[dict]], list[dict]]:
    """Bundle is a controlled, hash-versioned configuration, not guessed labels."""
    allowed = {
        "schema_id",
        "defect_categories",
        "mia_labels",
        "profiles",
        "model_segments",
        "zone_rules",
    }
    if (
        set(bundle) - {"segment_catalog"} != allowed
        or bundle["schema_id"] != "quality-catalog-bundle-v1"
    ):
        raise IntegrityError("Unsupported or incomplete reference catalog bundle")
    version = digest(bundle)
    common = {"catalog_version": version, "referencia_evidencia": f"catalog-bundle:{version}"}
    tables, pending = {}, []
    tables["segment_catalog"] = [
        {"catalog_version": version, **r} for r in bundle.get("segment_catalog", [])
    ]
    segment_ids = {r["segmento_calidad"] for r in tables["segment_catalog"]}
    defects = []
    for r in snapshot.rows("SIP_DEFECTO"):
        code = str(r["codigo_aviso_rechazo"])
        category = bundle["defect_categories"].get(code)
        defects.append(
            {
                **common,
                "espacio_codigo": "fenix_ar",
                "codigo": code,
                "id_fenix": r["id_defecto_fenix"],
                "descripcion": r["descripcion"],
                "descripcion_corta": r["descripcion_corta"],
                "categoria": category,
            }
        )
    mia_defects: Iterable[tuple[str, int | None, str, str]]
    if mia_source is None:
        # Replaying evidence from before the catalog was ingested must be deterministic.
        mia_defects = (
            (code, None, label, common["referencia_evidencia"])
            for code, label in bundle["mia_labels"].items()
        )
    else:
        source, rows = mia_source
        cold = {
            str(row["codigo_defecto"]): (row["id_defecto_fenix"], row["descripcion"])
            for row in rows
            if row["codigo_zona"] == MIA_COLD_ZONE
        }
        # Live merges catalog rows by key. Clear unconfirmed legacy labels explicitly.
        mia_defects = (
            (code, *cold.get(code, (None, "")), source)
            for code in sorted(cold.keys() | bundle["mia_labels"].keys())
        )
    for code, identifier, label, evidence in mia_defects:
        defects.append(
            {
                **common,
                "espacio_codigo": "fenix_mia",
                "codigo": code,
                "id_fenix": identifier,
                "descripcion": label,
                "descripcion_corta": None,
                "categoria": None,
                "referencia_evidencia": evidence,
            }
        )
    tables["defect_catalog"] = defects
    tables["ar_status_catalog"] = [{**common, **r} for r in snapshot.rows("SIP_DEFECTO_STATUS")]
    tables["ar_type_catalog"] = []
    for r in snapshot.rows("SIP_DEFECTO_AR"):
        zone = bundle["zone_rules"].get(str(r["codigo_tipo_ar"]))
        tables["ar_type_catalog"].append(
            {
                **common,
                **r,
                "zona_interpretada": zone,
                "regla_zona": "approved-type-zone-v1" if zone else None,
            }
        )
    members = []
    profiles = set()
    for profile in bundle["profiles"]:
        if profile["id"] in profiles:
            raise IntegrityError("Duplicate profile ID")
        profiles.add(profile["id"])
        for group in profile["groups"]:
            for code in group["normalized_codes"]:
                members.append(
                    {
                        **common,
                        "profile_id": profile["id"],
                        "segmento_calidad": profile["segment_id"],
                        "grupo_id": group["id"],
                        "grupo_label": group["label"],
                        "espacio_codigo": "fenix_ar",
                        "codigo": str(code),
                        "aplicabilidad_cierre": group.get("closure_condition"),
                    }
                )
    tables["dar_profile_members"] = members
    tables["model_segment_catalog"] = []
    for r in bundle["model_segments"]:
        if "segment_catalog" in bundle and r["segmento_calidad"] not in segment_ids:
            raise IntegrityError("Model mapping uses an unknown segment")
        if r.get("estado_dar") == "PENDING" and r["profile_id"] is not None:
            raise IntegrityError("Pending DAR must not reference a configured profile")
        if (
            r["estado_correspondencia"] == "CONFIRMED"
            and r.get("estado_dar") != "PENDING"
            and r["profile_id"] not in profiles
        ):
            raise IntegrityError("Confirmed model mapping uses an unknown DAR profile")
        matching = [m for m in members if m["profile_id"] == r["profile_id"]]
        if any(m["segmento_calidad"] != r["segmento_calidad"] for m in matching):
            raise IntegrityError("Model segment and DAR profile disagree")
        tables["model_segment_catalog"].append({**common, **r})
        if r.get("estado_dar") in {"PENDING", "PROVISIONAL"}:
            pending.append(
                {
                    "source": "dar_profile_definition",
                    "estado": "WAITING_DEPENDENCY",
                    "reason_code": "DAR_SPECIFIC_DEFINITION_PENDING",
                }
            )
    if not bundle["model_segments"]:
        pending.append(
            {
                "source": "model_segment_catalog",
                "estado": "WAITING_DEPENDENCY",
                "reason_code": "P01_QUALITY_MAPPING_PENDING",
            }
        )
    for name, rows in tables.items():
        make_table(name, rows)
    return tables, pending


def prepare_bundle(
    reference_root: Path,
    profiles_path: Path,
    *,
    model_segments: list[dict],
    zone_rules: dict[str, str],
    mia_labels: dict[str, str],
) -> dict:
    return {
        "schema_id": "quality-catalog-bundle-v1",
        "defect_categories": categories(
            reference_root / "Programación defectos MDL_enviado V01.xlsx",
            reference_root / "Tabla defectos con criticidades.xlsx",
        ),
        "mia_labels": mia_labels,
        "profiles": read_json(profiles_path)["profiles"],
        "model_segments": model_segments,
        "zone_rules": zone_rules,
    }
