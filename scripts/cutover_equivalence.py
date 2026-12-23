"""One original Gold calculation per official result, with its own inputs and configuration."""

import json

from app.gold import score_simulation as sim
from app.gold.compact_results import _basis_tables, _groups
from app.gold.contracts import _score_components
from app.gold.metrics import Window
from app.gold.score_policy import configuration
from app.gold.scoring import calculate, has_official_total


def differences(stored, rebuilt, prefix=""):
    return {
        prefix + k: [stored.get(k), rebuilt.get(k)]
        for k in sorted(stored.keys() | rebuilt.keys())
        if k not in stored or k not in rebuilt or stored[k] != rebuilt[k]
    }


def unique(rows, key, table):
    values = {key(r): r for r in rows}
    if len(values) != len(rows):
        raise ValueError(f"{table}: duplicate key")
    return values


def compare(score, scope, tables, reference, config):
    result = score["id_resultado"]
    window = Window(
        score["id_produccion"],
        score["tipo_ventana"],
        score["inicio"],
        score["fin"],
        score["corte"],
        score["seleccion_id"],
    )
    if window.identity != result:
        raise ValueError(f"id_resultado: expected {window.identity}")
    parts = unique(
        tables["quality_score_components"], lambda r: r["componente"], "score_components"
    )
    expected = _score_components(score["formula_version"], score["reference_id"])
    if parts.keys() != expected:
        raise ValueError(
            f"score_components: missing={sorted(expected - parts.keys())} "
            f"extra={sorted(parts.keys() - expected)}"
        )
    if not has_official_total(score["formula_version"]):
        # Never turn a provisional subtotal into an official result.
        return
    if not (
        score["formula_version"] == "shared-score-math-v1"
        or score["formula_version"].startswith(sim.APPLICABLE_FORMULA_PREFIX)
    ):
        raise ValueError("Unknown formula_version")
    scope_key = dict(
        source="quality_scores",
        scope_id=result,
        id_produccion=window.production_id,
        period_start=window.start,
        period_end=window.cutoff,
        estado="READY",
    )
    delta = differences({k: scope.get(k) for k in scope_key}, scope_key, "scope.")
    reasons = {s for s in (scope.get("reason_code") or "").split(";") if s}
    if delta or any(not s.endswith("_NOT_APPLICABLE") for s in reasons):
        raise ValueError(f"publication_scope_status: {delta} {sorted(reasons)}")

    def select(name, keys):
        return [r for r in tables.get(name, ()) if all(r.get(k) == v for k, v in keys.items())]

    def lookup(name, key, value):
        return [r for r in reference.get(name, tables.get(name, ())) if r[key] == value]

    def single(name, keys):
        rows = select(name, keys)
        if len(rows) != 1:
            raise ValueError(f"{name} {keys}: expected one row, found {len(rows)}")

    mia = {"exposure": {}, "rates": []}
    refs = {"sets": [], "values": []}
    coverage = {}
    if "MIA" in parts:
        single(
            "mia_window_exposures",
            {**window.key, "inspected_basis_id": parts["MIA"]["basis_reference"]},
        )
        if score["reference_id"] and len(reference["mia_reference_sets"]) != 1:
            raise ValueError(f"mia_reference_sets: {score['reference_id']}")
        mia, refs = sim._mia_inputs(select, window, parts, score, lookup)
    else:
        coverage["MIA"] = "MIA_NOT_APPLICABLE"
    ar = None
    if "DAR" in parts:
        single(
            "ar_window_exposures",
            {**window.key, "capacity_basis_id": parts["DAR"]["basis_reference"]},
        )
        ar = sim._ar_inputs(select, window, parts)
    else:
        coverage["AR"] = "AR_NOT_APPLICABLE"
    zc = []
    single("productions", {"id_produccion": window.production_id})
    line = tables["productions"][0]["linea"]
    if score.get("linea") and line != score["linea"]:
        raise ValueError(f"linea: {line} != {score['linea']}")
    if "ZC" in parts:
        single("zc_score_details", {"id_resultado": result})
        single(
            "zc_window_bases",
            {
                **{k: v for k, v in window.key.items() if k != "id_produccion"},
                "id_base_zc": parts["ZC"]["basis_reference"],
            },
        )
        zc = sim._zc_inputs(select, window, parts, result, lookup)
    else:
        coverage["ZC"] = "ZC_NOT_APPLICABLE"

    def evaluate(rates):
        rebuilt = calculate(
            window,
            mia={**mia, "rates": rates},
            ar=ar,
            zc=zc,
            reference=refs,
            config=config,
            config_id=score["config_id"],
            calculation_time=score["fecha_calculo"],
            profile_confirmed=True,
            coverage_ready=True,
            component_coverage=coverage,
            configuration_status=score.get("configuration_status") or "CONFIRMED",
            line=line,
        )
        if rebuilt.pending:
            raise ValueError(f"Missing bases: {rebuilt.pending}")
        rows = rebuilt.tables
        official = rows["quality_scores"][0]
        fields = (
            *sim.FIELDS,
            "reference_id",
            "config_id",
            "formula_version",
            "fecha_calculo",
            *window.key,
        )
        diff = differences({k: score[k] for k in fields}, {k: official[k] for k in fields})
        new = unique(rows["quality_score_components"], lambda r: r["componente"], "rebuilt")
        for key in parts.keys() | new.keys():
            diff.update(differences(parts.get(key, {}), new.get(key, {}), key + "."))

        def defect(r):
            return (r["espacio_defecto"], r["codigo_defecto"])

        old = unique(tables["mia_score_details"], defect, "mia_score_details")
        fresh = unique(rows["mia_score_details"], defect, "rebuilt MIA details")
        for key in old.keys() | fresh.keys():
            diff.update(differences(old.get(key, {}), fresh.get(key, {}), f"MIA.{key}."))
        return diff

    # metrics.mia_bases and incremental.Prepared.mia use different floating point
    # operation orders. Resolve only by exact agreement with every original detail.
    reused = mia["rates"]
    fresh = [{**r, "percent": r["rechazos"] / r["inspeccionadas"] * 100} for r in reused]
    diff = evaluate(fresh)
    if diff and fresh != reused and any(k.startswith("MIA.") for k in diff):
        alternate = evaluate(reused)
        if not alternate:
            print(
                json.dumps(
                    dict(score_id=result, phase="incremental_mia_exact", fields=diff), default=str
                ),
                flush=True,
            )
            return
        diff = {"fresh": diff, "incremental": alternate}
    if diff:
        raise ValueError(json.dumps(diff, default=str))


def verify_batch(root, head, scores, configs, scopes):
    ids = {s["id_resultado"] for s in scores}
    parts = _groups(head, "quality_score_components", "id_resultado", ids)
    mia = _groups(head, "mia_score_details", "id_resultado", ids)
    zc = _groups(
        head,
        "zc_score_details",
        "id_resultado",
        ids,
        detail_components=[r for rows in parts.values() for r in rows],
    )
    packages = _basis_tables(root, head, scores, components_by_result=parts)
    for score, (identity, tables, reference) in zip(scores, packages, strict=True):
        try:
            if identity != score["id_resultado"] or identity not in scopes:
                raise ValueError(
                    f"publication_scope_status or package missing/duplicate: {identity}"
                )
            config_id = score["config_id"]
            if config_id not in configs:
                configs[config_id] = configuration(root, config_id)["score"]
            tables.update(
                quality_score_components=parts.get(identity, []),
                zc_score_details=zc.get(identity, []),
                mia_score_details=mia.get(identity, []),
            )
            compare(score, scopes.pop(identity), tables, reference, configs[config_id])
        except Exception as exc:
            fields = (
                "id_resultado",
                "id_produccion",
                "inicio",
                "fin",
                "corte",
                "fecha_calculo",
                "config_id",
                "formula_version",
                "reference_id",
            )
            print(
                json.dumps(
                    dict(
                        phase="mismatch",
                        discrepancies=1,
                        score={k: score[k] for k in fields},
                        bases={
                            r["componente"]: r["basis_reference"] for r in parts.get(identity, [])
                        },
                        fields=str(exc),
                    ),
                    default=str,
                ),
                flush=True,
            )
            raise RuntimeError(f"Score {identity}: {exc}") from exc
    return len(scores)
