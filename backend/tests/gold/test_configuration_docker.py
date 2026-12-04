"""Opt-in benchmark against two disposable Docker containers and synthetic Delta tables."""

import asyncio
import json
import os
import statistics
import subprocess
from collections import Counter
from datetime import timedelta
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import httpx
import pytest

from app.gold.publications import Snapshot
from app.gold.score_policy import ScorePolicy

from .test_api import gold_api as gold_api
from .test_pipeline import CUTOFF, bundle
from .test_pipeline import calculation as calculation

WRITER = """
import json
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter, sleep
from app.gold.memory import memory_stage, release_idle_memory, sample, worker_memory
from app.gold.pipeline import run
from app.gold.publications import Snapshot
from app.gold.score_policy import ScorePolicy
settings = json.loads(Path('/control/writer.json').read_text())
output = Path('/case/gold')
policy = ScorePolicy(output, timezone='Europe/Madrid', interval=600)
cut = datetime.fromisoformat(settings['cut'])
start = perf_counter()
while not Path('/control/start').exists():
    if perf_counter() - start > 20:
        raise TimeoutError('Benchmark read clients did not start')
    sleep(0.01)
for cycle in (1, 2):
    as_of = cut + timedelta(minutes=10 * cycle)
    started = perf_counter()
    with worker_memory('live', cycle), memory_stage('benchmark_publication'):
        result = run(Path('/case/source'), output, bundle=settings['catalogs'],
                     config=settings['score'], cutoff=as_of, environment='test', plant='AV')
        snapshot = Snapshot.open(output, scoped=True)
        policy.effective(as_of, settings['config_id'], publication=snapshot.publication_id)
        release_idle_memory()
    print(json.dumps({'bench': 'cycle', 'seconds': round(perf_counter()-started, 3),
                      'status': result['status'], **sample()}), flush=True)
Path('/control/published').touch()
if settings['users']:
    deadline = perf_counter() + 15
    while not Path('/control/traffic-finished').exists() and perf_counter() < deadline:
        sleep(0.03)
"""


@pytest.mark.skipif(
    not os.environ.get("FENIX_STABILITY_DOCKER_IMAGE"), reason="opt-in 4 CPU Docker benchmark"
)
def test_configuration_history_and_live_during_publication(gold_api, calculation, tmp_path):
    import shutil

    _, seed = gold_api
    source, score = calculation
    image = os.environ["FENIX_STABILITY_DOCKER_IMAGE"]
    context = os.environ.get("FENIX_STABILITY_DOCKER_CONTEXT", "desktop-linux")
    prefix = "fenix-stability-test-" + uuid4().hex[:8]
    app = Path(__file__).resolve().parents[2]
    base = Snapshot.open(seed, scoped=True).rows("quality_scores")[0]["config_id"]
    start_hour = CUTOFF - timedelta(hours=4)
    floor = CUTOFF - timedelta(hours=12)
    start, end = start_hour.isoformat(), CUTOFF.isoformat()
    cases = []

    def docker(*args, check=True):
        return subprocess.run(
            ["docker", "--context", context, *args],
            check=check,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        ).stdout

    def mount(path, target, *, read_only=False):
        return [
            "--mount",
            f"type=bind,source={path},target={target}" + (",readonly" if read_only else ""),
        ]

    def inspect(name):
        return json.loads(docker("inspect", name))[0]

    for users in (0, 1, 5, 10, 20):
        case = tmp_path / f"case-{users}"
        case.mkdir()
        shutil.copytree(seed, case / "gold")
        (case / "writer.py").write_text(WRITER, encoding="utf-8")
        (case / "writer.json").write_text(
            json.dumps(
                {
                    "cut": end,
                    "catalogs": bundle(),
                    "score": score,
                    "config_id": base,
                    "users": users,
                }
            ),
            encoding="utf-8",
        )
        ScorePolicy(case / "gold", timezone="Europe/Madrid", interval=600).effective(
            CUTOFF,
            base,
            publication=Snapshot.open(case / "gold", scoped=True).publication_id,
        )
        backend, writer = f"{prefix}-api-{users}", f"{prefix}-gold-{users}"
        volume = f"{prefix}-data-{users}"
        storage = f"type=volume,source={volume},target=/case"
        common = (
            "--cpuset-cpus",
            "0-3",
            "--env",
            f"FENIX_LIVE_T0={floor.isoformat()}",
            *mount(app, "/opt/quality/backend", read_only=True),
        )
        try:
            docker("volume", "create", "--label", "fenix.synthetic=true", volume)
            docker(
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                "0:0",
                "--mount",
                storage,
                *mount(case / "gold", "/seed", read_only=True),
                *mount(source.root, "/seed-source", read_only=True),
                "--entrypoint",
                "/bin/sh",
                image,
                "-ec",
                "mkdir /case/gold /case/source; cp -R /seed/. /case/gold; "
                "cp -R /seed-source/. /case/source; chown -R 10001:10001 /case",
            )
            docker(
                "run",
                "-d",
                "--name",
                backend,
                *common,
                "--memory",
                "1g",
                "--memory-swap",
                "1g",
                "--cpus",
                "1",
                "--pids-limit",
                "128",
                "-p",
                "127.0.0.1::8011",
                "--mount",
                storage + ",readonly",
                "--env",
                "APP_DATA_BACKEND=gold",
                "--env",
                "APP_GOLD_ROOT=/case/gold",
                "--env",
                "APP_DATA_ROOT=/case/gold",
                "--env",
                "APP_GOLD_HISTORY_ENABLED=false",
                "--entrypoint",
                "python",
                image,
                "-m",
                "uvicorn",
                "main:app",
                "--host",
                "0.0.0.0",
                "--port",
                "8011",
            )
            addr = docker("port", backend, "8011/tcp").strip()
            docker(
                "run",
                "-d",
                "--name",
                writer,
                *common,
                "--memory",
                "4g",
                "--memory-swap",
                "4g",
                "--cpus",
                "2",
                "--pids-limit",
                "256",
                "--network",
                "none",
                "--mount",
                storage,
                *mount(case, "/control"),
                "--entrypoint",
                "python",
                image,
                "/control/writer.py",
            )
            assert inspect(backend)["HostConfig"]["Memory"] == 1024**3
            assert inspect(writer)["HostConfig"]["Memory"] == 4 * 1024**3
            assert all(
                inspect(name)["HostConfig"]["CpusetCpus"] == "0-3" for name in (backend, writer)
            )
            timings, codes = [], Counter()

            async def traffic(addr, codes, timings, users, case):
                async with httpx.AsyncClient(base_url=f"http://{addr}", timeout=18) as http:
                    for _ in range(100):
                        try:
                            if (await http.get("/api/health")).is_success:
                                break
                        except httpx.TransportError:
                            pass
                        await asyncio.sleep(0.1)
                    else:
                        raise AssertionError("Synthetic backend did not start")
                    settings = await http.get("/api/live/configuration")
                    catalogue = await http.get("/api/live/configuration/productions")
                    assert settings.is_success and catalogue.is_success
                    available = catalogue.json()
                    choices = available["rows"][:2]
                    assert len(choices) == 2

                    async def call(kind, method, url, **kwargs):
                        began = perf_counter()
                        result = await http.request(method, url, **kwargs)
                        codes[f"{kind}_{result.status_code}"] += 1
                        if kind == "live":
                            timings.append((perf_counter() - began) * 1000)
                        return result

                    async def user(i):
                        await asyncio.sleep(0.025 * i)
                        deadline = perf_counter() + 55
                        while not (case / "published").exists() and perf_counter() < deadline:
                            await asyncio.gather(
                                call("live", "GET", "/api/live/scores"),
                                call("live", "GET", "/api/live/archive?shifts=21"),
                                call("config", "GET", "/api/live/configuration"),
                                call(
                                    "catalog",
                                    "GET",
                                    "/api/live/configuration/productions",
                                    params={
                                        "field": "production",
                                        "text": choices[i % 2]["production"],
                                    },
                                ),
                                call(
                                    "history",
                                    "GET",
                                    "/api/live/archive/analysis",
                                    params={"after": start, "before": end, "hours": i % 4 + 1},
                                ),
                                call(
                                    "interval",
                                    "POST",
                                    "/api/live/configuration/simulate",
                                    json={
                                        "start": start,
                                        "end": end,
                                        "mode": "interval",
                                        "changes": {},
                                    },
                                ),
                            )
                            for item in choices:
                                await call(
                                    "comparison",
                                    "POST",
                                    "/api/live/configuration/simulate",
                                    json={
                                        "start": start,
                                        "end": end,
                                        "production": item["production"],
                                        "mode": "production",
                                        "changes": {},
                                    },
                                )
                            await asyncio.sleep(0.35)
                        await call("live", "GET", "/api/live/scores")

                    if users:
                        # Verify multi-production selection against one pin.
                        pin = available["publication"]
                        for item in choices:
                            compared = await http.post(
                                "/api/live/configuration/simulate",
                                json={
                                    "start": start,
                                    "end": end,
                                    "production": item["production"],
                                    "publication": pin,
                                    "mode": "production",
                                    "changes": {},
                                },
                            )
                            assert compared.is_success and compared.json()["publication"] == pin, (
                                compared.text
                            )
                    (case / "start").touch()
                    try:
                        await asyncio.gather(*(user(i) for i in range(users)))
                    finally:
                        (case / "traffic-finished").touch()

            asyncio.run(traffic(addr, codes, timings, users, case))
            assert docker("wait", writer).strip() == "0", docker("logs", writer)
            cycles = [
                doc
                for raw in docker("logs", writer).splitlines()
                if raw.startswith("{") and (doc := json.loads(raw)).get("bench") == "cycle"
            ]
            states = [inspect(name) for name in (writer, backend)]
            assert len(cycles) == 2 and all(cycle["status"] == "PUBLISHED" for cycle in cycles)
            assert all(
                not state["State"]["OOMKilled"] and not state["RestartCount"] for state in states
            )
            assert not any(key.startswith("live_") and key != "live_200" for key in codes), codes
            ordered = sorted(timings)
            cases.append(
                {
                    "users": users,
                    "cycles_seconds": [cycle["seconds"] for cycle in cycles],
                    "gold_cgroup_peak_bytes": max(cycle["cgroup_peak_bytes"] for cycle in cycles),
                    "backend_cgroup_peak_bytes": int(
                        docker("exec", backend, "cat", "/sys/fs/cgroup/memory.peak")
                    ),
                    "live_p50_ms": round(statistics.median(ordered), 2) if ordered else None,
                    "live_p95_ms": round(ordered[(95 * len(ordered) + 99) // 100 - 1], 2)
                    if ordered
                    else None,
                    "codes": dict(codes),
                    "oom_and_restarts": 0,
                }
            )
        finally:
            docker("rm", "-f", writer, backend, check=False)
            docker("volume", "rm", volume, check=False)
    print("GOLD_DOCKER_STABILITY " + json.dumps(cases))
