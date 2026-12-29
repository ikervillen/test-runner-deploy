"""One score from complete compatible bases, using the legacy scalar formula module."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import isfinite

from app.domain.score_config import SEVERITIES, validate_score_config
from app.domain.score_math import (
    _aql_band_score,
    _dar_score,
    _mia_absolute_rate_factor,
    _ScoreConfig,
    _sigma_score,
    _status,
    _zero_aql_score,
)

from .common import IntegrityError
from .metrics import Window
from .mia_statistics import ready_reference


@dataclass(frozen=True)
class ScoreResult:
    tables: dict[str, list[dict]]
    pending: tuple[str, ...]
    not_applicable: tuple[str, ...] = ()


def validate_config(raw: dict) -> None:
    validate_score_config(raw)

    def numbers(value):
        if isinstance(value, dict):
            for item in value.values():
                numbers(item)
        elif isinstance(value, list):
            for item in value:
                numbers(item)
        elif isinstance(value, float) and not isfinite(value):
            raise IntegrityError("Configuration contains non-finite numbers")

    numbers(raw)
    for component in ("mia", "aql", "dar", "zc"):
        if not raw[component].get("enabled", True):
            raise IntegrityError("Official Gold publication requires every agreed score family")


LIVE_PARTIAL_MIA_FORMULA = "live-score-mia-pending-v1"
PARTIAL_FORMULA_PREFIX = "shared-score-partial-v2:"
APPLICABLE_FORMULA_PREFIX = "shared-score-math-v1-applicable:"
SCORE_COMPONENTS = frozenset(("MIA", *SEVERITIES, "DAR", "ZC"))
SCORE_RULE = "calculated-terms-v1"


def has_official_total(formula: str | None) -> bool:
    return not (
        formula == LIVE_PARTIAL_MIA_FORMULA or (formula or "").startswith(PARTIAL_FORMULA_PREFIX)
    )


def terms_complete(components, reasons) -> bool:
    """Every applicable term is calculated and no defect was omitted for its reference."""
    reasons = set(reasons)
    required = set(SCORE_COMPONENTS)
    if "MIA_NOT_APPLICABLE" in reasons:
        required.discard("MIA")
    if "ZC_NOT_APPLICABLE" in reasons:
        required.discard("ZC")
    if "AR_NOT_APPLICABLE" in reasons:
        required.difference_update((*SEVERITIES, "DAR"))
    return required <= set(components) and not any(
        reason.startswith("MIA_REFERENCE_PENDING") for reason in reasons
    )


def published_terms_complete(formula: str | None, reasons) -> bool:
    """A published partial score that already holds every term under the current rule."""
    if formula is None or not formula.startswith(PARTIAL_FORMULA_PREFIX):
        return False
    return terms_complete(formula.removeprefix(PARTIAL_FORMULA_PREFIX).split(","), reasons)


def paired_mia(mia, rejections, window):
    """A provisional numerator must have an accepted denominator for each sample."""
    if not mia["rates"] or mia["exposure"]["inspeccionadas"] <= 0:
        return False
    fields = ("linea", "ramal", "periodo_inicio", "periodo_fin")
    paired = {
        tuple(row[k] for k in fields)
        for row in mia["inspection_bases"]
        if row["inspeccionadas"] > 0
    }
    return all(
        tuple(row[k] for k in fields) in paired
        for row in rejections
        if row["id_produccion"] == window.production_id
        and row["rechazos"] > 0
        and window.includes_sample(row)
    )


def paired_defect_keys(mia, rejections, window):
    """Defects with at least one rejection whose own sample has a denominator.

    Another paired observation of the same defect does not admit a rejection
    from a different line, branch or period.
    """
    if mia["exposure"]["inspeccionadas"] <= 0:
        return set()
    fields = ("linea", "ramal", "periodo_inicio", "periodo_fin")
    paired = {
        tuple(row[k] for k in fields)
        for row in mia["inspection_bases"]
        if row["inspeccionadas"] > 0
    }
    return {
        (row["espacio_defecto"], row["codigo_defecto"])
        for row in rejections
        if row["id_produccion"] == window.production_id
        and row["rechazos"] > 0
        and window.includes_sample(row)
        and tuple(row[k] for k in fields) in paired
    }


def without_ar(score, components):
    """Retain confirmed components when only the AR result has lost accreditation."""
    components = [r for r in components if r["componente"] in {"MIA", "ZC"}]
    if not components:
        return None, components
    names = sorted(r["componente"] for r in components)
    total = round(sum(r["contribucion"] for r in components), 4)
    weight = round(sum(r["peso"] for r in components), 4)
    return {
        **score,
        "formula_version": PARTIAL_FORMULA_PREFIX + ",".join(names),
        "reference_id": score["reference_id"] if "MIA" in names else None,
        "total_penalty": total,
        "normalized_score": round(total / weight, 4) if weight else 0.0,
        "evaluated_weight": weight,
        "estado_interpretacion": "partial",
    }, components


def calculate(
    window: Window,
    *,
    mia: dict,
    ar: dict | None,
    zc: list[dict],
    reference: dict,
    config: dict,
    config_id: str,
    profile_confirmed: bool,
    coverage_ready: bool,
    calculation_time: datetime,
    line: str | None = None,
    ar_pending_reason: str = "ASSIGNED_CAPACITY_PENDING",
    configuration_status: str = "CONFIRMED",
    live_mia: bool = False,
    mia_coverage_ready: bool = True,
    component_coverage: dict[str, str] | None = None,
    provisional_mia: bool = False,
    retry_inputs=None,
    previous_score=None,
    previous_components=(),
) -> ScoreResult:
    """Evaluate credited components; partial rows carry an explicit membership and status."""
    validate_config(config)
    independent = component_coverage is not None
    blockers = dict(component_coverage or {})
    not_applicable = tuple(
        sorted(code for code in blockers.values() if code.endswith("_NOT_APPLICABLE"))
    )
    incomplete = []
    ar_provisional = blockers.get("AR") == "AR_SOURCE_COVERAGE_PENDING"
    if ar_provisional:
        incomplete.append(blockers.pop("AR"))
    if (
        blockers.get("ZC") == "ZC_SOURCE_COVERAGE_PENDING"
        and zc
        and all(row["teoricos"] > 0 for row in zc)
    ):
        incomplete.append(blockers.pop("ZC"))
    if provisional_mia and blockers.get("MIA") == "MIA_SOURCE_COVERAGE_PENDING":
        incomplete.append(blockers.pop("MIA"))
    ar_components = ar.get("pending_by_component", {}) if independent and ar else {}
    ar_pending = [blockers["AR"]] if "AR" in blockers else []
    dar_pending, zc_pending = [], [blockers["ZC"]] if "ZC" in blockers else []
    if not profile_confirmed:
        dar_pending.append("MODEL_SEGMENT_DAR_PROFILE_PENDING")
    if "AR_NOT_APPLICABLE" not in ar_pending and (
        ar is None or ar["exposure"]["tiempo_disponible_us"] <= 0
    ):
        ar_pending.append(ar_pending_reason)
    if "ZC_NOT_APPLICABLE" not in zc_pending and (not zc or sum(r["teoricos"] for r in zc) <= 0):
        zc_pending.append("ZC_THEORETICAL_BASE_MISSING")
    stats = {(r["espacio_defecto"], r["codigo_defecto"]): r for r in reference["values"]}
    mia_pending = [blockers["MIA"]] if "MIA" in blockers else []
    if "MIA_NOT_APPLICABLE" not in mia_pending and mia["exposure"]["inspeccionadas"] <= 0:
        mia_pending.append("LISTA_RECH_BASE_MISSING")
    if not independent and not mia_coverage_ready:
        mia_pending.append("MIA_SOURCE_COVERAGE_PENDING")
    mia_blocked = (
        "MIA_NOT_APPLICABLE" in mia_pending
        or "LISTA_RECH_BASE_MISSING" in mia_pending
        or "MIA" in blockers
        or "MIA_SOURCE_COVERAGE_PENDING" in mia_pending
    )
    known = []
    if not mia_blocked:
        for rate in mia["rates"]:
            stat = ready_reference(stats, rate["espacio_defecto"], rate["codigo_defecto"])
            if stat is None or rate["percent"] is None:
                mia_pending.append(f"MIA_REFERENCE_PENDING:{rate['codigo_defecto']}")
            else:
                known.append((rate, stat))
    pending = ar_pending + dar_pending + zc_pending + list(ar_components.values())
    # Independent windows already carry their own per-family certificates.
    if not independent and not coverage_ready:
        pending.append("SOURCE_COVERAGE_PENDING")
    reasons = tuple(sorted(set(pending + mia_pending + incomplete) - set(not_applicable)))
    if not independent and (pending or (mia_pending and not live_mia)):
        return ScoreResult({}, reasons)
    # A missing reference omits that defect. It does not discard defects that already have one.
    evaluate_mia = not mia_blocked and (bool(known) or not mia["rates"])
    score_config = _ScoreConfig(int(config["version"]), config)
    identity = window.identity
    tables: dict[str, list[dict]] = {
        name: []
        for name in (
            "quality_scores",
            "quality_score_components",
            "mia_score_details",
            "aql_score_details",
            "dar_score_details",
            "zc_score_details",
        )
    }

    def component(name, score, weight, basis):
        tables["quality_score_components"].append(
            {
                "id_resultado": identity,
                "componente": name,
                "score": round(score, 4),
                "peso": weight,
                "contribucion": round(score * weight, 4),
                "basis_reference": basis,
            }
        )

    # Only reuse an original component after today's coverage and mathematical
    # checks, with the same configuration, exact cut and unrounded operands.
    prior = retry_inputs or {}
    parts: dict[str, dict] = {}
    if (
        independent
        and prior
        and previous_score
        and previous_score["config_id"] == config_id
        and previous_score["id_resultado"] == identity
        and all(previous_score.get(k) == v for k, v in window.key.items())
    ):
        parts = {r["componente"]: r for r in previous_components if r["id_resultado"] == identity}
        # A visible contribution can itself be provisional. Recalculate those
        # families even if the late confirmation leaves the numbers unchanged.
        previous_reasons = set((previous_score.get("motivo") or "").split(";"))
        for name in tuple(parts):
            family = name if name in {"ZC", "MIA"} else "AR"
            if f"{family}_SOURCE_COVERAGE_PENDING" in previous_reasons:
                del parts[name]

    def retain(name, table, details):
        part = parts[name]
        tables["quality_score_components"].append(part)
        for row in details:
            if name not in ("MIA", "DAR"):
                # Industrial detail rows share the component's persisted values.
                row = {**row, **{k: part[k] for k in ("score", "peso", "contribucion")}}
            tables[table].append(row)

    mia_weight = float(config["weights"]["mia_defect"])
    old_mia = prior.get("mia_score_details", ())
    reuse_mia = (
        evaluate_mia
        and not mia_pending
        and "MIA" in parts
        and parts["MIA"]["basis_reference"] == mia["exposure"]["inspected_basis_id"]
        and reference["sets"]
        and previous_score["reference_id"] == reference["sets"][0]["reference_id"]
        and sorted(
            (r["espacio_defecto"], r["codigo_defecto"], r["rechazos"], r["inspeccionadas"])
            for r in old_mia
        )
        == sorted(
            (r["espacio_defecto"], r["codigo_defecto"], r["rechazos"], r["inspeccionadas"])
            for r, _ in known
        )
    )
    for rate, stat in known if evaluate_mia and not reuse_mia else ():
        mean, sigma = stat["media_percent"], stat["sigma_percent"]
        z = (rate["percent"] - mean) / sigma if sigma > 0 else None
        value = (
            _sigma_score(z, score_config)
            if z is not None
            else float(config["mia"]["zero_sigma_policy"]["fixed_score"])
            if rate["percent"] > mean
            else 0.0
        )
        value *= _mia_absolute_rate_factor(rate["percent"], score_config)
        tables["mia_score_details"].append(
            {
                "id_resultado": identity,
                "espacio_defecto": rate["espacio_defecto"],
                "codigo_defecto": rate["codigo_defecto"],
                "rechazos": rate["rechazos"],
                "inspeccionadas": rate["inspeccionadas"],
                "current_percent": round(rate["percent"], 4),
                "historical_mean_percent": round(mean, 4),
                "historical_sigma_percent": round(sigma, 4),
                "z_score": round(z, 4) if z is not None else None,
                "score": round(value, 4),
                "peso": mia_weight,
                "contribucion": round(value * mia_weight, 4),
                "muestras": stat["muestras"],
            }
        )
    if reuse_mia:
        retain("MIA", "mia_score_details", old_mia)
    elif evaluate_mia:
        mia_total = sum(r["contribucion"] for r in tables["mia_score_details"])
        weight = mia_weight * len(tables["mia_score_details"])
        # Empty observed defect set has no per-defect evaluated weight, as in legacy.
        component(
            "MIA", mia_total / max(weight, 1.0), weight, mia["exposure"]["inspected_basis_id"]
        )
        tables["quality_score_components"][-1]["contribucion"] = round(mia_total, 4)
    if ar is not None and not ar_pending:
        available = ar["exposure"]["tiempo_disponible_us"]
        by = {(r["ambito"], r["codigo_ambito"]): r for r in ar["amounts"]}
        same_capacity = prior.get("ar_window_exposures", ())
        reuse_ar = (
            not ar_provisional
            and len(same_capacity) == 1
            and same_capacity[0]["capacity_basis_id"] == ar["exposure"]["capacity_basis_id"]
            and same_capacity[0]["tiempo_disponible_us"] == available
        )
        old_by = {(r["ambito"], r["codigo_ambito"]): r for r in prior.get("ar_window_bases", ())}
        for category in SEVERITIES:
            if category in ar_components:
                continue
            affected = by.get(("CATEGORY", category), {}).get("tiempo_afectado_us", 0)
            if ar_provisional and affected <= 0:
                continue
            old_detail = [
                r for r in prior.get("aql_score_details", ()) if r["categoria"] == category
            ]
            if (
                reuse_ar
                and category in parts
                and len(old_detail) == 1
                and parts[category]["basis_reference"] == ar["exposure"]["capacity_basis_id"]
                and old_by.get(("CATEGORY", category), {}).get("tiempo_afectado_us", 0) == affected
                and old_detail[0]["top_defect_code"] == ar.get("top_defects", {}).get(category)
            ):
                retain(category, "aql_score_details", old_detail)
                continue
            exposure = affected / available * 100
            limit = float(config["aql"]["category_limits_percent"][category])
            if limit <= 0:
                value, ratio = _zero_aql_score(exposure, config["aql"]), None
            else:
                ratio = exposure / limit
                value = _aql_band_score(ratio)
            weight = float(config["weights"]["categories"][category])
            component(category, value, weight, ar["exposure"]["capacity_basis_id"])
            tables["aql_score_details"].append(
                {
                    "id_resultado": identity,
                    "categoria": category,
                    "affected_cavity_minutes": round(affected / 60_000_000, 4),
                    "total_cavity_minutes": round(available / 60_000_000, 4),
                    "exposure_percent": round(exposure, 4),
                    "aql_percent": limit,
                    "ratio": round(ratio, 4) if ratio is not None else None,
                    "score": round(value, 4),
                    "peso": weight,
                    "contribucion": round(value * weight, 4),
                    "top_defect_code": ar.get("top_defects", {}).get(category),
                }
            )
        dar_amount = by.get(("DAR_TOTAL", "DAR"), {}).get("tiempo_afectado_us", 0)
        if (
            not dar_pending
            and "DAR" not in ar_components
            and (not ar_provisional or dar_amount > 0)
        ):

            def dar_bases(rows):
                return {
                    k: (r["tiempo_afectado_us"], r["eventos"])
                    for k, r in rows.items()
                    if k[0] in ("DAR_GROUP", "DAR_TOTAL")
                }

            old_dar = prior.get("dar_score_details", ())
            if (
                reuse_ar
                and "DAR" in parts
                and parts["DAR"]["basis_reference"] == ar["exposure"]["capacity_basis_id"]
                and dar_bases(old_by) == dar_bases(by)
                and {r["grupo_id"] for r in old_dar}
                == {code for kind, code in by if kind == "DAR_GROUP"}
            ):
                retain("DAR", "dar_score_details", old_dar)
            else:
                dar_value = _dar_score(dar_amount / available * 100, config["dar"])
                component(
                    "DAR",
                    dar_value,
                    float(config["weights"]["dar"]),
                    ar["exposure"]["capacity_basis_id"],
                )
                for r in ar["amounts"]:
                    if r["ambito"] != "DAR_GROUP":
                        continue
                    affected = r["tiempo_afectado_us"]
                    exposure = affected / available * 100
                    tables["dar_score_details"].append(
                        {
                            "id_resultado": identity,
                            "grupo_id": r["codigo_ambito"],
                            "eventos": r["eventos"],
                            "affected_minutes": round(affected / 60_000_000, 4),
                            "share_percent": round(100 * affected / dar_amount, 4)
                            if dar_amount
                            else 0.0,
                            "exposure_percent": round(exposure, 4),
                            "score": round(_dar_score(exposure, config["dar"]), 4),
                            "threshold_rule_id": config_id,
                        }
                    )
    targets = config["zc"]["target_percent"]
    target = float(targets.get("by_line", {}).get(line, targets["default"]))
    old_zc = prior.get("zc_score_details", ())
    old_base = prior.get("zc_window_bases", ())
    if (
        not zc_pending
        and "ZC" in parts
        and len(old_zc) == len(old_base) == len(zc) == 1
        and old_zc[0]["target_percent"] == target
        and old_zc[0]["muestras"] == zc[0]["muestras"]
        and all(
            old_base[0][key] == zc[0][key]
            for key in ("id_base_zc", "rueda", "teoricos", "muestras")
        )
    ):
        retain("ZC", "zc_score_details", old_zc)
    elif not zc_pending:
        actual = sum(r["rueda"] for r in zc) / sum(r["teoricos"] for r in zc) * 100
        value = min(10.0, max(0.0, target - actual) / float(config["zc"]["penalty_divisor_points"]))
        weight = float(config["weights"]["zc"])
        component("ZC", value, weight, zc[0]["id_base_zc"])
        tables["zc_score_details"].append(
            {
                "id_resultado": identity,
                "target_percent": target,
                "actual_percent": round(actual, 4),
                "loss_points": round(max(0.0, target - actual), 4),
                "score": round(value, 4),
                "peso": weight,
                "contribucion": round(value * weight, 4),
                "muestras": sum(r["muestras"] for r in zc),
                "basis_reference": zc[0]["id_base_zc"],
            }
        )
    total = round(sum(r["contribucion"] for r in tables["quality_score_components"]), 4)
    weight = round(sum(r["peso"] for r in tables["quality_score_components"]), 4)
    if not tables["quality_score_components"]:
        return ScoreResult({}, reasons or ("NO_EVALUABLE_WEIGHT",), not_applicable)
    if weight <= 0 and not (independent and reasons):
        return ScoreResult({}, ("NO_EVALUABLE_WEIGHT",))
    calculated = {row["componente"] for row in tables["quality_score_components"]}
    partial = independent and not terms_complete(calculated, (*reasons, *not_applicable))
    if independent and not partial:
        reasons = ()
    formula = "shared-score-math-v1" if evaluate_mia else LIVE_PARTIAL_MIA_FORMULA
    if independent:
        members = ",".join(sorted(calculated))
        formula = (
            PARTIAL_FORMULA_PREFIX + members
            if partial
            else APPLICABLE_FORMULA_PREFIX + members
            if not_applicable
            else "shared-score-math-v1"
        )
    tables["quality_scores"].append(
        {
            "id_resultado": identity,
            **window.key,
            "config_id": config_id,
            "formula_version": formula,
            "reference_id": reference["sets"][0]["reference_id"]
            if evaluate_mia and reference["sets"]
            else None,
            "total_penalty": total,
            "normalized_score": round(total / weight, 4) if weight else 0.0,
            "evaluated_weight": weight,
            "estado_interpretacion": "partial" if partial else _status(total, score_config),
            "fecha_calculo": calculation_time,
            "configuration_status": configuration_status,
        }
    )
    return ScoreResult(tables, reasons, not_applicable)
