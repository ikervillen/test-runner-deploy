"""Coalesce Live reads before admission and notify clients from a shared observer."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from typing import TypeVar
from zoneinfo import ZoneInfo

from deltalake.exceptions import DeltaError
from starlette.requests import Request
from structlog import get_logger

from app.domain.errors import ApplicationError

from .common import IntegrityError, digest
from .industrial import LEGACY
from .live_archive import eligible_cutoff
from .live_view import LiveScores

T = TypeVar("T")
_LIVE_TABLES = frozenset(
    {
        "quality_scores",
        "publication_scope_status",
        "quality_score_components",
        "productions",
        "production_assignments",
        "defect_catalog",
        "mia_score_details",
        "aql_score_details",
        "dar_score_details",
        "zc_score_details",
        "zc_window_bases",
    }
)
_ARCHIVE_TABLES = _LIVE_TABLES - {"production_assignments"}


class LiveDelivery:
    def __init__(self, executor, settings, reads):
        self.executor, self.settings, self.reads = executor, settings, reads
        self.inflight: dict[tuple, asyncio.Task] = {}
        self.waiters: Counter[asyncio.Task] = Counter()
        self.analytical: set[asyncio.Task] = set()
        self.warm_task: asyncio.Task | None = None
        self.observer: asyncio.Task | None = None
        self.targets: list[tuple[str, str, str]] = []
        self.attempted: set[str] = set()
        self.version: dict | None = None
        self.changed = asyncio.Event()

    async def run(
        self,
        key: tuple,
        operation: Callable[[], T],
        *,
        low_priority=False,
        light=False,
        cached: Callable[[], T | None] | None = None,
        request: Request | None = None,
    ) -> T:
        task = self.inflight.get(key)
        if task is None:
            if (not light and len(self.inflight) >= 64) or (
                low_priority and len(self.analytical) >= 8
            ):
                raise ApplicationError(
                    "SCORE_QUERY_CAPACITY_REACHED",
                    "Capacidad de consulta agotada.",
                    status_code=429,
                )

            async def read():
                if cached is not None:
                    value = await asyncio.to_thread(cached)
                    if value is not None:
                        return value
                elif light:
                    return await asyncio.to_thread(operation)
                return await self.executor.execute(operation, low_priority=low_priority)

            task = asyncio.create_task(read())
            self.inflight[key] = task
            if low_priority:
                self.analytical.add(task)

            def done(completed):
                self.analytical.discard(completed)
                if self.inflight.get(key) is completed:
                    self.inflight.pop(key, None)
                with suppress(asyncio.CancelledError, Exception):
                    completed.exception()

            task.add_done_callback(done)
        self.waiters[task] += 1
        monitor = None
        try:
            if request is not None:

                async def disconnect():
                    while not await request.is_disconnected():
                        await asyncio.sleep(0.1)

                monitor = asyncio.create_task(disconnect())
                completed_tasks, _ = await asyncio.wait(
                    (task, monitor), return_when=asyncio.FIRST_COMPLETED
                )
                if monitor in completed_tasks and not task.done():
                    raise ApplicationError(
                        "SCORE_QUERY_CANCELLED", "Consulta cancelada.", status_code=499
                    )
            return await asyncio.shield(task)
        finally:
            if monitor is not None:
                monitor.cancel()
            self.waiters[task] -= 1
            if not self.waiters[task]:
                del self.waiters[task]
                if not task.done():
                    if self.inflight.get(key) is task:
                        self.inflight.pop(key, None)
                    task.cancel()

    def offer(self, panel: LiveScores, load):
        # A stable revision is attempted once while visible. Uncertified or
        # stale rows remain available through an explicit interactive request.
        ranked = {"bad": 0, "critical": 0, "observed": 1}
        rows = (
            [
                row
                for hour in panel.hours
                if hour.state == "closed"
                for row in hour.results
                if row.result_id
                and row.detail_revision
                and row.total_penalty is not None
                and row.classification in ranked
            ]
            if not panel.stale
            else []
        )
        rows.sort(key=lambda row: row.cutoff or row.start, reverse=True)
        rows.sort(key=lambda row: ranked.get(row.classification or "", 2))
        self.targets = [
            (panel.publication_id, row.result_id, row.detail_revision)
            for row in rows[:20]
            if row.result_id is not None and row.detail_revision is not None
        ]
        self.attempted.intersection_update(rev for _, _, rev in self.targets)
        if self.targets and (self.warm_task is None or self.warm_task.done()):
            self.warm_task = asyncio.create_task(self._warm(load))

    async def _warm(self, load):
        try:
            while target := next((t for t in self.targets if t[2] not in self.attempted), None):
                if not self.executor.can_prefetch:
                    # No queue contention from the speculative workload.
                    return
                publication, result, revision = target
                self.attempted.add(revision)
                try:
                    await self.run(
                        ("detail", publication, result),
                        partial(load, publication, result),
                        low_priority=True,
                    )
                except ApplicationError as error:
                    get_logger().info("live_detail_prefetch_unavailable", status=error.status_code)
                except Exception:
                    get_logger().exception("live_detail_prefetch_failed")
                await asyncio.sleep(0.1)
        finally:
            self.warm_task = None

    def _version(self):
        now = datetime.now(UTC)
        snapshot = self.reads.snapshot(self.settings.resolved_gold_root, None)
        refs = {ref["name"]: ref["operation_id"] for ref in snapshot.manifest["tables"]}

        def operations(tables):
            return {name: refs.get(name, refs.get(LEGACY.get(name))) for name in tables}

        hour = now.astimezone(ZoneInfo(self.settings.gold_live_timezone)).replace(
            minute=0,
            second=0,
            microsecond=0,
        )
        created = datetime.fromisoformat(snapshot.manifest["created_at"])
        root = self.settings.resolved_gold_root

        def stamps(paths):
            result = []
            for path in paths:
                try:
                    stamp = (root / path).stat()
                except FileNotFoundError:
                    result.append(None)
                else:
                    result.append([stamp.st_mtime_ns, stamp.st_size])
            return result

        compact = stamps(
            f"live-archive/{name}" for name in ("reader.json", "root.json", "accreditation.json")
        )
        policy = stamps(f"score-policy/{name}" for name in ("head.json", "effective.json"))
        return {
            "publication_id": snapshot.publication_id,
            "configuration": digest(policy),
            "live": digest(
                [
                    hour.isoformat(),
                    (now - created).total_seconds() > 1200,
                    operations(_LIVE_TABLES),
                ]
            ),
            "archive": digest(
                [
                    eligible_cutoff(self.settings, now).isoformat(),
                    compact,
                    operations(_ARCHIVE_TABLES),
                ]
            ),
        }

    def start_observer(self):
        if self.observer is None or self.observer.done():
            self.observer = asyncio.create_task(self._observe())

    async def _observe(self):
        while True:
            try:
                current = await asyncio.to_thread(self._version)
            except (OSError, ValueError, IntegrityError, DeltaError, KeyError, ApplicationError):
                current = None
            if current != self.version:
                self.version = current
                self.changed.set()
                self.changed = asyncio.Event()
            await asyncio.sleep(2)

    async def events(self):
        self.start_observer()
        # Reconnect periodically so existing middleware rechecks proxy authorization.
        previous = object()
        yield "retry: 3000\n\n"
        clock = asyncio.get_running_loop().time
        expires = clock() + 120
        while clock() < expires:
            changed = self.changed
            if self.version != previous:
                previous = self.version
                event = "message" if self.version is not None else "unavailable"
                yield f"event: {event}\ndata: {json.dumps(self.version)}\n\n"
            try:
                await asyncio.wait_for(changed.wait(), timeout=min(15, expires - clock()))
            except TimeoutError:
                yield ": heartbeat\n\n"

    async def close(self):
        tasks = set(self.inflight.values()) | {
            task for task in (self.observer, self.warm_task) if task is not None
        }
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
