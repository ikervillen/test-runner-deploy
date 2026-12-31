from datetime import datetime

from app.gold import business_history


class _Head:
    publication_id = "head"


def test_previous_revisions_reads_each_table_once_for_the_changed_set(monkeypatch):
    scores = {}
    incoming = []
    parts = {}
    for index in range(8):
        identity = f"score-{index}"
        start = datetime(2026, 12, 30, 8)
        scores[identity] = {
            "id_resultado": identity,
            "tipo_ventana": "HOUR",
            "inicio": start,
            "fin": datetime(2026, 12, 30, 9),
            "corte": datetime(2026, 12, 30, 9),
            "config_id": "cfg",
            "reference_id": "ref",
            "total_penalty": 1,
            "formula_version": "v1",
            "estado": "READY",
            "id_produccion": "p1",
            "fecha_calculo": start,
        }
        incoming.append({**scores[identity], "total_penalty": 2})
        parts[identity] = [{"id_resultado": identity, "componente": "MIA", "basis_reference": "b"}]

    calls = []

    def grouped(snapshot, name, key, values, **_kwargs):
        calls.append((name, tuple(sorted(values))))
        if name == "quality_score_components":
            return {identity: parts[identity] for identity in values}
        if name == "publication_scope_status":
            return {
                identity: [
                    {
                        "scope_id": identity,
                        "period_end": scores[identity]["corte"],
                    }
                ]
                for identity in values
            }
        return {identity: [] for identity in values}

    basis_calls = []

    def basis(_root, _source, selected, *, components_by_result=None):
        basis_calls.append(len(selected))
        for score in selected:
            yield score["id_resultado"], {"productions": []}, {}

    monkeypatch.setattr(business_history, "_groups", grouped)
    monkeypatch.setattr(business_history, "_basis_tables", basis)
    monkeypatch.setattr(business_history, "configuration", lambda _root, _identity: {})
    monkeypatch.setattr(business_history, "replay", lambda _record: None)

    revisions = business_history.previous_revisions(
        None,
        _Head(),
        scores,
        {
            "quality_scores": incoming,
            "score_components": [
                {
                    "id_resultado": identity,
                    "componente": "MIA",
                    "score": 1.0,
                    "peso": 1.0,
                    "contribucion": 1.0,
                    "basis_reference": "b",
                }
                for identity in scores
            ],
        },
        "2026-12-31T09:00:00",
    )

    assert len(revisions) == 8
    assert basis_calls == [8]
    assert calls[0][0] == "quality_score_components"
    assert len(calls[0][1]) == 8
    assert calls[1] == ("publication_scope_status", tuple(sorted(scores)))
    assert business_history.LAST_REVISION_STATS["candidates"] == 8
    assert business_history.LAST_REVISION_STATS["revised"] == 8
    assert business_history.LAST_REVISION_STATS["scope_queries"] == 1


def _revision_fixture(count):
    scores = {}
    incoming = []
    parts = {}
    for index in range(count):
        identity = f"score-{index}"
        start = datetime(2026, 12, 30, 8)
        scores[identity] = {
            "id_resultado": identity,
            "tipo_ventana": "HOUR",
            "inicio": start,
            "fin": datetime(2026, 12, 30, 9),
            "corte": datetime(2026, 12, 30, 9),
            "config_id": "cfg",
            "reference_id": "ref",
            "total_penalty": 1,
            "formula_version": "v1",
            "estado": "READY",
            "id_produccion": "p1",
            "fecha_calculo": start,
        }
        incoming.append({**scores[identity], "total_penalty": 2})
        parts[identity] = [
            {
                "id_resultado": identity,
                "componente": "MIA",
                "score": 1.0,
                "peso": 1.0,
                "contribucion": 1.0,
                "basis_reference": "b",
            }
        ]
    rows = {
        "quality_scores": incoming,
        "score_components": [
            {
                "id_resultado": identity,
                "componente": "MIA",
                "score": 1.0,
                "peso": 1.0,
                "contribucion": 1.0,
                "basis_reference": "b",
            }
            for identity in scores
        ],
    }
    return scores, parts, rows


def test_revision_query_count_stays_constant_as_history_grows(monkeypatch):
    measured = {}
    for count in (1, 8, 32, 64, 128, 256):
        scores, parts, rows = _revision_fixture(count)
        calls = []

        def grouped(snapshot, name, key, values, *, rows=parts, cuts=scores, seen=calls, **_kwargs):
            seen.append(name)
            if name == "quality_score_components":
                return {identity: rows[identity] for identity in values}
            if name == "publication_scope_status":
                return {
                    identity: [{"scope_id": identity, "period_end": cuts[identity]["corte"]}]
                    for identity in values
                }
            return {identity: [] for identity in values}

        def basis(_root, _source, selected, *, components_by_result=None):
            for score in selected:
                yield score["id_resultado"], {"productions": []}, {}

        monkeypatch.setattr(business_history, "_groups", grouped)
        monkeypatch.setattr(business_history, "_basis_tables", basis)
        monkeypatch.setattr(business_history, "configuration", lambda _root, _identity: {})
        monkeypatch.setattr(business_history, "replay", lambda _record: None)
        revisions = business_history.previous_revisions(
            None, _Head(), scores, rows, "2026-12-31T09:00:00"
        )
        measured[count] = (len(revisions), len(calls), calls.count("publication_scope_status"))
    assert measured[1][1] == measured[256][1]
    assert all(item[0] == count and item[2] == 1 for count, item in measured.items())


def test_identical_closed_scores_are_discarded_before_replay(monkeypatch):
    scores, parts, rows = _revision_fixture(4)
    rows["quality_scores"] = [dict(score) for score in scores.values()]
    calls = []

    def grouped(snapshot, name, key, values, **_kwargs):
        calls.append(name)
        return {identity: parts[identity] for identity in values}

    monkeypatch.setattr(business_history, "_groups", grouped)
    revisions = business_history.previous_revisions(
        None, _Head(), scores, rows, "2026-12-31T09:00:00"
    )
    assert revisions == []
    assert calls == ["quality_score_components"]
    assert business_history.LAST_REVISION_STATS["unchanged"] == 4


def test_pending_operation_index_rebuilds_when_a_journal_appears(tmp_path):
    from app.gold.common import atomic_json
    from app.gold.publications import pending_journals, remember_pending

    root = tmp_path / "published"
    operations = root / "operations"
    operations.mkdir(parents=True)
    atomic_json(operations / "acked.json", {"operation_id": "acked", "state": "ACKNOWLEDGED"})
    remember_pending(root, "acked", "ACKNOWLEDGED")
    atomic_json(
        operations / "open.json",
        {"operation_id": "open", "state": "PREPARED", "receipts": {}},
    )
    pending = pending_journals(root)
    assert [path.name for path in pending] == ["open.json"]


def test_preparation_journal_without_writes_is_discarded_on_recovery(tmp_path):
    from types import SimpleNamespace

    from app.gold.common import read_json
    from app.gold.independent_runtime import Worker
    from app.gold.publications import _begin_preparation, pending_journals

    root = tmp_path / "gold"
    published = root / "published"
    _begin_preparation(published, "op-1", "input-1", "base-1", "2026-12-31T09:00:00")
    journal = published / "operations" / "op-1.json"
    assert journal.is_file()
    assert read_json(journal)["state"] == "PREPARING"
    assert [path.name for path in pending_journals(published)] == ["op-1.json"]

    worker = Worker.__new__(Worker)
    worker.root = root
    worker.lane = "live"
    worker.acknowledged = set()
    worker.policy = SimpleNamespace()
    assert worker.recover_publication() is None
    assert not journal.exists()
    assert pending_journals(published) == []


def test_preparation_journal_with_receipts_is_not_discarded(tmp_path):
    from types import SimpleNamespace

    import pytest

    from app.gold.common import IntegrityError, atomic_json
    from app.gold.independent_runtime import Worker
    from app.gold.publications import _begin_preparation

    root = tmp_path / "gold"
    published = root / "published"
    _begin_preparation(published, "op-1", "input-1", "base-1", "2026-12-31T09:00:00")
    journal = published / "operations" / "op-1.json"
    state = {
        "operation_id": "op-1",
        "state": "PREPARING",
        "receipts": {"quality_scores": {"uri": "tables/quality_scores"}},
    }
    atomic_json(journal, state)
    worker = Worker.__new__(Worker)
    worker.root = root
    worker.lane = "live"
    worker.acknowledged = set()
    worker.policy = SimpleNamespace()
    with pytest.raises(IntegrityError, match="writes before hashes"):
        worker.recover_publication()
    assert journal.is_file()


def test_progress_keeps_the_last_confirmed_publication(tmp_path):
    from app.gold.common import atomic_json, read_json
    from app.gold.independent_runtime import Worker

    worker = Worker.__new__(Worker)
    worker.lane = "live"
    worker.root = tmp_path
    (tmp_path / "checkpoint").mkdir()
    atomic_json(
        tmp_path / "checkpoint" / "health.json",
        {"status": "PUBLISHED", "publication_id": "pub-1", "lane": "live"},
    )
    worker._progress("LIVE_SYNCING", export_seconds=1.2)
    health = read_json(tmp_path / "checkpoint" / "health.json")
    assert health["status"] == "PUBLISHED"
    assert health["publication_id"] == "pub-1"
    assert health["phase"] == "LIVE_SYNCING"
    assert health["export_seconds"] == 1.2


def test_grouped_packages_restore_detail_components(monkeypatch):
    scores, parts, _rows = _revision_fixture(2)
    scopes = {
        identity: {"scope_id": identity, "period_end": scores[identity]["corte"]}
        for identity in scores
    }
    seen = []
    restored = [row for rows in parts.values() for row in rows]

    def grouped(snapshot, name, key, values, *, detail_components=None, **_kwargs):
        seen.append(detail_components == restored)
        return {identity: [] for identity in values}

    def basis(_root, _source, selected, *, components_by_result=None):
        for score in selected:
            yield score["id_resultado"], {"productions": []}, {}

    monkeypatch.setattr(business_history, "_groups", grouped)
    monkeypatch.setattr(business_history, "_basis_tables", basis)
    monkeypatch.setattr(business_history, "configuration", lambda _root, _identity: {})
    monkeypatch.setattr(business_history, "replay", lambda _record: None)
    business_history._packages(
        None,
        _Head(),
        list(scores.values()),
        scopes,
        components=parts,
    )
    assert seen
    assert all(seen)


def test_publish_records_preparation_before_revision_replay(tmp_path, monkeypatch):
    from app.gold.common import IntegrityError, read_json
    from app.gold.publications import Publisher

    from .test_publications import coverage_row, source

    snap = source(tmp_path / "input")
    root = tmp_path / "gold"
    Publisher(root, environment="test", plant="AV").publish(
        snap,
        {"publication_scope_status": [coverage_row()]},
        config_id="c",
        cutoff="cut",
        coverage=[],
    )

    def boom(*_args, **_kwargs):
        preparing = [
            path
            for path in (root / "operations").glob("*.json")
            if read_json(path).get("state") == "PREPARING"
        ]
        assert preparing, "preparation journal missing before validation"
        raise IntegrityError("stop after preparation")

    monkeypatch.setattr("app.gold.contracts.validate", boom)
    changed = {**coverage_row(), "estado": "WAITING_DEPENDENCY", "reason_code": "LATE"}
    try:
        Publisher(root, environment="test", plant="AV").publish(
            snap,
            {"publication_scope_status": [changed]},
            config_id="c",
            cutoff="cut-2",
            coverage=[],
        )
    except IntegrityError as error:
        assert "stop after preparation" in str(error)
    else:
        raise AssertionError("publication continued without the preparation interrupt")
    preparing = [
        path
        for path in (root / "operations").glob("*.json")
        if read_json(path).get("state") == "PREPARING"
    ]
    assert preparing


def test_long_live_cycle_still_reserves_maintenance(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from app.gold.independent_runtime import Worker

    worker = Worker.__new__(Worker)
    worker.lane = "live"
    worker.stop = SimpleNamespace(is_set=lambda: False)
    worker.maintenance_due = 0
    worker.last_cycle_seconds = 400
    worker.policy = SimpleNamespace(latency_seconds=300, poll_seconds=5)
    worker.root = tmp_path
    worker.acknowledged = set()
    worker.storage_plan = {}
    worker.maintenance_phase = 0
    calls = []

    monkeypatch.setattr("app.gold.common.live_epoch", lambda: "epoch")
    monkeypatch.setattr(
        "app.gold.business_history.advance",
        lambda *args, **kwargs: (
            calls.append(("advance", kwargs["seconds"])) or {"status": "INDEPENDENT"}
        ),
    )
    monkeypatch.setattr(
        "app.gold.maintenance.maintain_live",
        lambda *args, **kwargs: (
            calls.append(("maintain", kwargs["seconds"])) or {"status": "IDLE", "files": 0}
        ),
    )
    result = {}
    worker.maintain_storage(result)
    assert calls[0][0] == "advance"
    assert calls[1] == ("maintain", 2)
