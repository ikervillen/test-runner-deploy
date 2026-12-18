import json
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


def test_archive_reachability_resumes_without_materializing_a_million_publication_ids(
    tmp_path, monkeypatch
):
    import pytest

    from app.gold import maintenance

    head = 1_000_003
    visits = []

    def manifest(n):
        return {
            "publication_id": str(n),
            "previous_publication_id": str(n - 1) if n else None,
            "tables": [{"uri": "scores", "delta_version": n}],
        }

    def read(_root, publication):
        visits.append(int(publication))
        return {}, manifest(int(publication))

    monkeypatch.setattr(maintenance, "envelope", read)
    atomic_json(
        tmp_path / "live-archive" / "root.json",
        {"cursor": {"publication_id": "1", "generation": 1, "complete": True}},
    )
    cursor = {}
    for _ in range(3):
        began = len(visits)

        def check(began=began):
            if len(visits) - began == 4:
                raise TimeoutError

        with pytest.raises(TimeoutError):
            maintenance._archive_delta_floors(
                tmp_path, {"generation": head + 1}, manifest(head), cursor, check
            )
    assert visits == list(range(head, head - 12, -1))
    assert cursor["archive_delta"]["next"] == str(head - 12)
    assert cursor["archive_delta"]["floor"] == {"scores": head - 11}


def test_cleanup_releases_independent_files_with_a_broken_historical_pin(tmp_path):
    from datetime import UTC

    from app.gold.common import digest
    from app.gold.industrial import migrate
    from app.gold.publications import Snapshot, envelope, promote

    from .test_industrial import _create_legacy_176_store

    _, root, _, legacy = _create_legacy_176_store(tmp_path, historical_pins=True)
    migrate(root, min_free_bytes=0, cleanup=False)
    empty = {"tables": []}
    identity = digest(empty)
    for dependency in ([{"kind": "independent-input", "evidence_id": "a" * 64}], []):
        pointer, head = envelope(root)
        promote(
            root,
            head["tables"],
            environment=head["environment"],
            plant=head["plant"],
            input_id=identity,
            operation_id=digest([pointer["publication_id"], dependency]),
            generation=pointer["generation"] + 1,
            previous=pointer["publication_id"],
            coverage=head["coverage"],
            contract=head["contract"],
            dependencies=dependency,
        )
    head = Snapshot.open(root, scoped=True)
    before = head.rows("quality_scores")
    atomic_json(
        root / "live-archive" / "root.json",
        {"cursor": {"publication_id": legacy["publication_id"], "generation": 0, "complete": True}},
    )
    inputs = root.parent / "inputs"
    atomic_json(inputs / f"{identity}.json", empty)
    atomic_json(inputs / "current.json", {"publication_id": identity})
    old_run = root / "runs" / "retired.json"
    atomic_json(old_run, {"lane": "live", "status": "ACKNOWLEDGED", "publication_id": "retired"})
    evidence = root / "evidence" / "data" / f"{digest('orphan')}.parquet"
    exchange = inputs / "data" / f"{digest('orphan')}.parquet"
    table = root / head.ref(head.manifest["tables"][0]["name"])["uri"] / "orphan.parquet"
    for path in (evidence, exchange, table):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 8192)
    old = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    for path in (old_run, evidence, exchange, table):
        os.utime(path, (old, old))
    plan = {}
    for phase, path in enumerate((old_run, exchange, evidence, table)):
        result = maintain_live(root, seconds=30, phase=phase, history_pending=True, plan=plan)
        assert result["physical_bytes_released"] > 0
        assert not path.exists()
    assert Snapshot.open(root, scoped=True).rows("quality_scores") == before
    assert (inputs / f"{identity}.json").is_file()
    assert any((root / "tables" / "quality_scores").glob("**/*.parquet"))


def test_evidence_walk_preserves_verified_progress_across_budget_interruptions(
    tmp_path, monkeypatch
):
    import pytest

    from app.gold import evidence, maintenance
    from app.gold.common import digest

    root = tmp_path.resolve()
    blobs = root / "data"
    blobs.mkdir()
    refs = []
    for index in range(12):
        blob = blobs / f"{digest(index)}.parquet"
        blob.write_bytes(bytes([index]))
        refs.append({"uri": blob.relative_to(root).as_posix()})
    manifest = {"tables": [{"parts": refs}]}
    pin = digest(manifest)
    atomic_json(root / f"{pin}.json", manifest)
    orphan = blobs / f"{digest('orphan')}.parquet"
    orphan.write_bytes(b"obsolete")
    reads = []
    load = evidence.read_json

    def measured(path, **kwargs):
        reads.append(path)
        return load(path, **kwargs)

    monkeypatch.setattr(evidence, "read_json", measured)
    plan = {}
    for _ in range(3):
        sweep = maintenance._LiveSweep(monotonic() + 10, time_limit := orphan.stat().st_mtime + 1)
        calls = 0

        def stop():
            nonlocal calls
            calls += 1
            if calls == 4:
                raise TimeoutError

        monkeypatch.setattr(sweep, "check", stop)
        with pytest.raises(TimeoutError):
            maintenance._sweep_evidence(root, {pin}, sweep, plan=plan)
        assert orphan.exists()
    sweep = maintenance._LiveSweep(monotonic() + 10, time_limit)
    maintenance._sweep_evidence(root, {pin}, sweep, plan=plan)
    assert reads == [root / f"{pin}.json"]
    assert not orphan.exists()
    assert all((root / ref["uri"]).exists() for ref in refs)


def test_young_manifest_keeps_old_index_pages_and_parquet(tmp_path):
    from app.gold.common import digest
    from app.gold.maintenance import _LiveSweep, _sweep_evidence

    root = tmp_path.resolve()
    (root / "data").mkdir()
    (root / "index" / "tree").mkdir(parents=True)
    blob = digest({"part": 1})
    parquet = root / "data" / f"{blob}.parquet"
    parquet.write_bytes(b"kept")
    page = {
        "parts": [
            {
                "uri": f"data/{blob}.parquet",
                "hash": blob,
                "rows": 1,
                "time_bounds": ["2026-12-01T00:00:00", "2026-12-01T01:00:00"],
            }
        ]
    }
    page_hash = digest(page)
    page_path = root / "index" / "tree" / f"{page_hash}.json"
    atomic_json(page_path, page)
    manifest = {
        "tables": [{"parts_root": {"uri": f"index/tree/{page_hash}.json", "hash": page_hash}}]
    }
    pin = digest(manifest)
    manifest_path = root / f"{pin}.json"
    atomic_json(manifest_path, manifest)
    orphan = root / "data" / f"{digest({'part': 'orphan'})}.parquet"
    orphan.write_bytes(b"obsolete")
    old = (datetime.now() - timedelta(days=3)).timestamp()
    for path in (parquet, page_path, orphan):
        os.utime(path, (old, old))
    recent = datetime.now().timestamp() - 24 * 60 * 60
    _sweep_evidence(root, set(), _LiveSweep(monotonic() + 30, recent))
    assert manifest_path.is_file()
    assert page_path.is_file()
    assert parquet.read_bytes() == b"kept"
    assert not orphan.exists()
    os.utime(manifest_path, (old, old))
    _sweep_evidence(root, set(), _LiveSweep(monotonic() + 30, recent))
    assert not manifest_path.exists()
    assert not page_path.exists()
    assert not parquet.exists()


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


def test_live_maintenance_does_not_wait_and_keeps_the_industrial_store(tmp_path, monkeypatch):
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
    from app.gold import storage_audit

    visited = []

    def interrupt_once(path, *args, **kwargs):
        visited.append(path)
        if len(visited) == 1:
            raise TimeoutError("Gold maintenance budget exhausted")
        return _historical_files(path, *args, **kwargs)

    monkeypatch.setattr(storage_audit, "_historical_files", interrupt_once)
    assert maintain_live(root, seconds=30, phase=3)["status"] == "PARTIAL"
    assert orphan.exists()
    released = maintain_live(root, seconds=30, phase=7)
    assert visited[0] == visited[1] == table
    assert released["physical_bytes_released"] >= 4096
    assert not orphan.exists()
    again = maintain_live(root, seconds=30, phase=3)
    assert again["files"] == 0
    after = Snapshot.open(root, scoped=True)
    assert after.ref("calculation_bases")["uri"] == BASES_URI
    assert {name: after.rows(name) for name in rows} == rows


def _industrial_pointer(root, publication, bases_uri):
    from app.gold.common import digest
    from app.gold.industrial import INDUSTRIAL, industrial_id
    from app.gold.publications import MANIFEST_SCHEMA, POINTER_SCHEMA

    tables = [
        {
            "name": name,
            "uri": bases_uri if name == "calculation_bases" else f"tables/industrial/{name}",
            "delta_version": 0,
        }
        for name in INDUSTRIAL
    ]
    manifest = {
        "schema_id": MANIFEST_SCHEMA,
        "publication_id": publication,
        "environment": "test",
        "plant": "AV",
        "created_at": "2026-12-15T00:00:00+00:00",
        "previous_publication_id": None,
        "input_publication_id": "b" * 64,
        "tables": tables,
        "coverage": [],
        "dependencies": [],
        "source_mode": "confirmed",
        "contract": {"id": industrial_id()},
    }
    hashed = digest(manifest)
    (root / "publications").mkdir(parents=True, exist_ok=True)
    atomic_json(
        root / "publications" / f"{publication}.json",
        {**manifest, "manifest_hash": hashed},
    )
    atomic_json(
        root / "current.json",
        {
            "schema_id": POINTER_SCHEMA,
            "generation": 1,
            "publication_id": publication,
            "manifest_uri": f"publications/{publication}.json",
            "manifest_hash": hashed,
        },
    )


def _replaced_bases(root, operation, *, state="ACKNOWLEDGED"):
    payload = root / "tables" / "calculation_bases" / "part.parquet"
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_bytes(b"x" * (1 << 20))
    target = root / BASES_URI
    write_deltalake(
        target,
        pa.table({"kept": [1]}),
        mode="error",
        commit_properties=CommitProperties(custom_metadata={"gold_operation_id": operation}),
    )
    (root / "operations").mkdir(parents=True, exist_ok=True)
    atomic_json(
        root / "operations" / f"bases-{operation}.json",
        {
            "kind": "industrial-base-blocks",
            "state": state,
            "operation_id": operation,
            "verified": {"fingerprint": "0" * 64, "rows": {}},
            "receipt": {
                "name": "calculation_bases",
                "uri": BASES_URI,
                "delta_version": 0,
                "operation_id": operation,
            },
            "retired_refs": [{"name": "calculation_bases", "uri": "tables/calculation_bases"}],
        },
    )
    (root / "readers").mkdir(exist_ok=True)
    return payload


def test_accredited_bases_are_freed_while_the_reserve_is_active(tmp_path, monkeypatch):
    root = tmp_path / "gold"
    operation = "bases-cutover"
    _industrial_pointer(root, operation, BASES_URI)
    payload = _replaced_bases(root, operation)
    atomic_json(root / "readers" / "api.json", {"publication_id": operation})

    def blocked(*args, **kwargs):
        raise AssertionError("reserve must not block deletion")

    monkeypatch.setattr("app.gold.industrial.require_free", blocked)
    released = maintain_live(root, seconds=30, phase=0)
    assert released["status"] == "READER_PINNED"
    assert released["recoverable_bytes"] >= 1 << 20
    assert released["physical_bytes_released"] >= 1 << 20
    assert released["recoverable_gib"] == round(released["recoverable_bytes"] / 1024**3, 3)
    assert released["retained_replaced_bytes"] == 0
    assert not payload.exists()
    assert not payload.parent.exists()
    table = DeltaTable(str(root / BASES_URI))
    assert table.to_pyarrow_table().num_rows == 1
    assert table.history(1)[0]["gold_operation_id"] == operation


def test_pinned_or_unaccredited_bases_stay_on_disk(tmp_path):
    root = tmp_path / "gold"
    operation = "bases-cutover"
    _industrial_pointer(root, operation, BASES_URI)
    payload = _replaced_bases(root, operation)
    atomic_json(
        root / "publications" / "previous.json",
        {"tables": [{"name": "calculation_bases", "uri": "tables/calculation_bases"}]},
    )
    atomic_json(root / "readers" / "api.json", {"publication_id": "previous"})
    held = maintain_live(root, seconds=30, phase=0)
    assert held["status"] == "READER_PINNED"
    assert held["recoverable_bytes"] == 0
    assert held["physical_bytes_released"] == 0
    assert held["retained_replaced_bytes"] >= 1 << 20
    assert payload.read_bytes() == b"x" * (1 << 20)

    journal = root / "operations" / f"bases-{operation}.json"
    document = json.loads(journal.read_text(encoding="utf-8"))
    document["state"] = "PREPARED"
    journal.write_text(json.dumps(document), encoding="utf-8")
    (root / "readers" / "api.json").write_text(
        json.dumps({"publication_id": operation}), encoding="utf-8"
    )
    waiting = maintain_live(root, seconds=30, phase=0)
    assert waiting["recoverable_bytes"] == 0
    assert waiting["physical_bytes_released"] == 0
    assert payload.is_file()


def test_upgrade_defers_the_copy_when_the_reserve_would_break(tmp_path, monkeypatch):
    from app.gold.calculation_storage import MIGRATION, upgrade
    from app.gold.common import digest
    from app.gold.industrial import FREE_BYTES

    root = tmp_path / "gold"
    (root / "operations").mkdir(parents=True)
    operation = digest([MIGRATION, "pub"])
    journal = root / "operations" / f"bases-{operation}.json"
    atomic_json(journal, {"state": "PREPARED", "marker": 1})

    class Table:
        def file_uris(self):
            return []

    class Current:
        publication_id = "pub"

        def ref(self, name):
            return {"name": name, "uri": "tables/calculation_bases"}

        def table(self, name):
            return Table()

    monkeypatch.setattr(
        "app.gold.calculation_storage.shutil.disk_usage",
        lambda path: type("Usage", (), {"free": FREE_BYTES})(),
    )
    assert upgrade(root, Current()) is False
    assert json.loads(journal.read_text(encoding="utf-8"))["marker"] == 1
    assert not (root / BASES_URI).exists()

    journal.unlink()
    assert upgrade(root, Current()) is False
    assert list((root / "operations").glob("*.json")) == []
