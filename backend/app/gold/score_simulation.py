"""Read-only comparison against original, unweighted hourly Gold bases."""

from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from time import monotonic
from typing import Literal
from zoneinfo import ZoneInfo

import pyarrow.dataset as ds
from pydantic import Field
from structlog import get_logger

from app.domain.errors import ApplicationError
from app.domain.score_config import SEVERITIES
from app.domain.score_math import _ScoreConfig, _status
from app.infrastructure.query_work import query_checkpoint

from .common import IntegrityError, digest, live_epoch
from .contracts import _score_components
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
from .publications import table_revisions
from .scenarios import rates_from_amounts
from .score_policy import EDITABLE, Changes, amend, configuration, conflict
from .scoring import APPLICABLE_FORMULA_PREFIX, SCORE_COMPONENTS, calculate

PAGE_SIZE = 16
HOUR = timedelta(hours=1)
SLICE_HOURS = 4
FIELDS = ("total_penalty", "normalized_score", "evaluated_weight", "estado_interpretacion")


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
    batch_hours: int = Field(default=SLICE_HOURS, ge=1, le=SLICE_HOURS)
    batch_size: int = Field(default=PAGE_SIZE, ge=1, le=PAGE_SIZE)
    mode: Literal["interval", "production"] | None = None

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
            or (self.mode == "production" and not self.production)
        ):
            raise conflict(
                "Selecciona un intervalo válido entre horas enteras de planta.", status=422
            )


def simulation_floor():
    floor = live_epoch()
    return floor.replace(minute=0, second=0, microsecond=0) if floor else None


def closed_hour(settings, now):
    return now.astimezone(ZoneInfo(settings.gold_live_timezone)).replace(
        tzinfo=None, minute=0, second=0, microsecond=0
    )


def _slice(q, request, left, right, now):
    certificates = {}
    panel = _project(
        q,
        right,
        now,
        archive_start=left,
        include_contributions=False,
        certificates=certificates,
        historical_changes=request.mode == "interval",
        result_production=request.production if request.mode == "production" else None,
    )
    if request.mode == "interval":
        q.simulation_changes = [
            change.model_dump(mode="json")
            for change in panel.production_changes
            if (request.line is None or request.line.casefold() == change.line.casefold())
            and (request.machine is None or request.machine == change.machine)
        ]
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


def _versions(query, *names):
    return table_revisions(query.snapshot, *names)


def simulate_range(
    settings,
    request,
    *,
    reads=None,
    moment=None,
    projections=None,
    references=None,
    configurations=None,
):
    """Reproduce one bounded slice on the same immutable pin across the report."""
    request.check_range()
    now = moment or datetime.now(UTC)
    floor = simulation_floor()
    right = (
        closed_hour(settings, now)
        if request.mode == "production"
        else eligible_cutoff(settings, now)
    )
    if floor is None:
        raise _result_unavailable()
    if request.end > right or request.start < floor:
        raise conflict(
            "El intervalo debe contener cierres históricos posteriores a T0.", status=422
        )
    if not request.changes.keys() <= EDITABLE.keys():
        raise conflict("Solo se pueden modificar los pesos y umbrales autorizados.", status=422)
    left = request.cursor or request.start
    stop = min(left + request.batch_hours * HOUR, request.end)
    started = monotonic()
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
    seconds_limit = min(settings.score_query_timeout_seconds, 12)
    row_limit = min(q.total_rows, 200_000)
    file_limit = 4096
    decoded = candidates = 0
    phase = "projection"

    def physical_budget(*, rows=0, files=0, table=None):
        nonlocal decoded, candidates
        decoded += rows
        candidates += files
        query_checkpoint(table=table)
        elapsed = monotonic() - started
        exhausted = [
            dimension
            for dimension, exceeded in (
                ("time", elapsed >= seconds_limit),
                ("rows", decoded > row_limit),
                ("files", candidates > file_limit),
            )
            if exceeded
        ]
        if exhausted:
            raise ApplicationError(
                "SIMULATION_BUDGET",
                "El lote ha alcanzado su presupuesto de lectura.",
                status_code=413,
                details={"exhausted": exhausted, "table": table},
            )

    results: list[dict] = []
    slots: list[dict] = []
    complete = incomplete = unavailable = 0

    @cache
    def lookup(name, field, value):
        def load():
            return _by_key(q, name, field, value)

        if references is None or name not in ("mia_reference_sets", "mia_reference_values"):
            return load()
        key = (name, _versions(q, name), field, value)
        return references.get_or_compute(key, load, cache_if=lambda rows: len(rows) <= 4096)[0]

    @cache
    def config(key):
        if configurations is None:
            return configuration(q.snapshot.root, key)
        return configurations.get_or_compute(key, lambda: configuration(q.snapshot.root, key))[0]

    vector_names = ("productions", "quality_scores", "publication_scope_status")

    def projection(query):
        def load():
            hours = _slice(query, request, left, stop, now)
            return hours, getattr(query, "simulation_changes", [])

        if projections is None:
            hours, changes = load()
        else:
            key = (
                _versions(query, *vector_names),
                live_epoch(),
                left,
                stop,
                request.line,
                request.machine,
                request.model,
                request.production,
                request.mode,
            )
            hours, changes = projections.get_or_compute(key, load)[0]
        query.simulation_changes = changes
        return hours

    def page(hour, offset=0, *, batch_hours=request.batch_hours, batch_size=request.batch_size):
        return {
            "publication": publication,
            "results": results,
            "complete": complete,
            "incomplete": incomplete,
            "unavailable": unavailable,
            "through": hour.isoformat(),
            "next_start": hour.isoformat() if hour < request.end else None,
            "next_offset": offset if hour < request.end else None,
            "batch_hours": batch_hours,
            "batch_size": batch_size,
            **(
                {
                    "slots": slots,
                    "changes": [
                        change
                        for change in getattr(q, "simulation_changes", [])
                        if datetime.fromisoformat(change["at"]) < hour
                    ],
                }
                if request.mode
                else {}
            ),
        }

    def limited(error, hour=left, offset=request.offset):
        if error.status_code != 413:
            raise error
        exhausted = error.details.get("exhausted", ["rows"])
        get_logger().warning(
            "gold_simulation_budget",
            phase=phase,
            exhausted=exhausted,
            table=error.details.get("table"),
            publication=publication,
            cursor=hour.isoformat(),
            offset=offset,
            decoded_rows=decoded,
            candidate_files=candidates,
            elapsed_ms=round((monotonic() - started) * 1000),
            row_limit=row_limit,
            file_limit=file_limit,
            time_limit_ms=seconds_limit * 1000,
            batch_hours=request.batch_hours,
            batch_size=request.batch_size,
        )
        if phase == "projection" and request.batch_hours > 1:
            return page(hour, offset, batch_hours=max(1, request.batch_hours // 2))
        if phase != "projection" and (hour > left or offset > request.offset):
            return page(hour, offset)
        if phase != "projection" and request.batch_size > 1:
            return page(hour, offset, batch_size=max(1, request.batch_size // 2))
        raise ApplicationError(
            "SIMULATION_ATOMIC_SCOPE_UNAVAILABLE",
            "Gold no pudo verificar un cierre individual dentro del presupuesto de lectura.",
            status_code=503,
            details={"hour": hour.isoformat(), "budget": exhausted},
        ) from error

    q.physical_budget = latest.physical_budget = physical_budget
    try:
        hours = projection(q)
        if latest is not q and _versions(latest, *vector_names) != _versions(q, *vector_names):
            current_hours = projection(latest)
            if _slice_identity(hours) != _slice_identity(current_hours) or getattr(
                q, "simulation_changes", []
            ) != getattr(latest, "simulation_changes", []):
                raise conflict(stale)
        physical_budget()
    except ApplicationError as error:
        return limited(error)
    if request.offset and (not hours or request.offset >= len(hours[0][1])):
        raise conflict("El cursor no corresponde a una hora de la selección.", status=422)
    ids = [
        row.result_id
        for hour, rows in hours
        for row, certificate in rows[request.offset if hour == left else 0 :]
        if row.state == "complete" and certificate is not None
    ][: request.batch_size]
    phase = "components"
    try:
        parts = _components(q, ids)
    except ApplicationError as error:
        return limited(error)
    phase = "bases"
    for hour, rows in hours:
        offset = request.offset if hour == left else 0
        for index, (row, certificate) in enumerate(rows[offset:], offset):
            slot = (
                {
                    "hour": (hour + HOUR).isoformat(),
                    "line": row.line,
                    "machine": row.machine,
                    "production": row.production,
                    "state": row.state,
                }
                if request.mode
                else None
            )
            if row.state != "complete" or certificate is None:
                incomplete += 1
                if slot is not None:
                    slots.append(slot)
                continue
            if complete >= request.batch_size:
                return page(hour, index)
            score, scope, _ = certificate
            try:
                physical_budget()
                compared = _simulate(
                    q,
                    row.result_id,
                    score,
                    scope,
                    request.changes,
                    lookup,
                    config,
                    official=parts.get(row.result_id, []),
                    allow_reweight=True,
                    line=row.line,
                )
            except ApplicationError as error:
                if error.status_code == 413:
                    return limited(error, hour, index)
                if error.status_code not in (404, 409):
                    raise
                unavailable += 1
                if slot is not None:
                    slots.append({**slot, "state": "unavailable"})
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
                        **(
                            {
                                "components": {
                                    kind: {
                                        part["componente"]: part["contribucion"]
                                        for part in compared[f"{kind}_components"]
                                    }
                                    for kind in ("official", "simulated")
                                }
                            }
                            if request.mode
                            else {}
                        ),
                    }
                )
                if slot is not None:
                    slots.append(slot)
            complete += 1
    return page(stop)


def _components(q, identities):
    if not identities:
        return {}
    rows = _rows(
        q,
        "quality_score_components",
        ds.field("id_resultado").cast("string").isin(identities),
        [[("id_resultado", "=", identity)] for identity in identities],
    )
    grouped = {}
    for row in rows:
        grouped.setdefault(row["id_resultado"], []).append(row)
    return grouped


def _totals(parts, config):
    ordered = [parts[name] for name in ("MIA", *SEVERITIES, "DAR", "ZC")]
    total = round(sum(row["contribucion"] for row in ordered), 4)
    weight = round(sum(row["peso"] for row in ordered), 4)
    return dict(
        total_penalty=total,
        evaluated_weight=weight,
        normalized_score=round(total / weight, 4) if weight else 0.0,
        estado_interpretacion=_status(total, _ScoreConfig(int(config["version"]), config)),
    )


def _reusable(parts, original, proposal):
    """Published raw scores are rounded. Only reuse proven values and unchanged weights."""
    before, after = original["weights"], proposal["weights"]
    keys = {"MIA": "mia_defect", "DAR": "dar", "ZC": "zc"}
    retained = {}
    for name, row in parts.items():
        old, new = (
            (before[keys[name]], after[keys[name]])
            if name in keys
            else (before["categories"][name], after["categories"][name])
        )
        if old == new or (name == "MIA" and old > 0 and row["peso"] == 0):
            retained[name] = row
            continue
        if new == 0:
            retained[name] = {**row, "peso": 0.0, "contribucion": 0.0}
            continue
        policy = original["aql"]
        if name == "DAR":
            policy = original["dar"]
            thresholds = policy.get("progressive_thresholds_percent")
            discrete = not thresholds or not thresholds.get("enabled", True)
        else:
            discrete = name in SEVERITIES and policy["category_limits_percent"][name] <= 0
        if discrete:
            values = {0.0, 10.0}
            presence = policy.get("zero_or_near_zero_aql_policy") or {}
            if presence.get("enabled", True):
                values = {
                    0.0,
                    float(presence.get("low_presence_score", 5.0) or 5.0),
                    float(presence.get("clear_presence_score", 10.0) or 10.0),
                }
            matching = {
                round(raw * new, 4)
                for raw in values
                if round(raw, 4) == row["score"] and round(raw * old, 4) == row["contribucion"]
            }
            if len(matching) == 1 and row["peso"] == old:
                retained[name] = {**row, "peso": float(new), "contribucion": matching.pop()}
    return retained


def _window_rows(q, table, keys):
    field = ds.field
    expression = None
    bounds = None
    for name, value in keys.items():
        term = (field(name).cast("string") if isinstance(value, str) else field(name)) == value
        expression = term if expression is None else expression & term
        if isinstance(value, datetime):
            bounds = term if bounds is None else bounds & term
    return _rows(
        q,
        table,
        expression,
        [(key, "=", value) for key, value in keys.items()],
        pushdown=bounds if bounds is not None else False,
    )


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
    if compact := _compact_comparison(settings, publication, result, changes):
        return compact
    return _simulate(
        q,
        result,
        score,
        scope,
        changes,
        lambda name, field, value: _by_key(q, name, field, value),
        lambda key: configuration(q.snapshot.root, key),
    )


def _compact_comparison(settings, publication, result, changes):
    from .publications import native_active

    root = Path(settings.resolved_gold_root)
    if native_active(root):
        from .compact_results import replay
        from .sqlite_migration import simulator_record

        record = simulator_record(root, result)
        if record is not None and record["publication"] == publication:
            return replay(record, changes)
    path = getattr(settings, "gold_compact_results", None)
    if path is None or not path.is_file():
        return None
    from .compact_results import read, replay

    record = read(path, result)
    if record is None or record["publication"] != publication:
        return None
    return replay(record, changes)


def _simulate(
    q,
    result,
    score,
    scope,
    changes,
    lookup,
    config,
    *,
    official=None,
    allow_reweight=False,
    line=None,
    select_window=None,
):
    if (
        scope["estado"] != "READY"
        or any(
            not reason.endswith("_NOT_APPLICABLE")
            for reason in (scope["reason_code"] or "").split(";")
            if reason
        )
        or (
            score["formula_version"] != "shared-score-math-v1"
            and not score["formula_version"].startswith(APPLICABLE_FORMULA_PREFIX)
        )
    ):
        raise conflict("El cierre no tiene un score completo acreditado.")
    if official is None:
        official = lookup("quality_score_components", "id_resultado", result)
    by_name = {row["componente"]: row for row in official}
    expected = _score_components(score["formula_version"], score.get("reference_id"))
    if set(by_name) != expected or len(by_name) != len(official):
        raise conflict("El cierre no conserva todos los componentes aplicables acreditados.")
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
    retained = _reusable(by_name, original["score"], proposal) if allow_reweight else {}
    baseline = _totals(by_name, original["score"])
    if allow_reweight and any(baseline[key] != score[key] for key in FIELDS):
        raise conflict("Los componentes disponibles no reproducen exactamente el score oficial.")
    if set(retained) == expected:
        return _comparison(q, score, official, _totals(retained, proposal), list(retained.values()))
    missing = expected - retained.keys()
    arguments = dict(
        mia={"exposure": {}, "rates": []},
        ar=None,
        zc=[],
        reference={"sets": [], "values": []},
        profile_confirmed=True,
        coverage_ready=True,
        calculation_time=score["fecha_calculo"],
        line=line,
        component_coverage={},
    )
    coverage = arguments["component_coverage"]
    if select_window is None:

        def select_window(table, keys):
            return _window_rows(q, table, keys)

    if "MIA" in missing:
        arguments["mia"], arguments["reference"] = _mia_inputs(
            select_window, window, by_name, score, lookup
        )
    else:
        coverage["MIA"] = "MIA_NOT_APPLICABLE"
    if missing - {"MIA", "ZC"}:
        arguments["ar"] = _ar_inputs(select_window, window, by_name)
    else:
        coverage["AR"] = "AR_NOT_APPLICABLE"
    if "ZC" in missing:
        arguments["zc"] = _zc_inputs(select_window, window, by_name, result, lookup)
        if line is None:
            arguments["line"] = _one(lookup("productions", "id_produccion", window.production_id))[
                "linea"
            ]
    else:
        coverage["ZC"] = "ZC_NOT_APPLICABLE"

    def evaluate(config, config_id):
        tables = calculate(window, config=config, config_id=config_id, **arguments).tables
        parts = {row["componente"]: row for row in tables.get("quality_score_components", [])}
        if not missing <= parts.keys():
            raise conflict("Falta una base acreditada para reproducir los componentes del cierre.")
        return parts

    verified = evaluate(original["score"], score["config_id"])
    if any(verified[key] != by_name[key] for key in missing) or any(
        baseline[key] != score[key] for key in FIELDS
    ):
        raise conflict("Las bases disponibles no reproducen exactamente el score oficial.")
    proposed = evaluate(proposal, digest([proposal, original["catalogs"]]))
    combined = {**proposed, **retained}
    return _comparison(q, score, official, _totals(combined, proposal), list(combined.values()))


def _mia_inputs(select_window, window, by_name, score, lookup):
    exposure = _one(
        select_window(
            "mia_window_exposures",
            {
                **window.key,
                "inspected_basis_id": by_name["MIA"]["basis_reference"],
            },
        )
    )
    amounts = select_window(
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
    return (
        {"exposure": exposure, "rates": rates_from_amounts(amounts, exposure)},
        {"sets": sets, "values": values},
    )


def _ar_inputs(select_window, window, by_name):
    ar_exposure = _one(
        select_window(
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
    ar_amounts = select_window(
        "ar_window_bases",
        {
            **window.key,
            "capacity_basis_id": ar_exposure["capacity_basis_id"],
        },
    )
    return {"exposure": ar_exposure, "amounts": ar_amounts}


def _zc_inputs(select_window, window, by_name, result, lookup):
    zc_detail = _one(lookup("zc_score_details", "id_resultado", result))
    zc = _one(
        select_window(
            "zc_window_bases",
            {
                **{key: value for key, value in window.key.items() if key != "id_produccion"},
                "id_base_zc": by_name["ZC"]["basis_reference"],
            },
        )
    )
    if zc_detail["muestras"] != zc["muestras"]:
        raise conflict("La base ZC conservada no cubre todas las muestras del cierre.")
    return [zc]


def _comparison(q, score, official, proposed_score, proposed_components):
    if proposed_score["evaluated_weight"] <= 0:
        raise conflict("La configuración simulada no deja peso evaluable en este cierre.")
    return {
        "publication_id": q.snapshot.publication_id,
        "result_id": score["id_resultado"],
        "original_config_id": score["config_id"],
        "reference_id": score["reference_id"],
        "official": {key: score[key] for key in FIELDS},
        "simulated": proposed_score,
        "official_components": official,
        "simulated_components": proposed_components,
    }
