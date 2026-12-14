from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pyarrow.dataset as ds
import pytest
from fastapi.testclient import TestClient

from app.factory import create_app
from app.gold.common import IntegrityError, atomic_json, canonical
from app.gold.pipeline import _live_mia_references, run
from app.gold.publications import Snapshot
from app.gold.score_policy import ScorePolicy
from app.gold.sqlite_migration import (
    commit,
    config_document,
    official_payload,
    simulator_record,
    stage,
)
from app.gold.sqlite_publications import DATABASE, SQLitePublisher, SQLiteSnapshot, sqlite_envelope

from .test_api import gold_api as gold_api
from .test_mia_moments import CUT, DEFECT, _samples, calculate, stats
from .test_pipeline import CUTOFF, bundle
from .test_pipeline import calculation as calculation
from .test_score_policy import native as native


def test_native_worker_persists_gold_and_normal_api_reads_without_delta(
    tmp_path, calculation, gold_api, monkeypatch, native
):
    client, delta_root = gold_api
    inputs, score = calculation
    root = tmp_path / "sqlite"
    atomic_json(root / "native-sqlite.json", {"schema_id": "fenix-gold-sqlite-v1"})
    result = run(
        inputs.root,
        root,
        bundle=bundle(),
        config=score,
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
        lane="all",
    )
    assert result["status"] == "PUBLISHED"
    current = Snapshot.open(root, require_gold_contract=True)
    original = Snapshot.open(delta_root, require_gold_contract=True)
    for table in (
        "productions",
        "production_capacity",
        "quality_scores",
        "quality_score_components",
        "mia_reference_values",
        "publication_scope_status",
        "ar_window_bases",
        "zc_window_bases",
    ):

        def records(snapshot, name):
            return sorted(
                [
                    {
                        k: v
                        for k, v in row.items()
                        if k
                        not in {
                            "basis_publication_id",
                            "fecha_calculo",
                            "last_successful_discovery",
                            "plant_key",
                            "machine_key",
                            "model_key",
                            "defect_key",
                            "date_key",
                        }
                    }
                    for row in snapshot.rows(name)
                ],
                key=canonical,
            )

        assert records(current, table) == records(original, table), table
    assert (root / DATABASE).is_file()
    assert original.rows("inspection_bases")
    assert current.rows("inspection_bases") == []
    assert not (root / "tables").exists()
    assert not (root / "operations").exists()
    assert not (root / "runs").exists()
    settings = client.app.state.settings.model_copy(update={"gold_root": root})
    monkeypatch.setenv("FENIX_LIVE_T0", "2026-11-01T00:00:00")
    score = next(
        row
        for row in current.rows("quality_scores")
        if row["tipo_ventana"] == "HOUR" and row["formula_version"] == "shared-score-math-v1"
    )
    ScorePolicy(root, timezone="Europe/Madrid", interval=600).effective(
        CUTOFF, score["config_id"], publication=current.publication_id
    )
    pin, identity = current.publication_id, score["id_resultado"]
    api = TestClient(create_app(settings))
    for path in (
        "/api/live/scores",
        "/api/live/version",
        "/api/live/archive",
        f"/api/live/archive/{pin}/{identity}",
        "/api/live/configuration",
        "/api/live/configuration/productions",
    ):
        response = api.get(path)
        assert response.status_code == 200, (path, response.text)
    individual = api.post(
        f"/api/live/configuration/simulate/{pin}/{identity}", json={"changes": {}}
    )
    assert individual.status_code == 200, individual.text
    comparison = individual.json()
    assert comparison["official"] == comparison["simulated"]
    batch = api.post(
        "/api/live/configuration/simulate",
        json={
            "start": score["inicio"].isoformat(),
            "end": score["fin"].isoformat(),
            "changes": {},
            "production": score["id_produccion"],
        },
    )
    assert batch.status_code == 200, batch.text
    assert batch.json()["complete"] == 1


def test_one_thousand_cycles_keep_atomic_pins_and_reuse_disk(tmp_path, gold_api):
    _, original = gold_api
    prod = Snapshot.open(original, scoped=True).rows("productions")[0]
    for key in ("plant_key", "machine_key", "model_key", "defect_key", "date_key"):
        prod[key] = None
    root = tmp_path / "sqlite"
    atomic_json(root / "native-sqlite.json", {"schema_id": "fenix-gold-sqlite-v1"})
    source = SimpleNamespace(
        root=tmp_path / "input",
        manifest={"plant": "AV", "environment": "test"},
        publication_id="first",
    )
    writer = SQLitePublisher(root, environment="test", plant="AV")

    def publish(row):
        return writer.publish(
            source, {"productions": [row]}, config_id="math", cutoff=CUTOFF.isoformat(), coverage=[]
        )

    initial = publish(prod)
    first = Snapshot.open(root)
    assert publish(prod) == {"status": "UNCHANGED", "publication_id": initial["publication_id"]}
    stop = Event()

    def read():
        hits = 0
        while not stop.is_set():
            pinned = Snapshot.open(root)
            try:
                [row] = pinned.rows(
                    "productions",
                    file_pruning_predicate=[("id_produccion", "=", prod["id_produccion"])],
                    expression=ds.field("id_produccion").cast("string") == prod["id_produccion"],
                )
            except FileNotFoundError:
                continue  # The writer committed two more generations before the reader began.
            assert row["id_produccion"] == prod["id_produccion"]
            hits += 1
        return hits

    changes = 0
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(read)
        try:
            for attempt in range(1, 1001):
                source.publication_id = str(attempt)
                if attempt % 100 == 1:
                    writer = SQLitePublisher(root, environment="test", plant="AV")
                row = dict(prod, codigo_modelo_botella=f"model-{attempt // 50}")
                result = publish(row)
                changes += int(result["status"] == "PUBLISHED")
        finally:
            stop.set()
        assert reading.result(timeout=10) > 0
    assert changes == 21
    head = Snapshot.open(root)
    assert head.rows("productions")[0]["codigo_modelo_botella"] == "model-20"
    with pytest.raises(FileNotFoundError):
        first.rows("productions")
    before = (root / DATABASE).stat().st_size
    assert before < 2 * 1024 * 1024
    assert not list(Path(root).rglob("*.parquet"))
    assert not (root / "publications").exists()

    def interrupt(stage):
        if stage == "promoted":
            raise IntegrityError("interrupted after staging")

    writer = SQLitePublisher(root, environment="test", plant="AV", failpoint=interrupt)
    source.publication_id = "interrupted"
    with pytest.raises(IntegrityError, match="interrupted"):
        publish(dict(prod, codigo_modelo_botella="not committed"))
    assert Snapshot.open(root).publication_id == head.publication_id


def test_frozen_source_can_be_staged_twice_without_creating_a_serving_marker(
    tmp_path, gold_api, monkeypatch, native
):
    _, original = gold_api
    expected = Snapshot.open(original, scoped=True)
    target = tmp_path / "staging"
    target.mkdir()
    before = (original / "current.json").read_bytes()
    monkeypatch.setenv("FENIX_LIVE_T0", "2026-11-01T00:00:00")
    copied = stage(original, target)
    assert copied["source_publication"] == expected.publication_id
    assert copied["status"] == "STAGED"
    _, manifest = sqlite_envelope(target)
    sql = SQLiteSnapshot(target, manifest)
    rows = expected.rows("quality_scores")
    assert sorted(sql.rows("quality_scores"), key=canonical) == sorted(rows, key=canonical)
    assert stage(original, target)["tables"] == copied["tables"]
    assert not (target / "native-sqlite.json").exists()
    assert (original / "current.json").read_bytes() == before


def test_native_moments_revise_one_sample_without_using_future_or_delta(tmp_path):
    root = tmp_path / "sqlite"
    atomic_json(root / "native-sqlite.json", {"schema_id": "fenix-gold-sqlite-v1"})
    source = SimpleNamespace(
        root=tmp_path / "input",
        manifest={"plant": "AV", "environment": "test"},
        publication_id="first",
    )
    writer = SQLitePublisher(root, environment="test", plant="AV")
    prior = CUT - timedelta(hours=2)
    revised = CUT - timedelta(minutes=10)
    future = CUT + timedelta(minutes=10)
    sets, values = _samples([(prior, {"A": 1.0}), (revised, {"A": 3.0}), (future, {"A": 99.0})])
    options = dict(config_id="math", cutoff=CUT.isoformat(), coverage=[])
    writer.publish(source, dict(mia_reference_sets=sets, mia_reference_values=values), **options)
    source.publication_id = "corrected"
    sets, values = _samples([(prior, {"A": 1.0}), (revised, {"A": 7.0}), (future, {"A": 99.0})])
    writer.publish(source, dict(mia_reference_sets=sets, mia_reference_values=values), **options)
    current = Snapshot.open(root)
    desired = {"A": {DEFECT: 5.0}}
    telemetry = {}
    got = _live_mia_references(
        current, [(CUT, desired, {}, {}, False, True)], {}, "catalog", 100, None, telemetry
    )
    expected = calculate(desired, CUT, sets, values)
    assert got[0] == expected[0]
    assert stats((got[0], got[1][CUT])) == pytest.approx(stats(expected), rel=1e-13)
    assert got[1][CUT]["A"]["sets"] == expected[1]["A"]["sets"]
    assert telemetry["mia_reference_index"]["parquet_candidates"] == 0


def test_commit_keeps_files_when_t0_is_absent(tmp_path, monkeypatch):
    monkeypatch.delenv("FENIX_LIVE_T0", raising=False)
    root = tmp_path / "gold"
    root.mkdir()
    (root / "current.json").write_text("{}", encoding="utf-8")
    with pytest.raises(IntegrityError, match="T0"):
        commit(root)
    assert (root / "current.json").is_file()
    assert not (root / "native-sqlite.json").exists()


def test_missing_archive_fragment_blocks_deletion(tmp_path, gold_api, monkeypatch):
    _, original = gold_api
    monkeypatch.setenv("FENIX_LIVE_T0", "2026-11-01T00:00:00")
    day = original / "live-archive" / "days" / "2026-11-24"
    day.mkdir(parents=True)
    atomic_json(
        day / "index.json",
        {
            "schema_id": "gold-live-day-v1",
            "revisions": [
                {
                    "id_resultado": "missing",
                    "revision": "absent",
                    "hour": "2026-11-24T11:00:00",
                    "official": True,
                    "fragment": "days/2026-11-24/missing.parquet",
                }
            ],
        },
    )
    (original / "sentinel.parquet").write_bytes(b"keep")
    with pytest.raises(IntegrityError, match="missing"):
        commit(original)
    assert (original / "current.json").is_file()
    assert (original / "sentinel.parquet").is_file()
    assert not (original / "native-sqlite.json").exists()


def test_commit_deletes_delta_after_archive_revisions_and_simulator_bases(
    tmp_path, gold_api, monkeypatch
):
    import json
    import sqlite3
    import zlib

    import pyarrow as pa
    import pyarrow.parquet as pq

    from app.gold.common import canonical, digest
    from app.gold.compact_results import APPLICATION
    from app.gold.live_retention import audit_revision

    _, original = gold_api
    monkeypatch.setenv("FENIX_LIVE_T0", "2026-11-01T00:00:00")
    expected = Snapshot.open(original, scoped=True).rows("quality_scores")
    day = original / "live-archive" / "days" / "2026-11-24"
    day.mkdir(parents=True)

    def payload(revision):
        return json.dumps(
            {
                "hour": "2026-11-24T11:00:00",
                "id_resultado": "archived-hour",
                "revision": revision,
                "score": {
                    "fin": "2026-11-24T12:00:00",
                    "id_resultado": "archived-hour",
                    "total_penalty": 3.0,
                },
                "semantic": {},
            },
            sort_keys=True,
        )

    official, retired = payload("rev-official"), payload("rev-old")
    pq.write_table(
        pa.table(
            {
                "hour": ["2026-11-24T11:00:00", "2026-11-24T11:00:00"],
                "id_resultado": ["archived-hour", "archived-hour"],
                "payload": [official, retired],
                "revision": ["rev-official", "rev-old"],
            }
        ),
        day / "piece.parquet",
    )
    atomic_json(
        day / "index.json",
        {
            "schema_id": "gold-live-day-v1",
            "revisions": [
                {
                    "fragment": "days/2026-11-24/piece.parquet",
                    "hour": "2026-11-24T11:00:00",
                    "id_resultado": "archived-hour",
                    "official": True,
                    "revision": "rev-official",
                },
                {
                    "fragment": "days/2026-11-24/piece.parquet",
                    "hour": "2026-11-24T11:00:00",
                    "id_resultado": "archived-hour",
                    "official": False,
                    "revision": "rev-old",
                },
            ],
        },
    )
    (original / "configs").mkdir(exist_ok=True)
    (original / "configs" / "cfg.json").write_text('{"score": {"w": 1}}', encoding="utf-8")
    document = {
        "config": None,
        "reference": None,
        "scope": {},
        "score": {"id_resultado": "sim-1"},
        "tables": {},
    }
    key = digest(document)
    base = original / "simulator" / "results.sqlite"
    base.parent.mkdir()
    db = sqlite3.connect(base)
    db.execute(f"PRAGMA application_id={APPLICATION}")
    db.execute("CREATE TABLE objects(hash TEXT PRIMARY KEY, payload BLOB NOT NULL)")
    db.execute(
        "CREATE TABLE results(result_id TEXT PRIMARY KEY, production TEXT, start TEXT, "
        "cut TEXT, state TEXT, publication TEXT, revision TEXT)"
    )
    db.execute("CREATE TABLE applied(singleton INTEGER PRIMARY KEY, publication TEXT)")
    db.execute("INSERT INTO objects VALUES(?,?)", (key, zlib.compress(canonical(document))))
    db.execute(
        "INSERT INTO results VALUES(?,?,?,?,?,?,?)",
        ("sim-1", "p", "2026-11-24T10:00:00", None, "READY", "pub", key),
    )
    db.execute("INSERT INTO applied VALUES(1,?)", ("pub",))
    db.commit()
    db.close()
    done = commit(original)
    assert done["status"] == "RETIRED"
    assert done["t0"] == "2026-11-01T00:00:00"
    assert done["within_budget"] is True
    assert done["deleted_bytes"] > 0
    assert done["remaining_bytes"] <= 2 * 1024**3
    assert not list(original.rglob("*.parquet"))
    assert not (original / "current.json").exists()
    assert not (original / "publications").exists()
    assert not base.exists()
    assert (original / "native-sqlite.json").is_file()
    assert (original / DATABASE).is_file()
    kept = Snapshot.open(original).rows("quality_scores")
    assert sorted(kept, key=canonical) == sorted(expected, key=canonical)
    assert official_payload(original, "archived-hour")["score"]["total_penalty"] == 3.0
    assert audit_revision(original, "rev-old")["score"]["total_penalty"] == 3.0
    assert simulator_record(original, "sim-1")["publication"] == "pub"
    assert config_document(original, "cfg")["score"]["w"] == 1
    again = commit(original)
    assert again["status"] == "NATIVE"
    assert again["remaining_bytes"] <= done["remaining_bytes"]
