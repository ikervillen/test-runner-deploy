from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from threading import Event
from time import thread_time
from typing import TypeVar

from starlette import status

from app.api.errors import ApplicationError

from .metrics import OperationalMetrics
from .query_work import QueryWork, active_query

T = TypeVar("T")


class ScoreQueryExecutor:
    """Protege el backend de calculos Polars simultaneos sin cancelar hilos activos."""

    def __init__(
        self,
        *,
        max_concurrency: int,
        queue_timeout_seconds: float,
        execution_timeout_seconds: float,
        metrics: OperationalMetrics,
    ) -> None:
        self._max_concurrency = max_concurrency
        self._active = 0
        self._analytical_active = False
        self._analytical_waiters: deque[object] = deque()
        self._interactive = 0
        self._available = asyncio.Event()
        self._queue_timeout_seconds = queue_timeout_seconds
        self._execution_timeout_seconds = execution_timeout_seconds
        self._metrics = metrics

    @property
    def can_prefetch(self) -> bool:
        return (
            not self._interactive
            and not self._analytical_active
            and not self._analytical_waiters
            and self._active < self._max_concurrency - 1
        )

    async def _acquire(self, *, low_priority: bool) -> None:
        ticket = object()
        if low_priority:
            self._analytical_waiters.append(ticket)
        else:
            self._interactive += 1
        try:
            async with asyncio.timeout(self._queue_timeout_seconds):
                limit = max(1, self._max_concurrency - 1) if low_priority else self._max_concurrency
                while self._active >= limit or (
                    low_priority
                    and (
                        self._interactive
                        or self._analytical_active
                        or self._analytical_waiters[0] is not ticket
                    )
                ):
                    self._available.clear()
                    await self._available.wait()
                self._active += 1
                if low_priority:
                    self._analytical_active = True
        finally:
            if low_priority:
                self._analytical_waiters.remove(ticket)
            else:
                self._interactive -= 1
            self._available.set()

    async def execute(self, operation: Callable[[], T], *, low_priority: bool = False) -> T:
        try:
            await self._acquire(low_priority=low_priority)
        except TimeoutError as error:
            self._metrics.score_query_rejected("capacity_rejected")
            raise ApplicationError(
                "SCORE_QUERY_CAPACITY_REACHED",
                "El servidor esta procesando el maximo de consultas de calidad. "
                "Intentalo de nuevo.",
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            ) from error

        self._metrics.score_query_started()
        stop = Event()

        def run() -> T:
            token = active_query.set(QueryWork(stop, low_priority, thread_time()))
            try:
                return operation()
            finally:
                active_query.reset(token)

        task = asyncio.create_task(asyncio.to_thread(run))
        limit = (
            min(self._execution_timeout_seconds, 14)
            if low_priority
            else self._execution_timeout_seconds
        )
        try:
            response = await asyncio.wait_for(asyncio.shield(task), timeout=limit)
        except TimeoutError as error:
            stop.set()
            task.add_done_callback(
                lambda completed: self._release_after_timeout(completed, low_priority)
            )
            self._metrics.score_query_rejected("timeout")
            raise ApplicationError(
                "SCORE_QUERY_TIMEOUT",
                "La consulta de calidad ha superado el tiempo maximo permitido.",
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                details={"timeout_seconds": limit},
            ) from error
        except asyncio.CancelledError:
            stop.set()
            task.add_done_callback(
                lambda completed: self._release_after_timeout(
                    completed, low_priority, "cancelled_completed"
                )
            )
            self._metrics.score_query_rejected("cancelled")
            raise
        except Exception:
            self._release(low_priority)
            self._metrics.score_query_finished("error")
            raise
        else:
            self._release(low_priority)
            cache_hit = getattr(getattr(response, "meta", None), "cache_hit", None)
            self._metrics.score_query_finished("success", cache_hit=cache_hit)
            return response

    def _release_after_timeout(
        self, task: asyncio.Task[object], low_priority: bool, outcome: str = "timeout_completed"
    ) -> None:
        with suppress(asyncio.CancelledError, Exception):
            task.exception()
        self._release(low_priority)
        self._metrics.score_query_finished(outcome)

    def _release(self, low_priority: bool) -> None:
        self._active -= 1
        if low_priority:
            self._analytical_active = False
        self._available.set()
