"""Opt-in compressed 24-hour Silver-evidence replay on a disposable directory."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from itertools import count
from pathlib import Path
from threading import Event
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pyarrow as pa
import pytest

from app.gold.evidence import Evidence, attribution
from app.gold.live_hours import recover_closures
from app.gold.pipeline import run
from app.gold.publications import Snapshot
from app.gold.scoring import has_official_total
from app.gold.silver_coverage import SLOT_FAMILIES, required_slots

from .test_available_silver import _seven_positions
from .test_independent import industrial_evidence, save
from .test_pipeline import START, bundle


@pytest.mark.skipif("FENIX_LIVE_DAY_ROOT" not in os.environ, reason="opt-in 24-hour replay")
def test_live_day_replay(monkeypatch):
    root = Path(os.environ["FENIX_LIVE_DAY_ROOT"])
    root.mkdir(exist_ok=True)
    native = pytest.importorskip("ingesta_delta_lake")
    start = START + timedelta(hours=6)
    old_end = start + timedelta(hours=1)
    end = start + timedelta(days=1)
    monkeypatch.setenv("FENIX_LIVE_T0", start.isoformat())
    seed = industrial_evidence(root / "seed", "live", recent=True, native=native)
    tables, details = _seven_positions(seed, "production-3")

    def extend(value):
        if isinstance(value, dict):
            return {k: extend(v) for k, v in value.items()}
        if isinstance(value, list):
            return [extend(v) for v in value]
        if value == old_end:
            return end
        if value == old_end.isoformat():
            return end.isoformat()
        return value

    step = timedelta(minutes=10)
    for name, table in tables.items():
        rows = [extend(row) for row in table.to_pylist()]
        if name in SLOT_FAMILIES:
            templates = [row for row in rows if row["FECHA"] == start + step]
            assert templates
            rows.extend(
                dict(
                    row,
                    FECHA=start + step * n,
                    **({"FECHA_R": start + step * n} if row.get("FECHA_R") is not None else {}),
                )
                for n in range(2, 145)
                for row in templates
            )
        tables[name] = pa.Table.from_pylist(rows, schema=table.schema)
    doc = dict(
        seed.document,
        registry=extend(details["registry"]),
        lines=details["lines"],
        bundle={**seed.document["bundle"], "catalog_composition": extend(details["composition"])},
        coverage=[],
        retry_closures=[],
    )
    out = root / "published"
    origins = ["AV23", *details["origins"]]
    config = json.loads((Path(__file__).parents[3] / "config/customer_score.json").read_text())
    options = dict(
        bundle=bundle(),
        config=config,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    timings, responses = [], []
    counts = dict(commits=0, parquet_added=0, logical_bytes_added=0)
    done = Event()
    url = os.environ.get("FENIX_LIVE_DAY_API")
    current = (0, start)
    unexpected = []

    def read_api(user):
        done.wait(0.5)
        paths = ("/api/live/scores", "/api/live/archive?shifts=21", "/api/live/configuration")
        for n in count():
            if done.wait(0.7):
                return
            users, cut = current
            if user >= users:
                continue
            end_hour = cut.replace(minute=0) - timedelta(hours=8)
            begin = max(start, end_hour - timedelta(hours=4)).isoformat()
            finish = end_hour.isoformat()
            before = perf_counter()
            if end_hour > start and n % 17 == 0:
                path = "/api/live/configuration/simulate"
                payload = json.dumps(
                    {"start": begin, "end": finish, "mode": "interval", "changes": {}}
                ).encode()
                request = Request(
                    url + path, data=payload, headers={"Content-Type": "application/json"}
                )
            elif end_hour > start and n % 7 == 0:
                path = "/api/live/archive/analysis"
                request = (
                    url + path + "?" + urlencode({"after": begin, "before": finish, "hours": 4})
                )
            else:
                path = paths[(user + n) % len(paths)]
                request = url + path
            try:
                with urlopen(request, timeout=8) as response:
                    response.read()
                    status = response.status
            except HTTPError as exc:
                status = exc.code
                with exc:
                    error = json.loads(exc.read()).get("error", {}).get("code")
                if (
                    status != 429
                    or error != "SCORE_QUERY_CAPACITY_REACHED"
                    or path
                    not in {"/api/live/archive/analysis", "/api/live/configuration/simulate"}
                ):
                    unexpected.append((path, status, error))
            except (TimeoutError, URLError):
                status = 0
                unexpected.append((path, status, "timeout"))
            responses.append((path, status, perf_counter() - before, users))

    inputs = root / "inputs"
    previous = Evidence.open(inputs) if (inputs / "current.json").is_file() else None
    frozen = previous.wire_document["tables"] if previous else ()
    requests = []
    with ThreadPoolExecutor(max_workers=20) as clients:
        try:
            for n in range(1, 145):
                cut = start + step * n
                # Omit an hourly close and recover it from the durable publication.
                if n == 60:
                    continue
                coverage = [
                    dict(
                        source=family,
                        origin=origin,
                        estado="READY",
                        live_until=cut.isoformat(),
                        **(
                            {
                                "ar_event_source": True,
                                "ar_absence_pending": n == 62 and origin == "AV23",
                            }
                            if family == "LISTA_AR"
                            else {
                                "confirmed_slots": [
                                    slot
                                    for slot in required_slots(start, cut, 600)
                                    if not (
                                        n == 30
                                        and family == "CONT_ZC"
                                        and origin == "AV23"
                                        and slot == required_slots(start, cut, 600)[-1]
                                    )
                                ],
                                "slot_seconds": 600,
                            }
                        ),
                    )
                    for family in (*sorted(SLOT_FAMILIES), "LISTA_AR")
                    for origin in origins
                ]
                retries = []
                if n in (31, 61, 62):
                    closed = cut - step if n != 62 else start + timedelta(hours=5)
                    retries = recover_closures(
                        Snapshot.open(out, scoped=True),
                        coverage,
                        (closed - timedelta(hours=1), closed),
                        100000,
                        prepare=lambda *_args, **_kwargs: None,
                        dependency_changed=lambda *_args: True,
                        observed_changes=(lambda *_args: {"ZC"}) if n == 62 else None,
                    )
                    assert retries
                document = dict(doc, coverage=coverage, retry_closures=retries)
                if previous is None:
                    tables.update(attribution(document, tables))
                    document["fragment_lineage"] = True
                    previous = save(root / "inputs", document, tables, window_seconds=600)
                    frozen = previous.wire_document["tables"]
                else:
                    previous = save(
                        root / "inputs", document, {}, window_seconds=600, fact_refs=frozen
                    )
                before = perf_counter()
                result = run(previous.root, out, confirmed_input=previous, cutoff=cut, **options)
                users = 0 if n <= 12 else 1 if n <= 36 else 5 if n <= 72 else 10 if n <= 108 else 20
                timings.append((users, perf_counter() - before))
                assert result["status"] == "PUBLISHED"
                for key in counts:
                    counts[key] += sum(
                        t[key] or 0 for t in result["write_telemetry"]["tables"].values()
                    )
                (root / "cut.txt").write_text(cut.isoformat(), encoding="ascii")
                current = (users, cut)
                if n == 1 and url:
                    for user in range(20):
                        requests.append(clients.submit(read_api, user))
                if n == 60 + 1:
                    previous = Evidence.open(previous.root)
            snapshot = Snapshot.open(out, scoped=True)
            scores = snapshot.rows("quality_scores", max_rows=10000)
            assert len({row["id_resultado"] for row in scores}) == len(scores)
            target = {start + timedelta(hours=hour) for hour in range(1, 25)}
            closed = [row for row in scores if row["corte"] in target and row["inicio"] >= start]
            assert len(closed) == 24 * 7
            assert [
                (r["id_produccion"], r["corte"])
                for r in closed
                if not has_official_total(r["formula_version"])
            ] == []
            repeat = run(previous.root, out, confirmed_input=previous, cutoff=end, **options)
            assert repeat["status"] == "UNCHANGED"
            assert Snapshot.open(out, scoped=True).publication_id == snapshot.publication_id
        finally:
            done.set()
    for request in requests:
        request.result()

    def distribution(values):
        values = sorted(values)
        return {
            "n": len(values),
            "p50": values[(len(values) - 1) // 2],
            "p95": values[(len(values) - 1) * 95 // 100],
            "max": values[-1],
        }

    memory = {}
    cgroup = (
        Path("/sys/fs/cgroup")
        / Path(Path("/proc/self/cgroup").read_text().splitlines()[0].split(":", 2)[-1].lstrip("/"))
        if Path("/proc/self/cgroup").is_file()
        else None
    )
    if cgroup and (cgroup / "memory.events").is_file():
        memory = {
            key: int(count)
            for key, count in (
                line.split() for line in (cgroup / "memory.events").read_text().splitlines()
            )
        }
        assert memory.get("oom", 0) == memory.get("oom_kill", 0) == 0
        memory["peak_bytes"] = int((cgroup / "memory.peak").read_text())
    print(
        json.dumps(
            {
                "cycles": len(timings),
                "closures": len(closed),
                "gold_s": {
                    users: distribution(t for count, t in timings if count == users)
                    for users in (0, 1, 5, 10, 20)
                },
                "delta": counts,
                "gold_cgroup": memory,
                "replay_commits": 0,
                "http": {
                    f"{users}:{path}:{status}": distribution(
                        elapsed
                        for name, response, elapsed, load in responses
                        if (load, name, response) == (users, path, status)
                    )
                    for users, path, status in sorted({(u, p, s) for p, s, _, u in responses})
                },
            }
        )
    )
    if url:
        assert responses
        assert not unexpected, unexpected[:20]
