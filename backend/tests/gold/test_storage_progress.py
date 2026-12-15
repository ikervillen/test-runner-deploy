import os
from contextlib import suppress
from datetime import datetime, timedelta
from time import monotonic

import portalocker
import pyarrow as pa
import pyarrow.parquet as pq
from deltalake import CommitProperties, DeltaTable, write_deltalake

from app.gold.business_history import _bound_limits
from app.gold.common import atomic_json
from app.gold.industrial import BASES_URI
from app.gold.maintenance import maintain_live
from app.gold.storage_audit import _historical_files


def _scores(path, files):
    path.mkdir(parents=True)
    schema = pa.schema([("inicio", pa.timestamp("us"))])
    for index in range(files):
        write_deltalake(
            path,
            pa.table({"inicio": [datetime(2026, 1, 1) + timedelta(hours=index)]}, schema=schema),
            mode="append" if index else "overwrite",
        )
    return DeltaTable(str(path))


class _Head:
    publication_id = "pub"

    def __init__(self, path):
        self.path = path

    def ref(self, name):
        assert name == "quality_scores"
        return {"uri": "scores"}

    def table(self, name):
        assert name == "quality_scores"
        return DeltaTable(str(self.path))


def test_historical_bounds_resume_without_rereading_finished_files(tmp_path):
    root = tmp_path / "gold"
    table = root / "scores"
    _scores(table, 12)
    progress = root / "history-cutover.json"
    state = {"schema_id": "gold-business-history-v1", "floor": "2026-01-01T00:00:00", "verified": 0}
    atomic_json(progress, state)
    opened = []
    real = pq.ParquetFile

    def counting(path, *args, **kwargs):
        opened.append(os.fspath(path))
        return real(path, *args, **kwargs)

    pq.ParquetFile = counting
    try:
        floor = datetime(2026, 1, 1)
        calls = {"n": 0}

        def check():
            calls["n"] += 1
            if calls["n"] > 6:
                raise TimeoutError("Historical verification budget exhausted")

        with suppress(TimeoutError):
            _bound_limits(root, _Head(table), floor, check, state, progress)
        first = int(state["bound_index"])
        assert first > 0
        seen = set(opened)
        mark = len(opened)
        calls["n"] = 0
        with suppress(TimeoutError):
            _bound_limits(root, _Head(table), floor, check, state, progress)
        assert state["bound_index"] > first
        assert not seen.intersection(opened[mark:])
    finally:
        pq.ParquetFile = real


def test_vacuum_cursor_advances_and_then_frees_only_obsolete_bytes(tmp_path):
    table = tmp_path / "table"
    _scores(table, 1)
    delta = DeltaTable(str(table))
    for index in range(24):
        delta.alter.set_table_properties(
            {f"marker-{index}": "1"},
            commit_properties=CommitProperties(),
            raise_if_not_exists=False,
        )
        delta = DeltaTable(str(table))
    pins = [0, delta.version()]
    cursor = {}
    counts = {"n": 0}

    def check():
        counts["n"] += 1
        if counts["n"] >= 5:
            raise TimeoutError("Gold maintenance budget exhausted")

    for _ in range(6):
        previous = cursor.get("vacuum_version", -1)
        counts["n"] = 0
        with suppress(TimeoutError):
            _historical_files(
                table, pins, check=check, start_at_pin=True, cursor=cursor, uri="tables/scores"
            )
        assert cursor["vacuum_version"] > previous
    counted = {"n": 0}

    def count():
        counted["n"] += 1

    done = _historical_files(
        table, pins, check=count, start_at_pin=True, cursor=cursor, uri="tables/scores"
    )
    assert cursor["vacuum_done"] is True
    assert counted["n"] < delta.version()
    fresh = _historical_files(table, pins, start_at_pin=True)
    assert {path.resolve() for path in done} == {path.resolve() for path in fresh}
    orphan = table / "orphan.parquet"
    orphan.write_bytes(b"obsolete-bytes")
    released = 0
    for path in table.rglob("*.parquet"):
        if path.resolve() not in {item.resolve() for item in done}:
            released += path.stat().st_size
            path.unlink()
    assert released >= len(b"obsolete-bytes")
    assert not orphan.exists()
    assert DeltaTable(str(table)).to_pyarrow_table().num_rows == 1


def test_live_maintenance_does_not_wait_and_keeps_the_industrial_store(tmp_path):
    published = tmp_path / "published"
    published.mkdir()
    (published / "current.json").write_text("{}", encoding="utf-8")
    started = monotonic()
    with portalocker.Lock(published / "pipeline.lock", timeout=0):
        blocked = maintain_live(tmp_path, seconds=30, phase=3)
    assert blocked["status"] == "LIVE_BUSY"
    assert monotonic() - started < 1

    from app.gold.industrial import migrate
    from app.gold.publications import Snapshot

    from .test_industrial import _create_legacy_176_store

    _source, root, _config, _legacy = _create_legacy_176_store(tmp_path, name="kept")
    migrate(root, min_free_bytes=0, cleanup=False)
    before = Snapshot.open(root, scoped=True)
    rows = {name: before.rows(name) for name in ("quality_scores", "calculation_bases")}
    assert before.ref("calculation_bases")["uri"] == BASES_URI
    table = root / before.manifest["tables"][0]["uri"]
    orphan = table / "orphan.parquet"
    orphan.write_bytes(b"x" * 4096)
    old = (datetime.now() - timedelta(days=3)).timestamp()
    os.utime(orphan, (old, old))
    released = maintain_live(root, seconds=30, phase=3)
    assert released["physical_bytes_released"] >= 4096
    assert not orphan.exists()
    again = maintain_live(root, seconds=30, phase=3)
    assert again["files"] == 0
    after = Snapshot.open(root, scoped=True)
    assert after.ref("calculation_bases")["uri"] == BASES_URI
    assert {name: after.rows(name) for name in rows} == rows
