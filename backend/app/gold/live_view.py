"""Read-only projection of official Gold Live results."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from time import perf_counter
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.dataset as ds
import structlog
from deltalake.exceptions import DeltaError
from pydantic import BaseModel, Field

from app.domain.errors import ApplicationError
from app.infrastructure.cache import LruCache

from . import defect_labels
from .common import IntegrityError, canonical, digest, live_epoch, read_json
from .lanes import canonical_hour
from .live_hours import AR_COVERAGE_PENDING
from .metrics import Window
from .publications import POINTER_SCHEMA, Snapshot
from .query import Query
from .scoring import PARTIAL_FORMULA_PREFIX, SCORE_COMPONENTS, has_official_total


class Result(BaseModel):
    production: str
    line: str
    machine: int | None
    start: datetime
    cutoff: datetime | None
    state: str
    reason: str | None = None
    result_id: str | None = None
    detail_revision: str | None = None
    total_penalty: float | None = None
    normalized_score: float | None = None
    partial_subtotal: float | None = None
    evaluated_weight: float | None = None
    classification: str | None = None
    model: str | None = None
    configuration_version: str | None = None
    contributions: dict[str, float] = Field(default_factory=dict)
    component_states: dict[str, str] = Field(default_factory=dict)


def evaluation_states(contributions, reason):
    codes = set((reason or "").split(";"))
    states = {}
    for component in sorted(SCORE_COMPONENTS):
        family = component if component in {"MIA", "ZC"} else "AR"
        states[component] = (
            "READY"
            if component in contributions
            else "NOT_APPLICABLE"
            if f"{family}_NOT_APPLICABLE" in codes
            else "WAITING_DEPENDENCY"
        )
    return states


def _latest_cut(scores, production, left, right, limit):
    """Newest published slot inside the hour. An earlier official hour-end still matches."""
    chosen = None
    for row in scores:
        corte = row.get("corte")
        if (
            row.get("id_produccion") != production
            or row.get("inicio") != left
            or row.get("fin") != right
            or row.get("tipo_ventana") != "HOUR"
            or row.get("seleccion_id") != "all"
            or row.get("vigente") is False
            or corte is None
            or not left < corte <= limit
        ):
            continue
        if chosen is None or corte > chosen["corte"]:
            chosen = row
    return chosen


def presented_result(
    score, scope, production, *, floor, left, right, manifest, archive=False, provisional=False
):
    """Same hour row the live and archive readers already show."""
    began = production.get("fecha_inicio_operativo_zc") or production.get("fecha_inicio_zc")
    finished = production.get("fecha_fin_zf")
    cutoff = min(right, finished) if finished else right
    reason = (scope or {}).get("reason_code")
    matched = (
        score
        if score and score.get("corte") == cutoff and (scope or {}).get("period_end") == cutoff
        else None
    )
    official = (
        matched is not None
        and not provisional
        and has_official_total(matched.get("formula_version"))
    )
    formula = (matched or {}).get("formula_version") or ""
    subtotal = (
        matched["total_penalty"]
        if matched
        and (
            provisional
            or (
                formula.startswith(PARTIAL_FORMULA_PREFIX)
                and formula.removeprefix(PARTIAL_FORMULA_PREFIX)
            )
        )
        else None
    )
    revision = _revision(matched, scope or {}, manifest) if matched else None
    if revision and not archive:
        revision = digest([revision, _detail_operations(manifest)])
    return Result(
        production=production["id_produccion"],
        line=production.get("linea") or "",
        machine=production.get("id_maquina_fenix"),
        start=max(left, began or left, floor or left),
        cutoff=cutoff,
        state=(
            "complete"
            if official
            else "partial"
            if subtotal is not None
            else "pending"
            if matched or reason
            else "unavailable"
            if (scope or {}).get("estado") == "READY" and archive
            else "pending"
        ),
        model=production.get("codigo_modelo_botella"),
        reason=reason,
        result_id=matched["id_resultado"] if matched else None,
        detail_revision=revision,
        total_penalty=matched["total_penalty"] if matched and official else None,
        normalized_score=matched["normalized_score"] if matched and official else None,
        partial_subtotal=subtotal,
        evaluated_weight=matched.get("evaluated_weight") if matched else None,
        classification=matched["estado_interpretacion"] if matched and official else None,
    )


def _result_values(score):
    # These are publication bookkeeping and projections of the scope and production.
    return {
        key: value
        for key, value in score.items()
        if key
        not in {
            "fecha_calculo",
            "basis_publication_id",
            "revision",
            "estado",
            "motivo",
            "linea",
            "id_maquina_fenix",
            "codigo_modelo_botella",
            "vigente",
        }
    }


def _revision(score, scope, manifest):
    if not scope.get("evidence_reference"):
        return None
    return digest(
        [
            _result_values(score),
            scope["estado"],
            scope["reason_code"],
            scope["evidence_reference"],
            _detail_operations(manifest, catalog_only=True),
        ]
    )


class Hour(BaseModel):
    start: datetime
    end: datetime
    state: str
    results: list[Result]


class ActiveProduction(BaseModel):
    line: str
    machine: int
    state: str
    production: str | None = None
    model: str | None = None
    start: datetime | None = None
    zf_production: str | None = None
    zf_model: str | None = None
    zf_ambiguous: bool = False


class ProductionChange(BaseModel):
    line: str
    machine: int
    zone: str
    at: datetime
    kind: str
    before_production: str | None = None
    after_production: str | None = None
    before_model: str | None = None
    after_model: str | None = None


class LiveScores(BaseModel):
    publication_id: str
    published_at: datetime
    hours: list[Hour]
    mia_provisional: bool = True
    stale: bool
    active_productions: list[ActiveProduction] = Field(default_factory=list)
    production_changes: list[ProductionChange] = Field(default_factory=list)


def valid_id(value):
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "abcdef0123456789" for c in value)
    )


_DETAIL_TABLES = (
    "quality_score_components",
    "mia_score_details",
    "aql_score_details",
    "dar_score_details",
    "zc_score_details",
    "zc_window_bases",
    "defect_catalog",
)


def _detail_operations(manifest, *, catalog_only=False):
    from .industrial import LEGACY

    logical = ("defect_catalog",) if catalog_only else _DETAIL_TABLES
    names = set(logical) | {LEGACY.get(name, name) for name in logical}
    return sorted(
        (ref["name"], ref["operation_id"]) for ref in manifest["tables"] if ref["name"] in names
    )


def _detail_basis_key(q, start, reads, *, cached_only=False):
    from .industrial import BASES, BASES_BLOCK, BASES_URI, base_block

    manifest = q.snapshot.manifest
    ref = next(
        (row for row in manifest["tables"] if row["name"] == BASES and row["uri"] == BASES_URI),
        None,
    )
    if ref is None:
        return _detail_operations(manifest)
    block = base_block(start)
    cache_key = q.snapshot.root, ref["operation_id"], block

    def select():
        paths = q.snapshot.table(BASES).file_uris(
            file_pruning_predicate=[(BASES_BLOCK, "in", [block, "undated"])]
        )
        return digest(sorted(paths)) if len(paths) <= 512 else ref["operation_id"]

    if reads is None:
        return select()
    if cached_only:
        return reads.detail_blocks.get(cache_key)
    return reads.detail_blocks.get_or_compute(cache_key, select)[0]


class LiveReadCache:
    def __init__(self):
        self.snapshots = LruCache(3)
        self.tables = LruCache(8)
        self.details = LruCache(32)
        self.detail_blocks = LruCache(64)
        self.withdrawals = LruCache(96)
        self.labels = LruCache(4)
        self.certificates = LruCache(8)
        self.eligibility = LruCache(64)

    def snapshot(self, root, publication):
        try:
            pointer = read_json(root / "current.json") if publication is None else None
            try:
                return self._open(root, publication, pointer)
            except (OSError, ValueError, DeltaError, KeyError):
                if pointer is None:
                    raise
                current = read_json(root / "current.json")
                if current.get("publication_id") == pointer.get("publication_id"):
                    raise
                return self._open(root, None, current)
        except (OSError, ValueError, DeltaError, KeyError) as exc:
            raise ApplicationError(
                "GOLD_UNAVAILABLE",
                "La publicación Gold no está disponible o es incompatible.",
                status_code=503,
            ) from exc

    def _open(self, root, publication, pointer):
        if pointer is not None:
            publication = pointer["publication_id"]
            if (
                pointer["schema_id"] != POINTER_SCHEMA
                or pointer["manifest_uri"] != f"publications/{publication}.json"
            ):
                raise IntegrityError("Invalid current publication pointer")
        if not valid_id(publication):
            raise IntegrityError("Invalid publication identity")
        manifest_stat = (root / "publications" / f"{publication}.json").stat()
        snapshot = self.snapshots.get_or_compute(
            (root, publication, manifest_stat.st_mtime_ns, manifest_stat.st_size),
            lambda: Snapshot.open(
                root,
                publication_id=publication,
                require_gold_contract=True,
                scoped=True,
                table_cache_size=0,
                shared_tables=self.tables,
            ),
        )[0]
        if snapshot.publication_id != publication or (
            pointer is not None and snapshot.manifest["manifest_hash"] != pointer["manifest_hash"]
        ):
            raise IntegrityError("Pointer and immutable manifest differ")
        return snapshot

    def load(self, key, q, factory, kind, opened, pinned_at, *, proof=None, cached_only=False):
        start = perf_counter()
        hit = False

        def read():
            authorized_files = q.files.copy()
            q.snapshot._verify_files("hourly scope", authorized_files)
            value = factory()
            return value, tuple(q.files - authorized_files)

        try:
            identity = (q.snapshot.root, proof or q.snapshot.manifest["manifest_hash"], *key)
            if cached_only:
                cached = self.details.get(identity)
                if cached is None:
                    return None
                (value, files), hit = cached, True
            else:
                (value, files), hit = self.details.get_or_compute(
                    identity,
                    read,
                    cache_if=lambda item: (
                        len(item[1]) <= 512 and len(canonical(item[0])) <= 512 * 1024
                    ),
                )
            if hit:
                q.snapshot._verify_files("hourly detail", set(files) | q.files)
            return value
        except (OSError, IntegrityError, DeltaError) as exc:
            raise _read_error(exc) from exc
        finally:
            structlog.get_logger().info(
                "gold_hourly_detail",
                kind=kind,
                cache_hit=hit,
                snapshot_ms=round((pinned_at - opened) * 1000, 2),
                withdrawal_ms=round((start - pinned_at) * 1000, 2),
                projection_ms=round((perf_counter() - start) * 1000, 2),
                tables=q.timings,
                candidate_files=sum(row["candidate_files"] for row in q.timings),
            )


def query_live(settings, publication_id=None, *, reads=None):
    root = settings.resolved_gold_root
    return Query(
        root,
        publication_id=publication_id,
        max_rows=settings.gold_query_max_rows,
        total_rows=settings.gold_query_total_rows,
        snapshot=reads.snapshot(root, publication_id) if reads else None,
    )


def _read_error(exc):
    budget = isinstance(exc, IntegrityError) and "budget" in str(exc)
    return ApplicationError(
        "GOLD_QUERY_BUDGET" if budget else "GOLD_UNAVAILABLE",
        "La selección excede el presupuesto de lectura."
        if budget
        else "La publicación Gold no está disponible o es incompatible.",
        status_code=413 if budget else 503,
    )


def _rows(
    q,
    name,
    expression,
    pruning,
    *,
    pushdown=False,
    files=None,
    detail_components=None,
    columns=None,
):
    timings = getattr(q, "timings", None)
    budget = getattr(q, "physical_budget", None)
    started = perf_counter() if timings is not None else 0
    decoded = 0
    candidates = 0

    def count(rows):
        nonlocal decoded
        decoded += rows
        if budget is not None:
            budget(rows=rows, table=name)

    def candidate_count(files):
        nonlocal candidates
        candidates = files
        if budget is not None:
            budget(files=files, table=name)

    try:
        return q.snapshot.rows(
            name,
            expression=expression,
            file_pruning_predicate=pruning,
            max_rows=q.max_rows,
            on_scan=q.record_scan,
            pushdown=pushdown,
            detail_components=detail_components,
            **({"columns": columns, "project_before_filter": True} if columns else {}),
            **(
                {"on_decode": count, "on_candidates": candidate_count}
                if timings is not None or budget is not None
                else {}
            ),
            **(
                {"on_files": files.update}
                if files is not None
                else {"on_files": q.files.update}
                if timings is not None
                else {}
            ),
        )
    except (OSError, IntegrityError, DeltaError, pa.ArrowException) as exc:
        raise _read_error(exc) from exc
    finally:
        if timings is not None:
            timings.append(
                {
                    "table": name,
                    "ms": round((perf_counter() - started) * 1000, 2),
                    "decoded": decoded,
                    "candidate_files": candidates,
                }
            )


def live_scores(settings, cache, *, moment=None, reads=None, cached_only=False):
    now = moment or datetime.now(UTC)
    local = now.astimezone(ZoneInfo(settings.gold_live_timezone)).replace(tzinfo=None)
    open_hour = local.replace(minute=0, second=0, microsecond=0)
    q = query_live(settings, reads=reads)

    def project():
        certificates, authorization_files = {}, set()
        view = _project(
            q,
            open_hour,
            now,
            timezone=ZoneInfo(settings.gold_live_timezone),
            certificates=certificates if reads else None,
            authorization_files=authorization_files if reads else None,
            reads=reads,
        )
        if reads:
            reads.certificates.set(
                (q.snapshot.root, q.snapshot.manifest["manifest_hash"], open_hour),
                (certificates, tuple(authorization_files)),
            )
        return view

    key = (q.snapshot.manifest["manifest_hash"], open_hour)
    view = cache.get(key) if cached_only else cache.get_or_compute(key, project)[0]
    if view is None:
        return None
    return view.model_copy(update={"stale": (now - view.published_at).total_seconds() > 1200})


def _production_changes(episodes, productions, start, end):
    changes = []
    for (line, machine, zone), intervals in episodes.items():
        starts, stops = defaultdict(set), defaultdict(set)
        for production, began, finished in intervals:
            if start <= began <= end:
                starts[began].add(production)
            if finished is not None and start <= finished <= end:
                stops[finished].add(production)
        for at in starts.keys() & stops.keys():
            if len(starts[at]) != 1 or len(stops[at]) != 1 or starts[at] == stops[at]:
                continue
            # A third production still present across the boundary makes this ambiguous.
            if any(
                began < at and (finished is None or finished > at)
                for _, began, finished in intervals
            ):
                continue
            before, after = (
                productions.get(next(iter(values)), {}).get("codigo_modelo_botella")
                for values in (stops[at], starts[at])
            )
            changes.append(
                ProductionChange(
                    line=line,
                    machine=machine,
                    zone=zone,
                    at=at,
                    kind="model" if before and after and before != after else "production",
                    before_production=next(iter(stops[at])),
                    after_production=next(iter(starts[at])),
                    before_model=before,
                    after_model=after,
                )
            )
    return sorted(changes, key=lambda change: (change.at, change.line, change.machine, change.zone))


def _project(
    q,
    open_hour,
    now,
    *,
    include_contributions=True,
    archive_start=None,
    timezone=None,
    withdrawals=None,
    certificates=None,
    authorization_files=None,
    historical_changes=False,
    result_production=None,
    analysis=False,
    reads=None,
):
    start = archive_start if archive_start is not None else open_hour - timedelta(hours=7)
    live = archive_start is None
    end = open_hour + timedelta(hours=1) if live else open_hour
    local_now = (now.astimezone(timezone) if timezone is not None else now).replace(tzinfo=None)
    field = ds.field
    published_at = datetime.fromisoformat(q.snapshot.manifest["created_at"])
    presence = defaultdict(set)
    episodes = defaultdict(set)
    at = None
    if timezone is not None and archive_start is None:
        at = published_at.astimezone(timezone).replace(tzinfo=None)
        for row in _rows(
            q,
            "production_assignments",
            (field("vigente_desde") <= at)
            & (field("vigente_hasta").is_null() | (field("vigente_hasta") >= start)),
            [("vigente_desde", "<=", at), ("zona", "=", "ZC")],
            pushdown=True,
        ):
            if (
                row["zona"] == "ZC"
                and row["id_asignacion"].startswith("fenix-zc-presence:")
                and row["estado_asignacion"] == "CONFIRMED"
                and row["id_maquina_fenix"] is not None
            ):
                position = row["linea"], row["id_maquina_fenix"]
                episode = row["id_produccion"], row["vigente_desde"], row["vigente_hasta"]
                episodes[*position, "ZC"].add(episode)
                if episode[2] is None or episode[2] > at:
                    presence[position].add(episode[0])
    horizon = (field("inicio") >= start) & (field("fin") <= end)
    scope_horizon = (field("period_start") >= start) & (field("period_start") < end)
    bounded = bool(getattr(q, "physical_budget", None))
    production_filter = [("id_produccion", "=", result_production)] if result_production else []
    belongs = (
        field("id_produccion").cast("string") == result_production if result_production else None
    )
    score_filter = (
        horizon
        & (field("tipo_ventana").cast("string") == "HOUR")
        & (field("seleccion_id").cast("string") == "all")
    )
    scope_filter = scope_horizon & (field("source").cast("string") == "quality_scores")
    scores = _rows(
        q,
        "quality_scores",
        score_filter & belongs if belongs is not None else score_filter,
        [
            ("inicio", ">=", start),
            ("fin", "<=", end),
            ("tipo_ventana", "=", "HOUR"),
            *production_filter,
        ],
        files=authorization_files,
        pushdown=horizon if bounded else False,
    )
    scopes = _rows(
        q,
        "publication_scope_status",
        scope_filter & belongs if belongs is not None else scope_filter,
        [
            ("period_start", ">=", start),
            ("period_start", "<", end),
            ("source", "=", "quality_scores"),
            *production_filter,
        ],
        files=authorization_files,
        pushdown=scope_horizon if bounded else False,
    )
    active_ids = sorted({episode[0] for group in episodes.values() for episode in group})
    before_window = (
        ("fecha_inicio_zc", "<=", at) if at is not None else ("fecha_inicio_zc", "<", end)
    )
    begins = field(before_window[0])
    window_productions = (begins <= at if at is not None else begins < end) & (
        field("fecha_fin_zf").is_null() | (field("fecha_fin_zf") >= start)
    )
    productions = _rows(
        q,
        "productions",
        window_productions | field("id_produccion").cast("string").isin(active_ids)
        if active_ids
        else window_productions,
        [[before_window], [("id_produccion", "in", active_ids)]]
        if active_ids
        else (
            f"fecha_inicio_zc < CAST('{end.isoformat(sep=' ')}' AS TIMESTAMP(6)) AND "
            f"(fecha_fin_zf IS NULL OR fecha_fin_zf >= "
            f"CAST('{start.isoformat(sep=' ')}' AS TIMESTAMP(6)))"
            if bounded
            else [before_window]
        ),
        pushdown=not active_ids,
        files=authorization_files,
    )
    by_id = {p["id_produccion"]: p for p in productions}
    if historical_changes:
        for production in productions:
            if (
                production["estado_dato"] == "VALID"
                and production["id_maquina_fenix"] is not None
                and production["fecha_inicio_zf"] is not None
            ):
                episodes[production["linea"], production["id_maquina_fenix"], "ZF"].add(
                    (
                        production["id_produccion"],
                        production["fecha_inicio_zf"],
                        production["fecha_fin_zf"],
                    )
                )
    cold = defaultdict(list)
    if at is not None:
        for p in productions:
            began, ended = p.get("fecha_inicio_zf"), p.get("fecha_fin_zf")
            if (
                p.get("estado_dato") == "VALID"
                and p.get("id_maquina_fenix") is not None
                and began is not None
                and began <= at
            ):
                position = p["linea"], p["id_maquina_fenix"]
                episodes[*position, "ZF"].add((p["id_produccion"], began, ended))
                if ended is None or at < ended:
                    cold[position].append(p)
    active = []
    for line, machine in sorted(presence.keys() | cold.keys()):
        identities = presence.get((line, machine), ())
        zf = cold.get((line, machine), ())
        cold_owner = zf[0] if len(zf) == 1 else {}
        identity = next(iter(identities)) if len(identities) == 1 else None
        row = by_id.get(identity)
        active.append(
            ActiveProduction(
                line=line,
                machine=machine,
                state="ambiguous" if len(identities) > 1 else "active" if row else "unavailable",
                production=identity,
                model=row.get("codigo_modelo_botella") if row else None,
                start=row.get("fecha_inicio_operativo_zc") or row.get("fecha_inicio_zc")
                if row
                else None,
                zf_production=cold_owner.get("id_produccion"),
                zf_model=cold_owner.get("codigo_modelo_botella"),
                zf_ambiguous=len(zf) > 1,
            )
        )
    lookup = {r["id_resultado"]: r for r in scores if r.get("vigente") is not False}
    states = {r["scope_id"]: r for r in scopes}
    withdrawn_ids = {row["scope_id"] for row in (withdrawals or ()) if row["scope_id"] in lookup}
    if withdrawals:
        states.update((r["scope_id"], r) for r in withdrawals)
        for row in withdrawals:
            lookup.pop(row["scope_id"], None)
    by_window = defaultdict(list)
    for score in lookup.values():
        by_window[score["id_produccion"], score["inicio"]].append(score)
    floor = live_epoch()
    hours = []
    for i in range((end - start) // timedelta(hours=1)):
        left = start + timedelta(hours=i)
        right = left + timedelta(hours=1)
        is_open = live and left == open_hour
        before = floor is not None and right <= floor
        results = []
        owners, ambiguous = canonical_hour(productions, left, right) if not before else ({}, {})
        for production in owners.values():
            identity = production["id_produccion"]
            began = production.get("fecha_inicio_operativo_zc") or production["fecha_inicio_zc"]
            finished = production["fecha_fin_zf"]
            cutoff = min(right, finished) if finished else right
            if began is None or began >= right or cutoff <= left:
                continue
            key = Window(identity, "HOUR", left, right, cutoff).identity
            # A withdrawn score leaves lookup. A slot that was not invalidated stays visible.
            limit = min(cutoff, local_now) if is_open else cutoff
            chosen = _latest_cut(by_window.get((identity, left), ()), identity, left, right, limit)
            if is_open and chosen is None:
                continue
            projected = presented_result(
                chosen,
                states.get(chosen["id_resultado"] if chosen is not None else key, {}),
                production,
                floor=floor,
                left=left,
                right=chosen["corte"] if chosen is not None else right,
                manifest=q.snapshot.manifest,
                archive=archive_start is not None,
                provisional=not is_open and chosen is not None and chosen["corte"] < cutoff,
            )
            if analysis:
                invalidated = (chosen is None and key in withdrawn_ids) or (
                    projected.result_id in withdrawn_ids
                )
                if invalidated:
                    projected.state = "withdrawn"
                elif projected.result_id:
                    projected.configuration_version = chosen["config_id"]
            results.append(projected)
            if certificates is not None and projected.result_id:
                certificates[projected.result_id] = (
                    chosen,
                    states.get(projected.result_id, {}),
                    [],
                )
        for (line, machine), candidates in ambiguous.items():
            if is_open:
                continue
            results.append(
                Result(
                    production="",
                    line=candidates[0].get("linea") or line,
                    machine=machine,
                    start=left,
                    cutoff=None,
                    state="pending",
                    reason="HOURLY_HANDOVER_AMBIGUOUS",
                )
            )
        hours.append(
            Hour(
                start=left,
                end=right,
                state="open" if is_open else "before_t0" if before else "closed",
                results=results,
            )
        )
    if include_contributions:
        results = {
            row.result_id: row
            for hour in hours
            for row in hour.results
            if row.result_id is not None
        }
        if results:
            result_ids = sorted(results)
            components = _rows(
                q,
                "quality_score_components",
                field("id_resultado").cast("string").isin(result_ids),
                [("id_resultado", "in", result_ids)],
                files=authorization_files,
            )
            for component in components:
                result_id = component["id_resultado"]
                results[result_id].contributions[component["componente"]] = component[
                    "contribucion"
                ]
                if certificates is not None:
                    certificates[result_id][2].append(component)
        if live and certificates:
            for identity, (score, scope, parts) in certificates.items():
                row = results[identity]
                if row.detail_revision:
                    row.detail_revision = digest(
                        [
                            _revision(score, scope, q.snapshot.manifest),
                            _detail_basis_key(q, score["inicio"], reads),
                            sorted(parts, key=lambda part: part["componente"]),
                        ]
                    )
        for hour in hours:
            for row in hour.results:
                row.component_states = evaluation_states(row.contributions, row.reason)
    return LiveScores(
        publication_id=q.snapshot.publication_id,
        published_at=published_at,
        hours=hours,
        stale=(now - published_at).total_seconds() > 1200,
        active_productions=active,
        production_changes=(
            _production_changes(
                episodes, by_id, max(start, floor or start), min(at, open_hour + timedelta(hours=1))
            )
            if at is not None
            else _production_changes(episodes, by_id, max(start, floor or start), open_hour)
            if historical_changes
            else []
        ),
    )


def detail(settings, publication, result, *, reads=None, moment=None, cached_only=False):
    if not valid_id(publication):
        raise ApplicationError("GOLD_UNAVAILABLE", "Publicación Gold inválida.", status_code=404)
    if not valid_id(result):
        raise _result_unavailable()
    opened = perf_counter()
    snapshots = reads if reads is not None else LiveReadCache()
    q = query_live(settings, reads=snapshots)
    if q.snapshot.publication_id != publication:
        # Validate the requested pin's manifest, but use the current entitlement and
        # details. Live result IDs identify a production/hour, not an immutable cut.
        # Old table files can already have been reclaimed by retention.
        query_live(settings, publication, reads=snapshots)
    q.timings = []
    pinned_at = perf_counter()
    now = moment or datetime.now(UTC)
    local_now = now.astimezone(ZoneInfo(settings.gold_live_timezone)).replace(tzinfo=None)
    right = local_now.replace(
        minute=0,
        second=0,
        microsecond=0,
    )
    floor = live_epoch()
    left = right - timedelta(hours=7)

    def authorized(query):
        identity = (query.snapshot.root, query.snapshot.manifest["manifest_hash"], right)
        if reads is None:
            score, scope = hourly_result(query, result, right, floor, left=left, live_cut=local_now)
            return score, scope, None
        panel = reads.certificates.get(identity)
        if panel is not None and result in panel[0]:
            certificates, files = panel
            certificate = certificates[result]
            score, scope, components = certificate
            if (
                (floor is not None and score["fin"] <= floor)
                or score["corte"] > local_now
                or scope.get("period_start") != score["inicio"]
                or not scope.get("evidence_reference")
            ):
                raise _result_unavailable()
            query.files.update(files)
            return score, scope, components

        key = (*identity, floor, result)

        def verify():
            score, scope = hourly_result(query, result, right, floor, left=left, live_cut=local_now)
            return score, scope, tuple(query.files)

        if cached_only:
            cached = reads.eligibility.get(key)
            if cached is None:
                return None
            score, scope, files = cached
        else:
            (score, scope, files), _ = reads.eligibility.get_or_compute(
                key,
                verify,
                cache_if=lambda item: len(item[2]) <= 512,
            )
        if score["corte"] > local_now:
            raise _result_unavailable()
        query.files.update(files)
        return score, scope, None

    certificate = authorized(q)
    if certificate is None:
        return None
    score, scope, components = certificate
    revision = _revision(score, scope, q.snapshot.manifest)
    if cached_only and len(q.files) > 512:
        return None
    # Per-hour Parquet identities avoid invalidating cached details when an
    # unrelated hour changes. Components must be certified for the same pin.
    basis = _detail_basis_key(q, score["inicio"], reads, cached_only=cached_only)
    if cached_only and basis is None:
        return None
    component_proof = (
        sorted(components, key=lambda part: part["componente"])
        if components is not None
        else _detail_operations(q.snapshot.manifest)
    )
    proof = digest([revision, scope, basis, component_proof]) if revision else None

    def load():
        rows = result_details(q, result, score, reads=reads, components=components, scope=scope)
        rows["traceability"] = [
            {
                **scope,
                "config_id": score["config_id"],
                "reference_id": score["reference_id"],
                "formula_version": score["formula_version"],
            }
        ]
        return rows

    if reads is None:
        return load()
    return reads.load(
        ("live", result, right, floor),
        q,
        load,
        "live",
        opened,
        pinned_at,
        proof=proof,
        cached_only=cached_only,
    )


def _result_unavailable():
    return ApplicationError("RESULT_NOT_FOUND", "Resultado horario no disponible.", status_code=404)


def _by_key(q, name, field, value, **options):
    return _rows(q, name, ds.field(field).cast("string") == value, [(field, "=", value)], **options)


def hourly_result(q, result, right, floor, *, left=None, live_cut=None):
    field = ds.field
    scope_filter = (field("scope_id").cast("string") == result) & (
        field("source").cast("string") == "quality_scores"
    )
    dimensions = [("scope_id", "=", result), ("source", "=", "quality_scores")]
    end_limit = right + timedelta(hours=1) if live_cut is not None else right
    if left is not None:
        scope_filter &= (field("period_start") >= left) & (field("period_start") < end_limit)
        dimensions.extend([("period_start", ">=", left), ("period_start", "<", end_limit)])
    scopes = _rows(q, "publication_scope_status", scope_filter, dimensions)
    if (
        len(scopes) != 1
        or scopes[0]["source"] != "quality_scores"
        or not scopes[0]["id_produccion"]
    ):
        raise _result_unavailable()
    scope = scopes[0]
    production_id = scope["id_produccion"]
    cutoff = scope["period_end"]
    if cutoff is None:
        raise _result_unavailable()
    scores = _rows(
        q,
        "quality_scores",
        (field("id_resultado").cast("string") == result)
        & (field("id_produccion").cast("string") == production_id)
        & (field("corte") == cutoff),
        [
            ("id_produccion", "=", production_id),
            ("id_resultado", "=", result),
            ("corte", "=", cutoff),
        ],
    )
    if len(scores) != 1:
        raise _result_unavailable()
    score = scores[0]
    start, end, cutoff = (score[key] for key in ("inicio", "fin", "corte"))
    if (
        end > end_limit
        or score.get("vigente") is False
        or (live_cut is not None and cutoff > live_cut)
        or (floor is not None and end <= floor)
        or (left is not None and start < left)
        or score["tipo_ventana"] != "HOUR"
        or score["seleccion_id"] != "all"
    ):
        raise _result_unavailable()
    if scope["period_end"] != cutoff or (
        left is not None and (scope["period_start"] != start or not scope.get("evidence_reference"))
    ):
        raise _result_unavailable()
    if left is not None:
        productions = _rows(
            q,
            "productions",
            (field("fecha_inicio_zc") < end)
            & (field("fecha_fin_zf").is_null() | (field("fecha_fin_zf") > start)),
            [("fecha_inicio_zc", "<", end)],
            pushdown=True,
        )
        owners, _ = canonical_hour(productions, start, end)
        production = owners.get(score["id_produccion"])
        if (
            production is None
            or start != end - timedelta(hours=1)
            or not start < cutoff <= min(end, production["fecha_fin_zf"] or end)
            or result != Window(score["id_produccion"], "HOUR", start, end, cutoff).identity
        ):
            raise _result_unavailable()
    return score, scope


def ensure_hour_not_withdrawn(settings, pinned, result, *, reads=None):
    latest = query_live(settings, reads=reads)
    if latest.snapshot.publication_id == pinned.snapshot.publication_id:
        return

    def is_withdrawn():
        return any(
            AR_COVERAGE_PENDING in (row["reason_code"] or "").split(";")
            for row in _by_key(latest, "publication_scope_status", "scope_id", result)
        )

    withdrawn = (
        reads.withdrawals.get_or_compute(
            (latest.snapshot.root, latest.snapshot.manifest["manifest_hash"], result), is_withdrawn
        )[0]
        if reads
        else is_withdrawn()
    )
    if withdrawn:
        raise ApplicationError(
            "RESULT_NOT_FOUND", "Cierre horario pendiente de cobertura AR.", status_code=404
        )


_DETAIL_KINDS = {
    "mia_score_details": {"MIA"},
    "aql_score_details": {"Critico", "Grave", "Mayor", "Menor", "Leve"},
    "dar_score_details": {"DAR"},
    "zc_score_details": {"ZC"},
}


def _packed_details(q, result, score, parts):
    from .industrial import (
        BASES,
        BASES_BLOCK,
        COMPONENT_VALUES,
        DETAIL_COMPONENTS,
        base_block,
        component_key,
        component_values,
    )
    from .schemas import SCHEMAS

    active = {row["componente"] for row in parts}
    kinds = [name for name, codes in _DETAIL_KINDS.items() if active & codes]
    tables = {name: [] for name in _DETAIL_KINDS}
    if not kinds:
        return tables
    fields = {name: SCHEMAS[name].names for name in kinds}
    columns = list(dict.fromkeys(["base_kind", *(key for name in kinds for key in fields[name])]))
    rows = _rows(
        q,
        BASES,
        (ds.field("id_resultado").cast("string") == result)
        & ds.field("base_kind").cast("string").isin(kinds),
        [
            ("id_resultado", "=", result),
            ("base_kind", "in", kinds),
            (BASES_BLOCK, "in", [base_block(score["inicio"]), "undated"]),
        ],
        columns=columns,
    )
    values = component_values(parts)
    for row in rows:
        kind = row["base_kind"]
        if kind in DETAIL_COMPONENTS and any(row[key] is None for key in COMPONENT_VALUES):
            component = values.get(component_key(kind, row))
            if component is None:
                raise IntegrityError(f"{kind}: compact detail has no accredited score component")
            for key, value in zip(COMPONENT_VALUES, component, strict=True):
                if row[key] is None:
                    row[key] = value
        tables[kind].append({key: row[key] for key in fields[kind]})
    return tables


def _labels_for(q, score, scope, reads):
    manifest = getattr(q.snapshot, "manifest", None)
    if manifest and not any(ref["name"] == "defect_catalog" for ref in manifest["tables"]):
        source = (scope or {}).get("evidence_reference")
        config = score.get("config_id")

        def load():
            return defect_labels.known(q.snapshot.root, source, config)

        if reads is not None:
            return reads.labels.get_or_compute((q.snapshot.root, source, config), load)[0]
        return load()

    def legacy():
        groups = defaultdict(set)
        for row in _rows(q, "defect_catalog", None, None):
            label = (row["descripcion"] or row["descripcion_corta"] or "").strip()
            if label:
                groups[row["espacio_codigo"], row["codigo"]].add(label)
        return {key: next(iter(names)) for key, names in groups.items() if len(names) == 1}

    if reads is not None and manifest:
        catalog = next(ref for ref in manifest["tables"] if ref["name"] == "defect_catalog")
        return reads.labels.get_or_compute((q.snapshot.root, catalog["operation_id"]), legacy)[0]
    return legacy()


def result_details(q, result, score, *, reads=None, components=None, scope=None):
    from .industrial import BASES, BASES_URI

    parts = (
        _by_key(q, "quality_score_components", "id_resultado", result)
        if components is None
        else components
    )
    active = {row["componente"] for row in parts}
    manifest = getattr(q.snapshot, "manifest", None)
    packed = manifest and any(
        ref["name"] == BASES and ref["uri"] == BASES_URI for ref in manifest["tables"]
    )
    tables = (
        _packed_details(q, result, score, parts)
        if packed
        else {
            name: (
                _by_key(q, name, "id_resultado", result, detail_components=parts)
                if components is None or active & codes
                else []
            )
            for name, codes in _DETAIL_KINDS.items()
        }
    )
    tables["quality_score_components"] = parts
    if tables["mia_score_details"] or any(
        row["top_defect_code"] is not None for row in tables["aql_score_details"]
    ):
        defect_labels.detail_labels(tables, _labels_for(q, score, scope, reads))
    if tables["zc_score_details"]:
        ids = sorted({row["basis_reference"] for row in tables["zc_score_details"]})
        by_id = defaultdict(list)
        for basis in _zc_detail_bases(q, score, ids):
            by_id[basis["id_base_zc"]].append(basis)
        for row in tables["zc_score_details"]:
            bases = by_id[row["basis_reference"]]
            # Counts are only meaningful when the referenced basis covers all samples.
            if len(bases) == 1 and bases[0]["muestras"] == row["muestras"]:
                row.update(theoretical_count=bases[0]["teoricos"], actual_count=bases[0]["rueda"])
    return tables


def _zc_detail_bases(q, score, ids):
    # zc_bases() writes the same Window as the score. The id remains the exact
    # key; the independent window dimensions let Delta skip unrelated files.
    dimensions = [
        (key, "=", score[key]) for key in ("inicio", "fin", "corte", "tipo_ventana", "seleccion_id")
    ]
    expression = ds.field("id_base_zc").cast("string").isin(ids)
    for key, _, value in dimensions:
        field = ds.field(key)
        expression = expression & (
            (field.cast("string") if isinstance(value, str) else field) == value
        )
    from .industrial import BASES, BASES_BLOCK, BASES_URI, base_block

    manifest = getattr(q.snapshot, "manifest", None)
    if manifest and any(
        ref["name"] == BASES and ref["uri"] == BASES_URI for ref in manifest["tables"]
    ):
        dimensions.append((BASES_BLOCK, "in", [base_block(score["inicio"]), "undated"]))
    return _rows(q, "zc_window_bases", expression, [*dimensions, ("id_base_zc", "in", ids)])
