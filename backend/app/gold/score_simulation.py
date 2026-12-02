"""Read-only comparison against original, unweighted hourly Gold bases."""

from datetime import UTC, datetime, timedelta
from functools import cache
from time import monotonic

import pyarrow.dataset as ds
from pydantic import Field

from app.domain.errors import ApplicationError

from .common import IntegrityError, digest, live_epoch
from .live_archive import eligible_cutoff
from .live_view import (
    _by_key,
    _project,
    _result_unavailable,
    _rows,
    ensure_hour_not_withdrawn,
    hourly_result,
    query_live,
    valid_id,
)
from .metrics import Window
from .scenarios import rates_from_amounts
from .score_policy import EDITABLE, Changes, amend, configuration, conflict
from .scoring import SCORE_COMPONENTS, calculate

PAGE_SIZE = 16
SLICE = timedelta(hours=4)
HOUR = timedelta(hours=1)


class SimulationRange(Changes):
    start: datetime
    end: datetime
    line: str | None = Field(default=None, max_length=24)
    machine: int | None = Field(default=None, ge=1)
    model: str | None = Field(default=None, max_length=120)
    production: str | None = Field(default=None, max_length=256)
    publication: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    cursor: datetime | None = None
    offset: int = Field(default=0, ge=0)

    def check_range(self):
        if (
            any(
                t.tzinfo is not None or t.minute or t.second or t.microsecond
                for t in (self.start, self.end, self.cursor)
                if t is not None
            )
            or self.start >= self.end
            or (self.cursor is not None and not self.start <= self.cursor < self.end)
            or ((self.offset or self.cursor is not None) and not self.publication)
        ):
            raise conflict(
                "Selecciona un intervalo válido entre horas enteras de planta.", status=422
            )


def simulation_floor():
    floor = live_epoch()
    return floor.replace(minute=0, second=0, microsecond=0) if floor else None


def _slice(q, request, left, right, now):
    certificates = {}
    panel = _project(
        q, right, now, archive_start=left, include_contributions=False, certificates=certificates
    )
    return [
        (
            hour.start,
            [
                (row, certificates.get(row.result_id))
                for row in sorted(
                    hour.results, key=lambda row: (row.line, row.machine or 0, row.production)
                )
                if (request.line is None or row.line.casefold() == request.line.casefold())
                and (request.machine is None or row.machine == request.machine)
                and (
                    request.model is None
                    or (row.model or "").casefold() == request.model.casefold()
                )
                and (request.production is None or row.production == request.production)
            ],
        )
        for hour in panel.hours
    ]


def _slice_identity(hours):
    return [
        (
            hour,
            [
                (
                    row.line,
                    row.machine,
                    row.production,
                    row.model,
                    row.state,
                    row.reason,
                    row.cutoff,
                    certificate,
                )
                for row, certificate in rows
            ],
        )
        for hour, rows in hours
    ]


def simulate_range(settings, request, *, reads=None, moment=None):
    """Reproduce one bounded slice on the same immutable pin across the report."""
    request.check_range()
    now = moment or datetime.now(UTC)
    floor = simulation_floor()
    right = eligible_cutoff(settings, now)
    if floor is None:
        raise _result_unavailable()
    if request.end > right or request.start < floor:
        raise conflict(
            "El intervalo debe contener cierres históricos posteriores a T0.", status=422
        )
    if not request.changes.keys() <= EDITABLE.keys():
        raise conflict("Solo se pueden modificar los pesos y umbrales autorizados.", status=422)
    left = request.cursor or request.start
    stop = min(left + SLICE, request.end)
    latest = query_live(settings, reads=reads)
    q = latest
    stale = (
        "Gold ha actualizado el Histórico o la publicación ya no está disponible. "
        "Ejecuta de nuevo la comparación."
    )
    if request.publication and request.publication != latest.snapshot.publication_id:
        try:
            q = query_live(settings, request.publication, reads=reads)
        except (ApplicationError, IntegrityError) as error:
            raise conflict(stale) from error
    publication = q.snapshot.publication_id
    if request.publication and request.publication != publication:
        raise conflict(stale)
    deadline = monotonic() + min(settings.score_query_timeout_seconds, 12)
    decoded = candidates = 0

    def physical_budget(*, rows=0, files=0):
        nonlocal decoded, candidates
        decoded += rows
        candidates += files
        if monotonic() >= deadline or decoded > min(q.total_rows, 200_000) or candidates > 4096:
            raise conflict(
                "La selección excede el presupuesto. Reduce el intervalo o filtra por posición.",
                status=413,
            )

    q.physical_budget = latest.physical_budget = physical_budget
    hours = _slice(q, request, left, stop, now)
    if latest is not q and _slice_identity(hours) != _slice_identity(
        _slice(latest, request, left, stop, now)
    ):
        raise conflict(stale)
    if request.offset and (not hours or request.offset >= len(hours[0][1])):
        raise conflict("El cursor no corresponde a una hora de la selección.", status=422)
    results: list[dict] = []
    complete = incomplete = unavailable = 0
    lookup = cache(lambda name, field, value: _by_key(q, name, field, value))
    config = cache(lambda key: configuration(q.snapshot.root, key))

    def page(hour, offset=0):
        return {
            "publication": publication,
            "results": results,
            "complete": complete,
            "incomplete": incomplete,
            "unavailable": unavailable,
            "through": hour.isoformat(),
            "next_start": hour.isoformat() if hour < request.end else None,
            "next_offset": offset if hour < request.end else None,
        }

    for hour, rows in hours:
        offset = request.offset if hour == left else 0
        for index, (row, certificate) in enumerate(rows[offset:], offset):
            if row.state != "complete" or certificate is None:
                incomplete += 1
                continue
            if complete >= PAGE_SIZE:
                return page(hour, index)
            score, scope, _ = certificate
            try:
                physical_budget()
                compared = _simulate(
                    q, row.result_id, score, scope, request.changes, lookup, config
                )
            except ApplicationError as error:
                if error.status_code == 413 and (hour > left or index > offset):
                    return page(hour, index)
                if error.status_code not in (404, 409):
                    raise
                unavailable += 1
            else:
                results.append(
                    {
                        "hour": (hour + HOUR).isoformat(),
                        "cutoff": row.cutoff.isoformat() if row.cutoff else None,
                        "line": row.line,
                        "machine": row.machine,
                        "model": row.model,
                        "production": row.production,
                        **{key: compared[key] for key in ("result_id", "official", "simulated")},
                    }
                )
            complete += 1
    return page(stop)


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
    return _simulate(
        q,
        result,
        score,
        scope,
        changes,
        lambda name, field, value: _by_key(q, name, field, value),
        lambda key: configuration(q.snapshot.root, key),
    )


def _simulate(q, result, score, scope, changes, lookup, config):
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
        original = config(score["config_id"])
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
    sets = lookup("mia_reference_sets", "reference_id", reference_id) if reference_id else []
    values = lookup("mia_reference_values", "reference_id", reference_id) if reference_id else []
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
    production = _one(lookup("productions", "id_produccion", window.production_id))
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
        "publication_id": q.snapshot.publication_id,
        "result_id": result,
        "original_config_id": score["config_id"],
        "reference_id": reference_id,
        "official": {key: score[key] for key in fields},
        "simulated": {key: proposed_score[key] for key in fields},
        "official_components": official,
        "simulated_components": proposed_components,
    }
