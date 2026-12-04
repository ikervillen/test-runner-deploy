"""Cooperative cancellation and a per-request budget for analytical Delta reads."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Event
from time import monotonic, thread_time

from app.domain.errors import ApplicationError

_ANALYTICAL_BYTES = 192 * 1024**2
_ANALYTICAL_CPU_SECONDS = 8.0
_ANALYTICAL_WALL_SECONDS = 12.0


@dataclass
class QueryWork:
    stop: Event
    analytical: bool
    cpu_start: float
    decoded_bytes: int = 0
    started: float = field(default_factory=monotonic)


active_query: ContextVar[QueryWork | None] = ContextVar("gold_query_work", default=None)


def query_checkpoint(decoded_bytes: int = 0, table: str | None = None) -> None:
    work = active_query.get()
    if work is None:
        return
    if work.stop.is_set():
        raise ApplicationError("SCORE_QUERY_CANCELLED", "Consulta cancelada.", status_code=499)
    if not work.analytical:
        return
    work.decoded_bytes += decoded_bytes
    exhausted = []
    if work.decoded_bytes > _ANALYTICAL_BYTES:
        exhausted.append("bytes")
    if thread_time() - work.cpu_start > _ANALYTICAL_CPU_SECONDS:
        exhausted.append("cpu")
    if monotonic() - work.started > _ANALYTICAL_WALL_SECONDS:
        exhausted.append("time")
    if exhausted:
        raise ApplicationError(
            "ANALYTICAL_QUERY_BUDGET",
            "El lote ha alcanzado su presupuesto de análisis.",
            status_code=413,
            details={
                "table": table,
                "exhausted": exhausted,
                "decoded_bytes": work.decoded_bytes,
            },
        )
