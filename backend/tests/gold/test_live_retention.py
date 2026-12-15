"""Compact Gold Live archive: resumable copy, equivalence, and measured candidates."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from os import environ
from pathlib import Path
from threading import Event
from time import perf_counter
from types import SimpleNamespace

import pyarrow as pa
import pytest
from deltalake import CommitProperties, DeltaTable, write_deltalake

from app.gold.common import IntegrityError, atomic_json, digest, read_json
from app.gold.live_retention import (
    LEASE,
    T0,
    _eligible,
    _load_scores,
    _manifest,
    _tables_for,
    accredit,
    adopt_reader,
    audit_revision,
    capture_operation,
    inventory,
    migrate,
    note_capture,
    read_official,
    reader_ready,
)
from app.gold.publications import Snapshot, promote, promote_cas, reference
from app.gold.schemas import SCHEMAS

AFTER = datetime(2026, 11, 24, 11, 0)
BEFORE = datetime(2026, 11, 24, 9, 0)


def _row(name, **values):
    row = {}
    for field in SCHEMAS[name]:
        if field.name in values:
            row[field.name] = values[field.name]
        elif field.nullable:
            row[field.name] = None
        else:
            raise AssertionError(field.name)
    return row


def _write(root, name, rows, operation):
    path = root / "tables" / name
    mode = "overwrite" if (path / "_delta_log").exists() else "error"
    write_deltalake(
        path,
        pa.Table.from_pylist(rows, schema=SCHEMAS[name]),
        mode=mode,
        commit_properties=CommitProperties(custom_metadata={"gold_operation_id": operation}),
    )
    version = DeltaTable(str(path)).version()
    return reference(root, name, f"tables/{name}", version, operation)


def _score(identity, hour, penalty, calculated):
    return _row(
        "quality_scores",
        id_resultado=identity,
        id_produccion="production-1",
        tipo_ventana="HOUR",
        inicio=hour,
        fin=hour + timedelta(hours=1),
        corte=hour + timedelta(hours=1),
        seleccion_id="all",
        config_id="a" * 64,
        formula_version="shared-score-math-v1",
        total_penalty=penalty,
        normalized_score=penalty,
        evaluated_weight=1.0,
        estado_interpretacion="good",
        fecha_calculo=calculated,
    )


def _component(identity, contribution):
    return _row(
        "quality_score_components",
        id_resultado=identity,
        componente="MIA",
        score=contribution,
        peso=1.0,
        contribucion=contribution,
        basis_reference="basis-1",
    )


def test_archive_reads_merged_delta_strings_with_arrow_23(tmp_path, monkeypatch):
    import pyarrow.parquet as pq

    root = tmp_path / "published"
    op = "b" * 64
    other = AFTER + timedelta(hours=1)

    def zc_detail(identity, basis):
        return _row(
            "zc_score_details",
            id_resultado=identity,
            target_percent=95.0,
            actual_percent=90.0,
            loss_points=5.0,
            score=5.0,
            peso=1.0,
            contribucion=5.0,
            muestras=6,
            basis_reference=basis,
        )

    def zc_basis(identity, hour, count):
        return _row(
            "zc_window_bases",
            id_base_zc=identity,
            origen_fenix="AV21",
            id_maquina_contador=1,
            tipo_ventana="HOUR",
            inicio=hour,
            fin=hour + timedelta(hours=1),
            corte=hour + timedelta(hours=1),
            seleccion_id="all",
            rueda=count,
            teoricos=100,
            muestras=6,
        )

    values = {
        "quality_scores": (
            "id_resultado",
            [
                _score("old", BEFORE, 1, AFTER),
                _score("wanted", AFTER, 1, AFTER),
                _score("other", other, 3, AFTER),
            ],
            [_score("wanted", AFTER, 4, AFTER)],
        ),
        "quality_score_components": (
            "id_resultado",
            [_component("wanted", 1), _component("other", 3)],
            [_component("wanted", 4)],
        ),
        "zc_score_details": (
            "id_resultado",
            [zc_detail("wanted", "previous"), zc_detail("other", "other-basis")],
            [zc_detail("wanted", "wanted-basis")],
        ),
        "zc_window_bases": (
            "id_base_zc",
            [zc_basis("wanted-basis", AFTER, 85), zc_basis("other-basis", other, 50)],
            [zc_basis("wanted-basis", AFTER, 90)],
        ),
    }
    refs = []
    for name, (key, initial, update) in values.items():
        path = root / "tables" / name
        write_deltalake(
            path,
            pa.Table.from_pylist(initial, schema=SCHEMAS[name]),
            partition_by=["id_produccion"] if name == "quality_scores" else None,
        )
        table = DeltaTable(str(path))
        table.merge(
            pa.Table.from_pylist(update, schema=SCHEMAS[name]),
            f"t.{key} = s.{key}",
            source_alias="s",
            target_alias="t",
            commit_properties=CommitProperties(custom_metadata={"gold_operation_id": op}),
        ).when_matched_update_all().execute()
        merged = DeltaTable(str(path))
        assert merged.version() == 1
        assert any(
            pa.types.is_string_view(pq.read_schema(uri).field(key).type)
            for uri in merged.file_uris()
        )
        refs.append(reference(root, name, f"tables/{name}", 1, op))
    promote(
        root,
        refs,
        environment="test",
        plant="AV",
        input_id=None,
        operation_id=op,
        generation=1,
        previous=None,
        coverage=[],
    )
    calls = {}
    original = Snapshot.rows

    def trace(snapshot, name, **kwargs):
        assert snapshot._scoped and snapshot.publication_id == op
        calls[name] = kwargs
        return original(snapshot, name, **kwargs)

    monkeypatch.setattr(Snapshot, "rows", trace)
    manifest = _manifest(root, op)
    scores = _load_scores(root, manifest, {"old", "wanted"}, hours=[("production-1", AFTER)])
    assert [(row["id_resultado"], row["total_penalty"]) for row in scores] == [("wanted", 4)]
    tables = _tables_for(root, manifest, scores)
    assert tables["quality_score_components"] == [_component("wanted", 4)]
    assert tables["zc_score_details"] == [zc_detail("wanted", "wanted-basis")]
    assert tables["zc_window_bases"] == [zc_basis("wanted-basis", AFTER, 90)]
    for name in values:
        assert calls[name]["pushdown"] is False
        assert any(op == "in" for _, op, _ in calls[name]["file_pruning_predicate"])
    assert {row["id_resultado"] for row in _load_scores(root, manifest)} == {"wanted", "other"}

    monkeypatch.setattr(Snapshot, "rows", original)
    assert migrate(root)["exported"] == 2
    zc = _write(
        root,
        "zc_window_bases",
        [zc_basis("wanted-basis", AFTER, 99), values["zc_window_bases"][1][1]],
        "counter-revision",
    )
    promote_cas(
        root,
        [zc],
        environment="test",
        plant="AV",
        input_id=None,
        operation_id="counter-revision",
        coverage=[],
    )
    assert migrate(root)["exported"] == 1
    accredit(root)
    adopt_reader(root)
    record = next(item for item in read_official(root) if item["id_resultado"] == "wanted")
    assert record["semantic"]["counters"][0]["rueda"] == 99


def _publish(root, operation, scores, components, generation, previous=None, alerts=None):
    refs = [
        _write(root, "quality_scores", scores, operation),
        _write(root, "quality_score_components", components, operation),
    ]
    if alerts is not None:
        refs.append(_write(root, "ar_intervals", alerts, operation))
    elif (root / "tables" / "ar_intervals" / "_delta_log").exists():
        current = DeltaTable(str(root / "tables" / "ar_intervals"))
        refs.append(
            reference(root, "ar_intervals", "tables/ar_intervals", current.version(), operation)
        )
    promote(
        root,
        refs,
        environment="test",
        plant="AV",
        input_id=None,
        operation_id=operation,
        generation=generation,
        previous=previous,
        coverage=[],
    )


def _alert(closed):
    return _row(
        "ar_intervals",
        id_tramo="stop-1",
        id_observacion="observation-1",
        origen_fenix="AV21",
        linea="L1",
        referencia_origen="evidence/open-alert.json",
        id_produccion="production-1",
        codigo_ar_original=1,
        espacio_defecto="MIA",
        codigo_defecto="D1",
        fecha_on=AFTER,
        fecha_off=AFTER + timedelta(minutes=5) if closed else None,
        maquina_is=1,
        status_original=1,
        tipo_original=1,
        modelo_original="M",
        molde=1,
        zona="ZF",
        regla_atribucion="test",
    )


def test_migration_is_resumable_and_matches_without_recalculation(tmp_path):
    root = tmp_path / "gold"
    later = AFTER + timedelta(hours=1)
    early = _score("early", BEFORE, 1.0, BEFORE)
    first = _score("hour-1", AFTER, 2.0, AFTER)
    second = _score("hour-2", later, 3.0, later)
    components = [
        _component("early", 1.0),
        _component("hour-1", 2.0),
        _component("hour-2", 3.0),
    ]
    _publish(root, "pub-1", [early, first, second], components, 1)
    assert datetime(2026, 11, 24, 10, 20) == T0
    assert migrate(root, budget=1)["status"] == "PARTIAL"
    same = _score("hour-1", AFTER, 2.0, AFTER + timedelta(minutes=5))
    revised = _score("hour-1", AFTER, 9.0, AFTER + timedelta(hours=2))
    _publish(root, "pub-2", [early, same, second], components, 2, "pub-1")
    _publish(
        root,
        "pub-3",
        [early, revised, second],
        [_component("early", 1.0), _component("hour-1", 9.0), _component("hour-2", 3.0)],
        3,
        "pub-2",
    )
    assert migrate(root, budget=1)["status"] == "PARTIAL"
    assert migrate(root, budget=10)["status"] == "COMPLETE"
    assert migrate(root, budget=10)["exported"] == 0
    with pytest.raises(IntegrityError, match="not complete"):
        accredit(tmp_path / "empty")
    proof = accredit(root)
    assert proof["publication_id"] == "pub-3"
    assert proof["closures"] == 2
    assert proof["equal"] is True
    assert proof["archive_root"]
    assert proof["retention_days"] is None
    official = {
        row["score"]["id_resultado"]: row["score"]["total_penalty"] for row in read_official(root)
    }
    assert official == {"hour-1": 9.0, "hour-2": 3.0}
    files = list((root / "live-archive" / "days").rglob("*.parquet"))
    indexed = []
    for path in (root / "live-archive" / "days").glob("*/index.json"):
        indexed.extend(read_json(path)["revisions"])
    retired = [row["revision"] for row in indexed if not row["official"]]
    fragments = {path.relative_to(root / "live-archive").as_posix() for path in files}
    assert {row["fragment"] for row in indexed} <= fragments
    assert len(retired) == 1
    assert audit_revision(root, retired[0])["semantic"]["score"]["total_penalty"] == 2.0
    with pytest.raises(IntegrityError, match="accreditation"):
        adopt_reader(tmp_path / "missing")
    adopt_reader(root)
    assert {
        row["score"]["id_resultado"] for row in read_official(root, production_id="production-1")
    } == {
        "hour-1",
        "hour-2",
    }
    assert capture_operation(root, result_ids=("hour-1", "early"))["status"] == "CAPTURED"


def proof_revision(root):
    return read_official(root)[0]["revision"]


def test_inventory_measures_unreachable_files_and_blocks_recovery(tmp_path):
    root = tmp_path / "gold"
    score = _score("hour-1", AFTER, 1.0, AFTER)
    component = _component("hour-1", 1.0)
    _publish(root, "pub-1", [score], [component], 1, alerts=[_alert(True)])
    _publish(root, "pub-2", [score], [component], 2, "pub-1", alerts=[_alert(True)])
    _publish(root, "pub-3", [score], [component], 3, "pub-2", alerts=[_alert(True)])
    ack = root / "evidence" / "index" / "ack"
    ack.mkdir(parents=True)
    (ack / "old.json").write_text("{}")
    denied = inventory(root)
    assert denied["reason"] == "NOT_ADOPTED"
    assert denied["releasable"] == []
    assert migrate(root, budget=10)["status"] == "COMPLETE"
    accredit(root)
    adopt_reader(root)
    measured = inventory(root)
    assert measured["status"] == "MEASURED"
    assert measured["retention_days"] is None
    assert measured["archive_bytes"] > 0
    assert measured["releasable_bytes"] > 0
    assert {item["kind"] for item in measured["releasable"]} >= {"delta-data", "index-ack"}
    leased = inventory_with_lease(root, "pub-1")
    protected = _publication_files(root, "pub-1")
    assert protected
    assert protected.isdisjoint({item["path"] for item in leased["releasable"]})
    open_root = tmp_path / "open"
    _publish(open_root, "pub-1", [score], [component], 1, alerts=[_alert(False)])
    (open_root / "evidence" / "index" / "ack").mkdir(parents=True)
    (open_root / "evidence" / "index" / "ack" / "old.json").write_text("{}")
    assert migrate(open_root, budget=10)["status"] == "COMPLETE"
    accredit(open_root)
    adopt_reader(open_root)
    opened = inventory(open_root)
    assert "index-ack" not in {item["kind"] for item in opened["releasable"]}
    pending = root / "operations"
    pending.mkdir()
    atomic_json(pending / "pending.json", {"state": "PREPARED"})
    blocked = inventory(root)
    assert blocked["reason"] == "INCOMPLETE_JOURNAL"
    assert blocked["releasable"] == []
    assert blocked["releasable_bytes"] == 0
    (pending / "pending.json").unlink()
    log = next((root / "tables").rglob("00000000000000000000.json"))
    log.unlink()
    assert inventory(root)["reason"] == "LOG_GAP"


def _publication_files(root, publication_id):
    snap = Snapshot.open(root, publication_id=publication_id)
    found = set()
    for ref in snap.manifest["tables"]:
        table = DeltaTable(str(root / ref["uri"]), version=ref["delta_version"])
        for uri in table.file_uris():
            found.add(Path(uri).resolve().relative_to(root.resolve()).as_posix())
    return found


def test_archive_failure_is_recorded_for_recovery(tmp_path, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("archive disk")

    monkeypatch.setattr("app.gold.live_retention.note_capture", broken)
    from app.gold.publications import _capture_live_archive

    _capture_live_archive(tmp_path)
    assert list((tmp_path / "live-archive" / "failures").glob("*.json"))


def test_concurrent_publication_does_not_become_official(tmp_path, monkeypatch):
    import app.gold.live_retention as retention

    root = tmp_path / "gold"
    score = _score("hour-1", AFTER, 1.0, AFTER)
    _publish(root, "pub-1", [score], [_component("hour-1", 1.0)], 1)
    original = retention._records

    def advance(*args):
        records = original(*args)
        _publish(root, "pub-2", [score], [_component("hour-1", 2.0)], 2, "pub-1")
        return records

    monkeypatch.setattr(retention, "_records", advance)
    deferred = capture_operation(root, result_ids=["hour-1"])
    assert deferred["status"] == "DEFERRED"
    assert not deferred["persisted_ids"]
    assert list((root / "live-archive").rglob("*.parquet")) == []


def test_history_api_uses_compact_reader_only_after_accreditation(tmp_path, monkeypatch):
    root = tmp_path / "gold"
    score = _score("hour-1", AFTER, 4.0, AFTER)
    _publish(root, "pub-1", [score], [_component("hour-1", 4.0)], 1)
    monkeypatch.setattr("app.gold.live_archive.live_epoch", lambda: BEFORE)
    from app.gold.live_archive import archive

    settings = SimpleNamespace(resolved_gold_root=root, gold_live_timezone="Europe/Madrid")
    assert migrate(root, budget=10)["status"] == "COMPLETE"
    accredit(root)
    adopt_reader(root)
    page = archive(settings, None, moment=datetime(2026, 11, 25, 12, 0))
    assert page["source"] == "compact"
    shown = [
        result for shift in page["shifts"] for hour in shift["hours"] for result in hour["results"]
    ]
    assert shown and shown[0]["state"] == "pending"
    assert shown[0]["result_id"] is None


def test_many_confirmed_delta_versions_do_not_reopen_unchanged_scores(tmp_path, monkeypatch):
    import app.gold.live_retention as retention

    root = tmp_path / "gold"
    versions = int(environ.get("FENIX_ARCHIVE_TEST_VERSIONS", "40"))
    initial = [_score(f"score-{i:03}", AFTER, 1.0, AFTER) for i in range(120)]
    _publish(root, "pub-1", initial, [_component("score-000", 1.0)], 1)
    tables = _manifest(root)["tables"]
    score_ref = next(row for row in tables if row["name"] == "quality_scores")
    component = next(row for row in tables if row["name"] == "quality_score_components")
    delta = DeltaTable(str(root / score_ref["uri"]))
    previous = "pub-1"
    for number in range(1, versions + 1):
        operation = f"pub-{number + 1}"
        properties = CommitProperties(custom_metadata={"gold_operation_id": operation})
        if number % 40 == 0 or number == versions:
            # A real MERGE periodically rewrites the file; only fecha_calculo changes.
            correction = _score("score-000", AFTER, 1.0, AFTER + timedelta(seconds=number))
            delta.merge(
                pa.Table.from_pylist([correction], schema=SCHEMAS["quality_scores"]),
                "t.id_resultado = s.id_resultado",
                source_alias="s",
                target_alias="t",
                commit_properties=properties,
            ).when_matched_update_all().execute()
        else:
            delta.create_write_transaction(
                [], "append", delta.schema(), commit_properties=properties
            )
        delta.update_incremental()
        assert delta.version() == number
        receipt = {
            "delta_version": number,
            "operation_id": operation,
            "table_id": score_ref["table_id"],
        }
        uri = f"receipts/{digest(['quality_scores', receipt])}.json"
        atomic_json(root / uri, receipt)
        promote(
            root,
            [{**score_ref, **receipt, "receipt_reference": uri}, component],
            environment="test",
            plant="AV",
            input_id=None,
            operation_id=operation,
            generation=number + 1,
            previous=previous,
            coverage=[],
        )
        previous = operation
    # Presence on disk does not make an abandoned manifest official.
    abandoned = dict(_manifest(root), publication_id="abandoned")
    abandoned.pop("manifest_hash")
    abandoned["manifest_hash"] = digest(abandoned)
    atomic_json(root / "publications" / "abandoned.json", abandoned)
    original = retention._load_scores
    queries = []

    def traced(*args, **kwargs):
        assert kwargs["result_ids"]
        queries.append(len(kwargs["result_ids"]))
        return original(*args, **kwargs)

    monkeypatch.setattr(retention, "_load_scores", traced)
    started = perf_counter()
    result = migrate(root, budget=500)
    took = perf_counter() - started
    print(f"{versions + 1} Delta versions: {took:.3f} s, score lookups={queries}")
    assert result["status"] == "COMPLETE"
    assert result["exported"] == 120
    assert result["publications_seen"] == versions + 1
    assert queries == [120]
    assert len(list((root / "live-archive" / "days").rglob("*.parquet"))) == 1


def test_archive_migration_allows_real_gold_promotion_during_parquet_write(tmp_path, monkeypatch):
    import app.gold.live_retention as retention

    root = tmp_path / "gold"
    score = _score("hour-1", AFTER, 1.0, AFTER)
    _publish(root, "pub-1", [score], [_component("hour-1", 1.0)], 1)
    writing = Event()
    resume = Event()
    write = retention.pq.write_table

    def paused(*args, **kwargs):
        writing.set()
        assert resume.wait(timeout=20)
        return write(*args, **kwargs)

    monkeypatch.setattr(retention.pq, "write_table", paused)
    with ThreadPoolExecutor(1) as pool:
        migrating = pool.submit(migrate, root)
        try:
            assert writing.wait(timeout=20)
            revised = _write(root, "quality_score_components", [_component("hour-1", 2.0)], "pub-2")
            result = promote_cas(
                root,
                [revised],
                environment="test",
                plant="AV",
                input_id=None,
                operation_id="pub-2",
                coverage=[],
                lock_timeout=2,
            )
            assert result["publication_id"] == "pub-2"
            note_capture(root)
        finally:
            resume.set()
        first = migrating.result(timeout=20)
    assert first["status"] == "PARTIAL"
    assert first["cursor"]["publication_id"] == "pub-1"
    assert read_json(root / "live-archive" / "pending.json")["jobs"]
    final = migrate(root)
    assert final["status"] == "COMPLETE"
    assert final["exported"] == 1
    assert not read_json(root / "live-archive" / "pending.json")["jobs"]
    accredit(root)
    adopt_reader(root)
    assert read_official(root)[0]["components"] == [["MIA", 2.0, 1.0, 2.0]]


def test_legacy_cursor_400_preserves_fragments_and_applies_details_and_withdrawal(tmp_path):
    root = tmp_path / "gold"
    score = _score("hour-1", AFTER, 1.0, AFTER)
    other = _score("hour-2", AFTER, 2.0, AFTER)
    components = [_component("hour-1", 1.0), _component("hour-2", 2.0)]
    _publish(root, "pub-400", [score, other], components, 400)
    assert migrate(root)["exported"] == 2
    archive = root / "live-archive"
    archived = {path: path.read_bytes() for path in archive.rglob("*.parquet")}
    state = read_json(archive / "root.json")
    retained = state["days"]
    refs = _manifest(root)["tables"]
    promote(
        root,
        refs,
        environment="test",
        plant="AV",
        input_id=None,
        operation_id="pub-401",
        coverage=[],
        generation=401,
        previous="pub-400",
    )
    # Schema of the existing in-progress cursor, including its offset and generation.
    state["cursor"] = {
        "publication_id": "pub-401",
        "generation": 400,
        "after": "hour-1",
        "complete": False,
    }
    atomic_json(archive / "root.json", state)
    revised = _write(
        root, "quality_score_components", [_component("hour-1", 9.0), components[1]], "pub-402"
    )
    promote_cas(
        root,
        [revised],
        environment="test",
        plant="AV",
        input_id=None,
        operation_id="pub-402",
        coverage=[],
    )
    after_detail = migrate(root)
    assert after_detail["exported"] == 1
    assert after_detail["cursor"]["generation"] == 401
    index = read_json(archive / "days" / "2026-11-24" / "index.json")
    detail = next(
        item for item in index["revisions"] if item["id_resultado"] == "hour-1" and item["official"]
    )
    assert detail["components"] == [["MIA", 9.0, 1.0, 9.0]]
    scores = _write(root, "quality_scores", [score], "pub-403")
    promote_cas(
        root,
        [scores],
        environment="test",
        plant="AV",
        input_id=None,
        operation_id="pub-403",
        coverage=[],
    )
    assert migrate(root)["status"] == "COMPLETE"
    assert read_json(archive / "root.json")["days"] == retained
    accredit(root)
    adopt_reader(root)
    assert [item["id_resultado"] for item in read_official(root)] == ["hour-1"]
    assert all(path.read_bytes() == data for path, data in archived.items())
    withdrawn = [read_json(path) for path in (archive / "withdrawals").glob("hour-2-*.json")]
    assert len(withdrawn) == 1 and withdrawn[0]["reason"] == "WITHDRAWN"
    assert audit_revision(root, withdrawn[0]["revision"])["score"]["total_penalty"] == 2.0
    assert migrate(root)["publications_seen"] == 0


def test_legacy_queue_above_json_budget_does_not_block_delta_migration(tmp_path):
    root = tmp_path / "gold"
    score = _score("hour-1", AFTER, 1.0, AFTER)
    _publish(root, "pub-1", [score], [_component("hour-1", 1.0)], 1)
    pending = root / "live-archive" / "pending.json"
    atomic_json(pending, {"jobs": [{"result_ids": ["a" * 64] * 62_000}]})
    assert pending.stat().st_size > 4_000_000
    assert inventory(root)["reason"] == "PENDING"
    assert migrate(root)["exported"] == 1
    assert read_json(pending)["jobs"] == []


def test_archive_hint_replaces_large_legacy_queue_without_losing_closures(tmp_path):
    root = tmp_path / "gold"
    score = _score("hour-1", AFTER, 1.0, AFTER)
    _publish(root, "pub-1", [score], [_component("hour-1", 1.0)], 1)
    pending = root / "live-archive" / "pending.json"
    atomic_json(pending, {"jobs": [{"result_ids": ["a" * 64] * 62_000}]})
    before = pending.stat().st_size
    note_capture(root)
    fixed = pending.stat()
    assert before > 4_000_000 and fixed.st_size < 128
    for _ in range(10):
        note_capture(root)
    assert pending.stat().st_mtime_ns == fixed.st_mtime_ns
    _publish(root, "pub-2", [score], [_component("hour-1", 2.0)], 2, "pub-1")
    note_capture(root)
    assert read_json(pending) == {"jobs": [{"publication_id": "pub-2"}]}
    assert migrate(root)["status"] == "COMPLETE"
    assert read_json(pending)["jobs"] == []
    accredit(root)
    adopt_reader(root)
    assert read_official(root)[0]["components"] == [["MIA", 2.0, 1.0, 2.0]]


def test_archive_gap_preserves_confirmed_cursor_and_files(tmp_path):
    root = tmp_path / "gold"
    score = _score("hour-1", AFTER, 1.0, AFTER)
    _publish(root, "pub-1", [score], [_component("hour-1", 1.0)], 1)
    complete = migrate(root)["cursor"]
    _publish(root, "pub-2", [score], [_component("hour-1", 2.0)], 2, "pub-1")
    log = root / "tables" / "quality_score_components" / "_delta_log"
    (log / "00000000000000000001.json").rename(log / "unavailable.json")
    archive = root / "live-archive"
    fragments = set(archive.rglob("*.parquet"))
    with pytest.raises(IntegrityError, match="Delta log gap"):
        migrate(root)
    assert read_json(archive / "root.json")["cursor"] == complete
    assert set(archive.rglob("*.parquet")) == fragments


def test_missing_historical_delta_file_reports_version_and_resumes_after_restore(tmp_path):
    root = tmp_path / "gold"
    score = _score("hour-1", AFTER, 1.0, AFTER)
    _publish(root, "pub-1", [score], [_component("hour-1", 1.0)], 1)
    cursor = migrate(root)["cursor"]
    table = Snapshot.open(root, scoped=True).table("quality_score_components")
    former = Path(table.file_uris()[0])
    _publish(root, "pub-2", [score], [_component("hour-1", 2.0)], 2, "pub-1")
    hidden = former.with_suffix(".backup")
    former.rename(hidden)
    plan = {}
    first = migrate(root, plan=plan)
    assert first["status"] == "HISTORY_DATA_MISSING"
    assert first["cursor"] == cursor
    assert first["blocked"] == {
        "publication": "pub-2",
        "previous_publication": "pub-1",
        "table": "quality_score_components",
        "delta_uri": "tables/quality_score_components",
        "delta_version": 0,
        "missing_file": former.relative_to(root).as_posix(),
    }
    assert migrate(root, plan=plan)["cursor"] == cursor
    hidden.rename(former)
    assert migrate(root, plan=plan)["status"] == "COMPLETE"
    assert read_official(root)[0]["components"] == [["MIA", 2.0, 1.0, 2.0]]


def test_crossing_hour_and_original_presentation(tmp_path):
    from app.gold.live_archive import presented_detail
    from app.gold.live_view import presented_result
    from app.gold.scoring import LIVE_PARTIAL_MIA_FORMULA

    crossing = _score("cross", datetime(2026, 11, 24, 10, 0), 1.0, AFTER)
    early = _score("early", BEFORE, 1.0, BEFORE)
    assert [row["id_resultado"] for row in _eligible({"quality_scores": [crossing, early]})] == [
        "cross"
    ]
    end = AFTER + timedelta(hours=1)
    production = {
        "id_produccion": "production-1",
        "linea": "L1",
        "id_maquina_fenix": 3,
        "fecha_inicio_zc": AFTER,
        "codigo_modelo_botella": "BOT",
    }
    score = {
        "id_resultado": "cross",
        "corte": end,
        "formula_version": LIVE_PARTIAL_MIA_FORMULA,
        "total_penalty": 4.0,
        "normalized_score": 4.0,
        "evaluated_weight": 1.0,
        "estado_interpretacion": "partial",
        "reference_id": None,
        "config_id": None,
    }
    scope = {
        "period_end": end,
        "estado": "WAITING_DEPENDENCY",
        "reason_code": "SOURCE_COVERAGE_PENDING",
        "evidence_reference": None,
    }
    shown = presented_result(
        score,
        scope,
        production,
        floor=T0,
        left=AFTER,
        right=end,
        manifest={"tables": []},
        archive=True,
    )
    assert shown.state == "pending"
    assert shown.total_penalty is None
    assert shown.partial_subtotal is None
    detail = presented_detail("pub-1", score, scope, {}, {}, None)
    assert detail["score"]["total_penalty"] is None
    assert detail["missing"] == ["configuration", "quality_score_components"]
    root = tmp_path / "gold"
    _publish(root, "pub-1", [crossing], [_component("cross", 1.0)], 1)
    assert migrate(root, budget=10)["exported"] == 1


def test_pending_jobs_resume_after_migration_and_history_stays_compact(tmp_path, monkeypatch):
    root = tmp_path / "gold"
    monkeypatch.setattr("app.gold.live_archive.live_epoch", lambda: T0)
    first = _score("hour-1", AFTER, 2.0, AFTER)
    _publish(root, "pub-1", [first], [_component("hour-1", 2.0)], 1)
    assert migrate(root, budget=10)["status"] == "COMPLETE"
    accredit(root)
    adopt_reader(root)
    corrected = _score("hour-1", AFTER, 9.0, AFTER + timedelta(hours=1))
    _publish(root, "pub-2", [corrected], [_component("hour-1", 9.0)], 2, "pub-1")
    note_capture(root)
    assert inventory(root)["reason"] == "PENDING"
    resumed = migrate(root, budget=1)
    assert resumed["exported"] == 1
    assert not read_json(root / "live-archive" / "pending.json")["jobs"]
    from app.gold.live_archive import archive

    settings = SimpleNamespace(resolved_gold_root=root, gold_live_timezone="Europe/Madrid")
    page = archive(settings, None, moment=datetime(2026, 11, 25, 12, tzinfo=UTC))
    assert page["source"] == "compact"
    penalties = [
        result["partial_subtotal"] if result["total_penalty"] is None else result["total_penalty"]
        for shift in page["shifts"]
        for hour in shift["hours"]
        for result in hour["results"]
        if result["result_id"] == "hour-1"
    ]
    assert 9.0 in penalties or penalties == []
    retired = [
        row["revision"]
        for path in (root / "live-archive" / "days").glob("*/index.json")
        for row in read_json(path)["revisions"]
        if row["id_resultado"] == "hour-1" and not row["official"]
    ]
    assert retired
    assert audit_revision(root, retired[0])["semantic"]["score"]["total_penalty"] == 2.0
    from app.gold.live_retention import compact_detail

    served = compact_detail(root, "hour-1", T0, datetime(2026, 11, 25, 12))
    assert served["source"] == "compact"
    assert served["score"]["total_penalty"] == 9.0


def test_reader_ready_is_read_only(tmp_path, monkeypatch):
    root = tmp_path / "gold"
    archive = root / "live-archive" / "days" / "2026-11-24"
    archive.mkdir(parents=True)
    (archive / "fragment.parquet").write_bytes(b"parquet")
    relative = "days/2026-11-24/fragment.parquet"
    proof = {
        "equal": True,
        "fragments": [relative],
        "archive_root": digest(sorted([relative])),
        "publication_id": "pub-1",
        "source": "archive",
    }
    atomic_json(root / "live-archive" / "accreditation.json", proof)
    atomic_json(root / "live-archive" / "reader.json", proof)
    before = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}

    def refuse_mkdir(*_args, **_kwargs):
        raise AssertionError("reader_ready created a directory")

    def refuse_lock(*_args, **_kwargs):
        raise AssertionError("reader_ready acquired a write lock")

    monkeypatch.setattr(Path, "mkdir", refuse_mkdir)
    monkeypatch.setattr("app.gold.live_retention.portalocker.Lock", refuse_lock)
    assert reader_ready(root) is True
    assert reader_ready(tmp_path / "missing") is False
    after = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    assert after == before


def inventory_with_lease(root, publication_id):
    readers = root / "readers"
    readers.mkdir()
    atomic_json(
        readers / "reader.json",
        {
            "schema_id": LEASE,
            "publication_id": publication_id,
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
    )
    try:
        return inventory(root)
    finally:
        for path in readers.glob("*.json"):
            path.unlink()


def test_compact_trend_only_reads_parquet_in_the_requested_shift_page(tmp_path, monkeypatch):
    from app.gold import live_retention

    root = tmp_path / "gold"
    early, week, recent = AFTER, AFTER + timedelta(days=5), AFTER + timedelta(days=9)
    scores = [
        _score(key, stamp, 1.0, stamp)
        for key, stamp in [("early", early), ("week", week), ("recent", recent)]
    ]
    _publish(root, "pub-1", scores, [], 1)
    assert migrate(root)["status"] == "COMPLETE"
    opened = []
    read = live_retention.pq.read_table

    def track(path, **kwargs):
        opened.append(path.parent.name)
        return read(path, **kwargs)

    monkeypatch.setattr(live_retention.pq, "read_table", track)
    end = recent + timedelta(hours=1)
    trend = live_retention.compact_page(root, T0, end, end, require_ready=False, shift_count=21)
    assert len(trend["shifts"]) == 21
    assert opened == [week.date().isoformat(), recent.date().isoformat()]
    opened.clear()
    page = live_retention.compact_page(root, T0, end, end, require_ready=False)
    assert len(page["shifts"]) == 6 and page["next_before"] > trend["next_before"]
    assert opened == [recent.date().isoformat()]
