"""Archive view of retained Gold Live Delta rows, with no data copying or score writes."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, perf_counter
from zoneinfo import ZoneInfo

import pyarrow.dataset as ds

from app.domain.errors import ApplicationError
from app.domain.shifts import SHIFT_HOURS, SHIFT_STARTS
from app.infrastructure.query_work import query_checkpoint

from .common import digest, live_epoch, read_json
from .live_hours import AR_COVERAGE_PENDING
from .live_view import (
    _project,
    _rows,
    ensure_hour_not_withdrawn,
    hourly_result,
    query_live,
    result_details,
    valid_id,
)

PAGE_SHIFTS = 6
ARCHIVE_AGE = timedelta(hours=8)
HOUR = timedelta(hours=1)


def analysis_bounds(settings):
    floor = live_epoch()
    if floor is None:
        raise ApplicationError(
            "LIVE_ARCHIVE_UNAVAILABLE", "T0 de Live no disponible.", status_code=503
        )
    now = datetime.now(UTC)
    return {
        "plant_today": now.astimezone(ZoneInfo(settings.gold_live_timezone)).date().isoformat(),
        "t0": floor.isoformat(),
        "until": eligible_cutoff(settings, now).isoformat(),
        "shifts": [{"name": name, "hour": hour} for name, hour in SHIFT_STARTS],
    }


def analysis_page(settings, cache, after, before, hours, publication, *, reads, production=None):
    now = datetime.now(UTC)
    floor = live_epoch()
    cutoff = eligible_cutoff(settings, now)
    if floor is None:
        raise ApplicationError(
            "LIVE_ARCHIVE_UNAVAILABLE", "T0 de Live no disponible.", status_code=503
        )
    origin = floor.replace(minute=0, second=0, microsecond=0)
    if (
        any(
            stamp.tzinfo or stamp.minute or stamp.second or stamp.microsecond
            for stamp in (after, before)
        )
        or not origin <= after < before <= cutoff
        or (publication is not None and not valid_id(publication))
    ):
        raise ApplicationError(
            "INVALID_ARCHIVE_RANGE", "Intervalo histórico inválido.", status_code=422
        )
    first = max(after, before - hours * HOUR)
    latest = query_live(settings, reads=reads)
    q = (
        query_live(settings, publication, reads=reads)
        if publication not in (None, latest.snapshot.publication_id)
        else latest
    )
    if publication and q.snapshot.publication_id != publication:
        raise ApplicationError(
            "INVALID_ARCHIVE_PUBLICATION",
            "Gold no conserva la publicación seleccionada.",
            status_code=409,
        )

    def page():
        started = monotonic()
        decoded = candidates = 0

        def budget(*, rows=0, files=0, table=None):
            nonlocal decoded, candidates
            query_checkpoint(table=table)
            decoded += rows
            candidates += files
            if (
                decoded > min(q.total_rows, 200_000)
                or candidates > 4096
                or monotonic() - started > 12
            ):
                raise ApplicationError(
                    "HISTORY_READ_BUDGET",
                    "El lote histórico excede el presupuesto de lectura.",
                    status_code=413,
                    details={"table": table},
                )

        q.physical_budget = latest.physical_budget = budget
        field = ds.field
        withdrawals = []
        if q is not latest:
            scopes = _rows(
                latest,
                "publication_scope_status",
                (field("period_start") >= first)
                & (field("period_start") < before)
                & (field("source").cast("string") == "quality_scores"),
                [
                    ("period_start", ">=", first),
                    ("period_start", "<", before),
                    ("source", "=", "quality_scores"),
                ],
                pushdown=(field("period_start") >= first) & (field("period_start") < before),
            )
            withdrawals = [
                row
                for row in scopes
                if AR_COVERAGE_PENDING in (row["reason_code"] or "").split(";")
            ]
        projected = _project(
            q,
            before,
            now,
            archive_start=first,
            withdrawals=withdrawals,
            historical_changes=True,
            analysis=True,
            result_production=production,
        )
        return {
            "publication": q.snapshot.publication_id,
            "hours": [
                hour.model_copy(
                    update={
                        "results": [
                            row
                            for row in hour.results
                            if not production or row.production == production
                        ]
                    }
                ).model_dump(mode="json")
                for hour in projected.hours
            ],
            "changes": [
                change.model_dump(mode="json")
                for change in projected.production_changes
                if change.at < before
            ],
        }

    return cache.get_or_compute(
        (
            "analysis",
            q.snapshot.publication_id,
            latest.snapshot.publication_id,
            floor,
            first,
            before,
            production,
        ),
        page,
    )[0] | {"next_before": first.isoformat() if first > after else None}


def shift_start(stamp):
    for _, hour in reversed(SHIFT_STARTS):
        if stamp.hour >= hour:
            return stamp.replace(hour=hour, minute=0, second=0, microsecond=0)
    return (stamp - timedelta(days=1)).replace(
        hour=SHIFT_STARTS[-1][1], minute=0, second=0, microsecond=0
    )


def shift_page_bounds(floor, end, shift_count=PAGE_SHIFTS):
    last = shift_start(end - timedelta(microseconds=1))
    first = max(shift_start(floor), last - timedelta(hours=SHIFT_HOURS * (shift_count - 1)))
    return first, last


def eligible_cutoff(settings, now):
    return (
        (now - ARCHIVE_AGE)
        .astimezone(ZoneInfo(settings.gold_live_timezone))
        .replace(tzinfo=None, minute=0, second=0, microsecond=0)
    )


def archive(
    settings,
    cache,
    before=None,
    *,
    moment=None,
    publication_id=None,
    reads=None,
    shift_count=PAGE_SHIFTS,
):
    now = moment or datetime.now(UTC)
    floor = live_epoch()
    if floor is None:
        raise ApplicationError(
            "LIVE_ARCHIVE_UNAVAILABLE", "T0 de Live no disponible.", status_code=503
        )
    cutoff = eligible_cutoff(settings, now)
    from .live_retention import compact_page

    if before is not None and (before.tzinfo is not None or before != shift_start(before)):
        raise ApplicationError(
            "INVALID_ARCHIVE_CURSOR", "Seleccione un inicio de turno.", status_code=422
        )
    if publication_id is not None and not valid_id(publication_id):
        raise ApplicationError(
            "INVALID_ARCHIVE_PUBLICATION", "Publicación inválida.", status_code=422
        )
    end = min(cutoff, before) if before else cutoff
    compact = compact_page(
        Path(settings.resolved_gold_root), floor, end, cutoff, shift_count=shift_count
    )
    if compact is not None and publication_id in {None, compact["publication"]}:
        return compact
    latest = query_live(settings, reads=reads)
    q = (
        query_live(settings, publication_id, reads=reads)
        if publication_id != latest.snapshot.publication_id and publication_id
        else latest
    )

    def page():
        previous = q.snapshot.manifest.get("previous_publication_id")
        if end <= floor:
            return dict(
                t0=floor,
                eligible_until=cutoff,
                publication=q.snapshot.publication_id,
                previous_publication=previous,
                shifts=[],
                next_before=None,
            )
        span = timedelta(hours=SHIFT_HOURS)
        first, last = shift_page_bounds(floor, end, shift_count)
        withdrawals = (
            _rows(
                latest,
                "publication_scope_status",
                (ds.field("period_start") >= first)
                & (ds.field("period_start") < end)
                & (ds.field("reason_code").cast("string") == AR_COVERAGE_PENDING),
                [("period_start", ">=", first), ("period_start", "<", end)],
            )
            if q is not latest
            else None
        )
        projected = _project(
            q,
            end,
            now,
            archive_start=first,
            withdrawals=withdrawals,
            include_contributions=shift_count == PAGE_SHIFTS,
        )
        by_start = {hour.start: hour for hour in projected.hours}
        shifts = []
        start = first
        while start <= last:
            stop = start + span
            hours = [
                by_start[stamp]
                for i in range(SHIFT_HOURS)
                if (stamp := start + i * HOUR) in by_start
            ]
            shifts.append(
                dict(
                    start=start,
                    end=stop,
                    name=next(name for name, hour in SHIFT_STARTS if hour == start.hour),
                    partial_t0=start < floor < stop,
                    accruing=stop > cutoff,
                    hours=[hour.model_dump() for hour in hours],
                )
            )
            start = stop
        return dict(
            t0=floor,
            eligible_until=cutoff,
            publication=q.snapshot.publication_id,
            previous_publication=previous,
            shifts=shifts,
            next_before=first if first > shift_start(floor) else None,
        )

    return cache.get_or_compute(
        (
            "archive",
            q.snapshot.publication_id,
            latest.snapshot.publication_id,
            end,
            cutoff,
            floor,
            shift_count,
        ),
        page,
    )[0]


def archived_result(settings, publication, result, *, moment=None, reads=None):
    for value in (publication, result):
        if not valid_id(value):
            raise ApplicationError(
                "RESULT_NOT_FOUND", "Resultado archivado no disponible.", status_code=404
            )
    floor = live_epoch()
    now = moment or datetime.now(UTC)
    cutoff = eligible_cutoff(settings, now)
    if floor is not None:
        from .live_retention import compact_detail

        compact = compact_detail(Path(settings.resolved_gold_root), result, floor, cutoff)
        if compact is not None and compact["publication"] == publication:
            from . import defect_labels

            scope = next(iter(compact["coverage"]), {})
            identity = scope.get("evidence_reference")
            config = compact["score"].get("config_id")
            defect_labels.detail_labels(
                compact["details"],
                defect_labels.known(settings.resolved_gold_root, identity, config),
            )
            return compact
    opened = perf_counter()
    q = query_live(settings, publication, reads=reads)
    q.timings = []
    pinned_at = perf_counter()
    ensure_hour_not_withdrawn(settings, q, result, reads=reads)
    cutoff = eligible_cutoff(settings, now)
    if floor is None:
        raise ApplicationError(
            "RESULT_NOT_FOUND", "Resultado archivado no disponible.", status_code=404
        )
    if reads is None:
        return _archive_detail(q, result, floor, cutoff)
    return reads.load(
        ("archive", result, floor, cutoff),
        q,
        lambda: _archive_detail(q, result, floor, cutoff, reads=reads),
        "archive",
        opened,
        pinned_at,
    )


def _archive_detail(q, result, floor, cutoff, *, reads=None):
    field = ds.field
    score, scope = hourly_result(q, result, cutoff, floor)
    ref = score["reference_id"]
    references = {
        name: _rows(
            q, name, field("reference_id").cast("string") == ref, [("reference_id", "=", ref)]
        )
        if ref
        else []
        for name in ("mia_reference_sets", "mia_reference_values", "mia_reference_members")
    }
    config = score["config_id"]
    # Configs are immutable and addressed by the effective mathematical hash.
    config_path = q.snapshot.root / "configs" / f"{config}.json"
    configuration = read_json(config_path) if valid_id(config) and config_path.is_file() else None
    if (
        configuration is not None
        and digest([configuration.get("score"), configuration.get("catalogs")]) != config
    ):
        configuration = None
    details = result_details(q, result, score, reads=reads, scope=scope)
    return presented_detail(
        q.snapshot.publication_id, score, scope, references, details, configuration
    )


def presented_detail(publication, score, scope, references, details, configuration):
    """Shared archive payload, including partial totals and missing dependencies."""
    from .scoring import has_official_total

    missing = []
    ref = score.get("reference_id")
    if configuration is None:
        missing.append("configuration")
    if ref and not (references or {}).get("mia_reference_sets"):
        missing.append("mia_reference_sets")
    if not (details or {}).get("quality_score_components"):
        missing.append("quality_score_components")
    if not has_official_total(score.get("formula_version")):
        score = {
            **score,
            "partial_subtotal": score.get("total_penalty"),
            "total_penalty": None,
            "normalized_score": None,
            "estado_interpretacion": "partial",
        }
    return {
        "publication": publication,
        "score": score,
        "coverage": [scope] if scope else [],
        "configuration": configuration,
        "mia_references": references or {},
        "details": details or {},
        "missing": missing,
    }
