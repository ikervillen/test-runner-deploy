"""Read-only comparison against original, unweighted hourly Gold bases."""

from datetime import UTC, datetime, timedelta

import pyarrow.dataset as ds

from .common import IntegrityError, digest, live_epoch
from .live_archive import eligible_cutoff
from .live_view import (
    _by_key,
    _result_unavailable,
    _rows,
    ensure_hour_not_withdrawn,
    hourly_result,
    query_live,
    valid_id,
)
from .metrics import Window
from .scenarios import rates_from_amounts
from .score_policy import amend, configuration, conflict
from .scoring import SCORE_COMPONENTS, calculate


def _window_rows(q, table, keys):
    field = ds.field
    expression = None
    for name, value in keys.items():
        term = (field(name).cast("string") if isinstance(value, str) else field(name)) == value
        expression = term if expression is None else expression & term
    return _rows(q, table, expression, [(key, "=", value) for key, value in keys.items()])


def _one(rows):
    if len(rows) != 1:
        raise conflict("Falta una base horaria acreditada o hay más de una revisión.")
    return rows[0]


def simulate(settings, publication, result, changes, *, reads=None, moment=None):
    if not valid_id(publication) or not valid_id(result):
        raise _result_unavailable()
    q = query_live(settings, publication, reads=reads)
    floor = live_epoch()
    if floor is None:
        raise _result_unavailable()
    ensure_hour_not_withdrawn(settings, q, result, reads=reads)
    right = eligible_cutoff(settings, moment or datetime.now(UTC))
    score, scope = hourly_result(q, result, right, floor)
    if (
        scope["estado"] != "READY"
        or scope["reason_code"]
        or score["formula_version"] != "shared-score-math-v1"
    ):
        raise conflict("El cierre no tiene un score completo acreditado.")
    official = _by_key(q, "quality_score_components", "id_resultado", result)
    by_name = {row["componente"]: row for row in official}
    if set(by_name) != SCORE_COMPONENTS or len(by_name) != len(official):
        raise conflict("El cierre no conserva los ocho componentes acreditados.")
    try:
        original = configuration(q.snapshot.root, score["config_id"])
    except (OSError, ValueError, IntegrityError, KeyError) as exc:
        raise conflict("La configuración original no se puede acreditar.") from exc
    proposal = amend(original["score"], changes)
    window = Window(
        score["id_produccion"],
        score["tipo_ventana"],
        score["inicio"],
        score["fin"],
        score["corte"],
        score["seleccion_id"],
    )
    if window.start != window.end - timedelta(hours=1) or window.identity != result:
        raise _result_unavailable()
    exposure = _one(
        _window_rows(
            q,
            "mia_window_exposures",
            {
                **window.key,
                "inspected_basis_id": by_name["MIA"]["basis_reference"],
            },
        )
    )
    amounts = _window_rows(
        q,
        "mia_window_bases",
        {
            **window.key,
            "inspected_basis_id": exposure["inspected_basis_id"],
        },
    )
    amounts.sort(key=lambda row: (row["espacio_defecto"], row["codigo_defecto"]))
    reference_id = score["reference_id"]
    sets = _by_key(q, "mia_reference_sets", "reference_id", reference_id) if reference_id else []
    values = (
        _by_key(q, "mia_reference_values", "reference_id", reference_id) if reference_id else []
    )
    if reference_id and len(sets) != 1:
        raise conflict("La referencia original de MIA no se puede acreditar.")
    ar_exposure = _one(
        _window_rows(
            q,
            "ar_window_exposures",
            {
                **window.key,
                "capacity_basis_id": by_name["DAR"]["basis_reference"],
            },
        )
    )
    if any(
        by_name[key]["basis_reference"] != ar_exposure["capacity_basis_id"]
        for key in SCORE_COMPONENTS - {"MIA", "ZC"}
    ):
        raise conflict("Los componentes AR no comparten la base oficial acreditada.")
    ar_amounts = _window_rows(
        q,
        "ar_window_bases",
        {
            **window.key,
            "capacity_basis_id": ar_exposure["capacity_basis_id"],
        },
    )
    zc_detail = _one(_by_key(q, "zc_score_details", "id_resultado", result))
    zc = _one(
        _window_rows(
            q,
            "zc_window_bases",
            {
                **{key: value for key, value in window.key.items() if key != "id_produccion"},
                "id_base_zc": by_name["ZC"]["basis_reference"],
            },
        )
    )
    if zc_detail["muestras"] != zc["muestras"]:
        raise conflict("La base ZC conservada no cubre todas las muestras del cierre.")
    production = _one(_by_key(q, "productions", "id_produccion", window.production_id))
    arguments = dict(
        mia={"exposure": exposure, "rates": rates_from_amounts(amounts, exposure)},
        ar={"exposure": ar_exposure, "amounts": ar_amounts},
        zc=[zc],
        reference={"sets": sets, "values": values},
        profile_confirmed=True,
        coverage_ready=True,
        calculation_time=score["fecha_calculo"],
        line=production["linea"],
        component_coverage={},
    )

    def evaluate(config, config_id):
        tables = calculate(window, config=config, config_id=config_id, **arguments).tables
        return _one(tables.get("quality_scores", [])), tables.get("quality_score_components", [])

    original_score, original_components = evaluate(original["score"], score["config_id"])
    fields = ("total_penalty", "normalized_score", "evaluated_weight", "estado_interpretacion")
    if (
        any(original_score[key] != score[key] for key in fields)
        or {row["componente"]: row for row in original_components} != by_name
    ):
        raise conflict("Las bases disponibles no reproducen exactamente el score oficial.")
    proposed_score, proposed_components = evaluate(
        proposal, digest([proposal, original["catalogs"]])
    )
    return {
        "publication_id": publication,
        "result_id": result,
        "original_config_id": score["config_id"],
        "reference_id": reference_id,
        "official": {key: score[key] for key in fields},
        "simulated": {key: proposed_score[key] for key in fields},
        "official_components": official,
        "simulated_components": proposed_components,
    }
