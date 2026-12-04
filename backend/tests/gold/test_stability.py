import asyncio
import json
import multiprocessing
import os
import shutil
import statistics
from collections import Counter
from datetime import timedelta
from threading import Event
from time import perf_counter

import httpx
import pytest

from app.domain.errors import ApplicationError
from app.factory import create_app
from app.gold.live_delivery import LiveDelivery
from app.gold.memory import memory_stage, sample, worker_memory
from app.gold.pipeline import run
from app.gold.publications import Snapshot
from app.infrastructure.metrics import OperationalMetrics
from app.infrastructure.operations import ScoreQueryExecutor
from app.infrastructure.query_work import query_checkpoint

from .test_api import gold_api as gold_api
from .test_pipeline import CUTOFF, bundle
from .test_pipeline import calculation as calculation


def executor():
    return ScoreQueryExecutor(
        max_concurrency=2,
        queue_timeout_seconds=1,
        execution_timeout_seconds=10,
        metrics=OperationalMetrics(),
    )


def test_abandoned_shared_delta_job_releases_after_last_reader():
    async def verify():
        delivery = LiveDelivery(executor(), None, None)
        entered, stopped = Event(), Event()

        def scan():
            entered.set()
            try:
                while True:
                    query_checkpoint()
                    stopped.wait(0.005)
            finally:
                stopped.set()

        first = asyncio.create_task(delivery.run(("shared",), scan, low_priority=True))
        assert await asyncio.to_thread(entered.wait, 1)
        second = asyncio.create_task(delivery.run(("shared",), scan, low_priority=True))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not stopped.is_set()
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert await asyncio.to_thread(stopped.wait, 2)
        assert await delivery.run(("panel",), lambda: "live") == "live"
        assert not delivery.inflight

    asyncio.run(verify())


def test_analytical_batch_yields_at_decoded_budget_and_keeps_interactive_reservation(monkeypatch):
    monkeypatch.setattr("app.infrastructure.query_work._ANALYTICAL_BYTES", 8)
    monkeypatch.setattr("app.infrastructure.query_work._ANALYTICAL_CPU_SECONDS", 60)

    def decode():
        query_checkpoint(5, "quality_scores")
        query_checkpoint(5, "quality_scores")
        return "ok"

    async def verify():
        pool = executor()
        with pytest.raises(ApplicationError) as error:
            await pool.execute(decode, low_priority=True)
        assert error.value.status_code == 413
        assert error.value.details["exhausted"] == ["bytes"]
        assert await pool.execute(decode) == "ok"

    asyncio.run(verify())


def test_sequential_validation_preserves_receipts_and_bounds_native_snapshot_cache(
    gold_api, capsys
):
    _, root = gold_api
    with worker_memory("live", 1), memory_stage("recover_publication"):
        opened = Snapshot.open(root, require_gold_contract=True, table_cache_size=0)
        assert not opened._verified_tables
        bounded = Snapshot.open(root, require_gold_contract=True, table_cache_size=2)
    assert bounded.publication_id == opened.publication_id
    assert len(bounded._verified_tables) == 2
    assert bounded.rows("quality_scores") == opened.rows("quality_scores")
    events = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert any(
        event["stage"] == "delta_open" and event["table"] == "quality_scores" for event in events
    )
    assert [event["phase"] for event in events if event["stage"] == "recover_publication"] == [
        "before",
        "after",
    ]


def test_live_archive_21_is_interactive_while_analysis_stays_background(gold_api, monkeypatch):
    client, _ = gold_api
    monkeypatch.setenv("FENIX_LIVE_T0", (CUTOFF - timedelta(days=1)).isoformat())
    categories = {}
    original = LiveDelivery.run

    async def observe(self, key, operation, **kwargs):
        categories[key[0]] = kwargs.get("low_priority", False)
        return await original(self, key, operation, **kwargs)

    monkeypatch.setattr(LiveDelivery, "run", observe)
    with client:
        assert client.get("/api/live/archive?shifts=21").status_code == 200
        assert (
            client.get(
                "/api/live/archive/analysis",
                params={
                    "after": (CUTOFF - timedelta(hours=2)).isoformat(),
                    "before": CUTOFF.isoformat(),
                },
            ).status_code
            == 200
        )
    assert categories == {"archive": False, "history-analysis": True}


def _process_peak() -> int | None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("faults", wintypes.DWORD),
                *[
                    (name, ctypes.c_size_t)
                    for name in (
                        "peak",
                        "working",
                        "quota_peak_paged",
                        "quota_paged",
                        "quota_peak_nonpaged",
                        "quota_nonpaged",
                        "pagefile",
                        "peak_pagefile",
                    )
                ],
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        current_process = ctypes.windll.kernel32.GetCurrentProcess
        current_process.restype = wintypes.HANDLE
        get_memory = ctypes.windll.psapi.GetProcessMemoryInfo
        get_memory.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        if get_memory(current_process(), ctypes.byref(counters), counters.cb):
            return counters.peak
    return sample()["rss_high_water_bytes"]


def _write(silver, root, config, catalogues, start, finished, output):
    if not start.wait(45):
        raise RuntimeError("Benchmark launch timed out")
    durations = []
    statuses = []
    for index in range(1, 3):
        began = perf_counter()
        result = run(
            silver,
            root,
            bundle=catalogues,
            config=config,
            cutoff=CUTOFF + index * timedelta(minutes=10),
            environment="test",
            plant="AV",
        )
        statuses.append(result["status"])
        durations.append(round(perf_counter() - began, 3))
    output.put((durations, statuses, _process_peak()))
    finished.set()


@pytest.mark.skipif(
    os.environ.get("FENIX_STABILITY_BENCH") != "1", reason="opt-in separate-process benchmark"
)
def test_gold_publishing_with_mixed_readers(gold_api, calculation, tmp_path, monkeypatch):
    """Local synthetic Delta only. No Docker cgroup or restart policy is emulated."""
    client, seed = gold_api
    source, config = calculation
    context = multiprocessing.get_context("spawn")
    floor = CUTOFF - timedelta(hours=8)
    monkeypatch.setenv("FENIX_LIVE_T0", floor.isoformat())
    metrics = []

    for users in (0, 1, 5, 10, 20):
        root = tmp_path / f"writer-{users}"
        shutil.copytree(seed, root)
        start, finished, outcome = context.Event(), context.Event(), context.Queue()
        process = context.Process(
            target=_write, args=(source.root, root, config, bundle(), start, finished, outcome)
        )
        process.start()

        async def traffic(root, process, users, finished):
            settings = client.app.state.settings.model_copy(update={"gold_root": root})
            app = create_app(settings)
            times, errors = [], Counter()
            params = {"after": floor.isoformat(), "before": CUTOFF.isoformat(), "hours": 2}
            body = {
                "start": floor.isoformat(),
                "end": CUTOFF.isoformat(),
                "changes": {"weights.mia_defect": 5},
            }
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://localhost"
                ) as http,
            ):

                async def user(i):
                    local_params = params | {"hours": i % 4 + 1}
                    while (
                        process.is_alive() and not finished.is_set() and perf_counter() < deadline
                    ):
                        then = perf_counter()
                        live = await http.get("/api/live/archive?shifts=21")
                        times.append((perf_counter() - then) * 1000)
                        if live.status_code != 200:
                            errors[f"live_{live.status_code}"] += 1
                        if i % 2:
                            analysis = await http.post(
                                "/api/live/configuration/simulate", json=body
                            )
                        else:
                            analysis = await http.get(
                                "/api/live/archive/analysis", params=local_params
                            )
                        if analysis.status_code != 200:
                            errors[f"analytics_{analysis.status_code}"] += 1
                        await asyncio.sleep(0.03)

                deadline = perf_counter() + 70
                await asyncio.gather(*(user(i) for i in range(users)))
            return times, errors

        try:
            start.set()
            times, errors = (
                asyncio.run(traffic(root, process, users, finished)) if users else ([], {})
            )
            durations, statuses, peak = outcome.get(timeout=80)
            process.join(20)
            assert process.exitcode == 0
            sorted_times = sorted(times)
            metrics.append(
                {
                    "users": users,
                    "writer_peak_rss_bytes": peak,
                    "cycle_seconds": durations,
                    "publications": statuses.count("PUBLISHED"),
                    "writer_exit": process.exitcode,
                    "live_p50_ms": round(statistics.median(times), 1) if times else None,
                    "live_p95_ms": round(sorted_times[(95 * len(times) + 99) // 100 - 1], 1)
                    if times
                    else None,
                    "http_errors": dict(errors),
                }
            )
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            outcome.close()
    print("GOLD_STABILITY_BENCH " + json.dumps(metrics))
