"""Explicit Gold application wiring; legacy remains a separate selectable backend."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal

import structlog
from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.api.auth import require_role
from app.api.errors import register_exception_handlers
from app.api.lifespan import lifespan
from app.api.middleware import AuthenticationMiddleware, RequestContextMiddleware
from app.api.routes import health
from app.api.routes.customer_score import router as score_router
from app.config import Settings
from app.infrastructure.cache import LruCache
from app.infrastructure.metrics import OperationalMetrics
from app.infrastructure.operations import ScoreQueryExecutor
from app.schemas.api import CatalogResponse
from app.schemas.customer_quality import CustomerQualityRequest, CustomerQualityResponse
from app.schemas.customer_score import CustomerScoreRequest, CustomerScoreResponse

from .coverage import coverage_status
from .live_archive import analysis_bounds, analysis_page, archive, archived_result
from .live_delivery import LiveDelivery
from .live_view import LiveReadCache, LiveScores, detail, live_scores
from .score_policy_api import register_score_policy
from .service import GoldService


class ScoreUseCase:
    def __init__(self, service: GoldService) -> None:
        self.execute = service.score


def create_gold_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def gold_lifespan(application):
        async with lifespan(application):
            try:
                yield
            finally:
                await delivery.close()

    app = FastAPI(
        title="Calidad de producción API",
        version="0.2.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=gold_lifespan,
    )
    app.state.settings = settings
    app.state.logger = structlog.get_logger()
    app.state.operational_metrics = OperationalMetrics()
    app.state.score_query_executor = ScoreQueryExecutor(
        max_concurrency=settings.score_query_max_concurrency,
        queue_timeout_seconds=settings.score_query_queue_timeout_seconds,
        execution_timeout_seconds=settings.score_query_timeout_seconds,
        metrics=app.state.operational_metrics,
    )
    service = GoldService(settings)
    history = GoldService(settings, history=True)
    live_cache: LruCache[tuple, LiveScores] = LruCache(8)
    archive_cache: LruCache[tuple, dict] = LruCache(16)
    history_cache: LruCache[tuple, dict] = LruCache(24)
    live_reads = LiveReadCache()
    delivery = LiveDelivery(app.state.score_query_executor, settings, live_reads)

    def load_detail(publication, result, *, cached_only=False):
        return detail(settings, publication, result, reads=live_reads, cached_only=cached_only)

    @app.get("/api/live/events")
    async def live_events():
        return StreamingResponse(
            delivery.events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/live/version")
    async def live_version():
        delivery.start_observer()
        return JSONResponse({"revision": delivery.version}, headers={"Cache-Control": "no-store"})

    app.state.gold_service = service
    app.state.calculate_customer_score = ScoreUseCase(service)
    app.add_middleware(AuthenticationMiddleware)
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)
    register_score_policy(app, settings, live_reads, delivery)
    app.include_router(score_router, prefix="/api")
    app.add_api_route("/api/metrics", health.metrics, include_in_schema=False)

    @app.get("/api/health")
    async def live() -> dict[str, Any]:
        return {"status": "ok", "data_root_available": settings.resolved_gold_root.is_dir()}

    @app.get("/api/ready")
    async def ready() -> JSONResponse:
        try:
            q = await asyncio.to_thread(service.query)
            return JSONResponse(
                {
                    "status": "ready",
                    "data_version": q.snapshot.publication_id,
                    "missing_resources": [],
                }
            )
        except Exception as exc:
            app.state.logger.warning("gold_readiness_failed", error_type=type(exc).__name__)
            return JSONResponse(
                status_code=503,
                content={
                    "status": "degraded",
                    "data_version": None,
                    "missing_resources": ["publicacion Gold compatible"],
                },
            )

    @app.get("/api/catalog", response_model=CatalogResponse)
    async def catalog() -> CatalogResponse:
        result: CatalogResponse = await app.state.score_query_executor.execute(service.catalog)
        return result

    @app.post("/api/customer-quality/query", response_model=CustomerQualityResponse)
    async def quality(payload: CustomerQualityRequest) -> CustomerQualityResponse:
        return await asyncio.to_thread(service.quality, payload)

    @app.get("/api/live/scores", response_model=LiveScores)
    async def read_live(request: Request) -> LiveScores:
        panel = await delivery.run(
            ("panel",),
            lambda: live_scores(settings, live_cache, reads=live_reads),
            light=True,
            cached=lambda: live_scores(settings, live_cache, reads=live_reads, cached_only=True),
            request=request,
        )
        delivery.offer(panel, load_detail)
        return panel

    @app.get("/api/live/scores/{publication}/{result}")
    async def read_detail(publication: str, result: str, request: Request) -> dict[str, Any]:
        return await delivery.run(
            ("detail", publication, result),
            lambda: load_detail(publication, result),
            cached=lambda: load_detail(publication, result, cached_only=True),
            request=request,
        )

    @app.get("/api/live/archive")
    async def live_archive(
        request: Request,
        before: datetime | None = None,
        publication: str | None = None,
        shifts: Literal["6", "21"] = "6",
    ) -> dict[str, Any]:
        return await delivery.run(
            ("archive", before, publication, shifts),
            lambda: archive(
                settings,
                archive_cache,
                before,
                publication_id=publication,
                reads=live_reads,
                shift_count=int(shifts),
            ),
            request=request,
        )

    @app.get("/api/live/archive/analysis/bounds")
    async def historical_bounds() -> dict[str, Any]:
        return analysis_bounds(settings)

    @app.get("/api/live/archive/analysis")
    async def historical_analysis(
        request: Request,
        after: datetime,
        before: datetime,
        hours: int = Query(default=24, ge=1, le=48),
        publication: str | None = None,
        production: str | None = Query(default=None, max_length=256),
    ) -> dict[str, Any]:
        return await delivery.run(
            ("history-analysis", after, before, hours, publication, production),
            lambda: analysis_page(
                settings,
                history_cache,
                after,
                before,
                hours,
                publication,
                reads=live_reads,
                production=production,
            ),
            low_priority=True,
            request=request,
        )

    @app.get("/api/live/archive/{publication}/{result}")
    async def live_archive_detail(
        publication: str, result: str, request: Request
    ) -> dict[str, Any]:
        return await delivery.run(
            ("archive-detail", publication, result),
            lambda: archived_result(settings, publication, result, reads=live_reads),
            request=request,
        )

    @app.get("/api/history/catalog", response_model=CatalogResponse)
    async def history_catalog() -> CatalogResponse:
        return await app.state.score_query_executor.execute(history.catalog, low_priority=True)

    @app.post("/api/history/customer-score/query", response_model=CustomerScoreResponse)
    async def history_score(
        payload: CustomerScoreRequest, request: Request
    ) -> CustomerScoreResponse:
        if payload.score_config_override is not None:
            require_role(request, settings.auth_manager_role)
        return await app.state.score_query_executor.execute(
            lambda: history.score(payload), low_priority=True
        )

    @app.post("/api/history/customer-quality/query", response_model=CustomerQualityResponse)
    async def history_quality(payload: CustomerQualityRequest) -> CustomerQualityResponse:
        return await app.state.score_query_executor.execute(
            lambda: history.quality(payload), low_priority=True
        )

    @app.get("/api/gold/status")
    async def availability(request: Request) -> dict[str, Any]:
        def read() -> dict[str, Any]:
            q = service.query()
            rows = q.rows("publication_scope_status")
            return {
                "publication_id": q.snapshot.publication_id,
                "created_at": q.snapshot.manifest["created_at"],
                "states": dict(Counter(r["estado"] for r in rows)),
                "pending_reasons": dict(
                    Counter(r["reason_code"] for r in rows if r["reason_code"])
                ),
                "coverage": coverage_status(rows),
            }

        return await asyncio.to_thread(read)

    return app
