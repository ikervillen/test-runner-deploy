import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_pipeline_runtime import pipeline_config as pipeline_config

from ingesta_delta_lake.ar_storage import ar_document_pin, ar_silver_pin
from ingesta_delta_lake.common import IntegrityError
from ingesta_delta_lake.pipeline_intake import Intake
from ingesta_delta_lake.pipeline_publications import (
    SilverSnapshot,
    confirmation_age,
    immutable_json,
    publish_family,
)
from ingesta_delta_lake.pipeline_runtime import PipelineWorker
from ingesta_delta_lake.sources import Snapshot


def test_immutable_publication_can_replay_a_processing_window(tmp_path):
    path = tmp_path / "control.json"
    window = ("2026-11-18T13:40:00", "2026-11-18T13:50:00")
    publication = {"family": "LISTA_AR", "processing_window": window, "version": 7}

    immutable_json(path, publication)
    original = path.read_bytes()
    immutable_json(path, publication)
    with pytest.raises(IntegrityError, match="identity was reused"):
        immutable_json(path, {**publication, "version": 8})
    assert path.read_bytes() == original


def test_ar_intake_only_reports_pending_captures_in_the_live_window(config, pipeline_config):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    start = datetime(2026, 11, 18, 9, 30)
    window = worker.policy.source_window(start)
    stamp = start.replace(tzinfo=UTC).isoformat()
    worker.ar_discovery = (stamp, set(), window)
    worker.ar_result = ("document", "semantic")
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        for origin in ("AV21", "AV22", "AV23", "AV31", "AV32"):
            intake.remember(
                "LISTA_AR",
                Snapshot(
                    origin,
                    f"/{origin}-old.csv",
                    "a" * 64,
                    "/bronze.csv",
                    10,
                    0,
                    stamp,
                    "2026-11-18T09:10:00",
                ),
            )
        current = intake.remember(
            "LISTA_AR",
            Snapshot(
                "AV32", "/current.csv", "b" * 64, "/bronze.csv", 10, 0, stamp, start.isoformat()
            ),
        )
        status_path = worker.storage.exchange / "ar-intake.json"
        worker.publish_ar_intake(intake)
        assert json.loads(status_path.read_text())["blocked_origins"] == ["AV32"]
        intake.acknowledge([current], {"status": "APPLIED"}, published_at=stamp)
        worker.publish_ar_intake(intake)
        status = json.loads(status_path.read_text())
        assert status["blocked_origins"] == []
        assert status["semantic_pin"] == "semantic"


@pytest.mark.parametrize(
    ("family", "initial", "conflict"),
    [
        ("SIP_DEFECTO", "1;400;Columpio;Columpio;0;", "1;400;Revision;Columpio;0;"),
        ("SIP_DEFECTO_STATUS", "21;1;Tiempo Real;1;TR;2;1;", "21;1;Revision;1;TR;2;1;"),
        ("SIP_DEFECTO_AR", "1;1;INSPECTION ZF;1;", "1;1;Revision ZF;1;"),
    ],
)
def test_ar_dictionaries_keep_document_identity_and_accredit_the_same_delta_across_windows(
    config, pipeline_config, family, initial, conflict
):
    path = config.sources[0][1] / f"{family}.csv"
    path.write_text(initial + "\n")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        worker.cycle(intake, phases=((family,),))
        first = SilverSnapshot.open(worker.storage)
        first_control = first.control(family)
        start = datetime(2026, 11, 18, 13, 40)
        previous = first.manifest
        for offset in range(5):
            window = start + timedelta(minutes=10 * offset)
            bounds = (window.isoformat(), (window + timedelta(minutes=10)).isoformat())
            current = publish_family(
                replace(worker.source, processing_window=bounds),
                worker.storage,
                lane="live",
                identity=worker.identity,
                family=family,
            )
            latest = SilverSnapshot.open(worker.storage)
            current_control = latest.control(family)
            assert current_control["processing_window"] == list(bounds)
            assert {k: v for k, v in first_control.items() if k != "processing_window"} == {
                k: v for k, v in current_control.items() if k != "processing_window"
            }
            assert current["tables"][family]["version"] == 0
            assert current["publication_id"] != previous["publication_id"]
            assert ar_document_pin(current) != ar_document_pin(previous)
            assert ar_silver_pin(current) == ar_silver_pin(first.manifest)
            previous = current
        worker.ar_discovery = (datetime.now(UTC).isoformat(), set(), None)
        worker.ar_result = ar_document_pin(first.manifest), ar_silver_pin(first.manifest)
        worker.publish_ar_intake(intake)
        path.write_text(conflict + "\n")
        worker.cycle(intake, phases=((family,),))
        reviewed = SilverSnapshot.open(worker.storage)
        assert reviewed.control(family)["cases"]
        assert reviewed.manifest["tables"][family]["version"] == 0

    status = json.loads((worker.storage.exchange / "ar-intake.json").read_text())
    assert status["pin"] == ar_document_pin(first.manifest)
    assert status["semantic_pin"] == ar_silver_pin(current)
    assert ar_silver_pin(reviewed.manifest) != status["semantic_pin"]


def test_reader_uses_confirmed_delta_without_opening_active_sqlite(
    config, pipeline_config, monkeypatch
):
    (config.sources[0][1] / "SIP_MODELO.csv").write_text("2;3082/360;1;\n")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        worker.cycle(intake, phases=(("SIP_MODELO",),))
    snapshot = SilverSnapshot.open(pipeline_config.live)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("Reader opened SQLite"))
    projection = snapshot.control("SIP_MODELO")
    assert projection["cases"] == []
    assert projection["meta"]["version"] == 0
    assert projection["processing_window"] is None
    rows = [r for b in snapshot.batches("SIP_MODELO", batch_size=10) for r in b.to_pylist()]
    assert rows == [{"id_modelo_fenix": 2, "codigo_modelo_botella": "3082/360"}]


def test_snapshot_stays_pinned_while_owner_publishes_next_version(config, pipeline_config):
    source = config.sources[0][1] / "SIP_MODELO.csv"
    source.write_text("2;3082/360;1;\n")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        worker.cycle(intake, phases=(("SIP_MODELO",),))
        first = SilverSnapshot.open(pipeline_config.live)
        source.write_text("2;3082/360;1;\n3;3083/360;1;\n")
        worker.cycle(intake, phases=(("SIP_MODELO",),))
    latest = SilverSnapshot.open(pipeline_config.live)
    assert first.table("SIP_MODELO").count() == 1
    assert latest.table("SIP_MODELO").count() == 2
    assert latest.manifest["parent"] == first.manifest["publication_id"]
    assert (
        SilverSnapshot.open(
            pipeline_config.live, publication_id=first.manifest["publication_id"]
        ).manifest
        == first.manifest
    )


def test_retention_is_based_on_confirmed_silver_not_industrial_time(config, pipeline_config):
    (config.sources[0][1] / "01012020_120000_SIP_MODELO.csv").write_text("2;3082/360;1;\n")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        worker.cycle(intake, phases=(("SIP_MODELO",),))
    snapshot = SilverSnapshot.open(pipeline_config.live)
    ref = snapshot.manifest["tables"]["SIP_MODELO"]
    confirmed = datetime.fromisoformat(ref["confirmed_at"])
    assert (
        confirmation_age(ref, confirmed + timedelta(hours=7))
        < pipeline_config.policy.retention_seconds
    )
    assert (
        confirmation_age(ref, confirmed + timedelta(hours=8))
        == pipeline_config.policy.retention_seconds
    )


def test_manifest_tampering_is_rejected(config, pipeline_config):
    with pytest.raises(IntegrityError, match="hash"):
        SilverSnapshot(
            pipeline_config.live,
            {"schema_id": "fenix-silver-snapshot-v1", "publication_id": "a" * 64, "tables": {}},
        )


def test_first_blocked_input_publishes_review_evidence_without_claiming_a_table(
    config, pipeline_config
):
    (config.sources[0][1] / "SIP_MODELO.csv").write_text("2;3082/360;1;\n2;3082/361;1;\n")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        result = worker.cycle(intake, phases=(("SIP_MODELO",),))
        assert result["SIP_MODELO"]["status"] == "BLOCKED"
    snapshot = SilverSnapshot.open(worker.storage)
    assert "SIP_MODELO" not in snapshot.manifest["tables"]
    projection = snapshot.control("SIP_MODELO")
    assert projection["version"] is None and projection["cases"]
    assert projection["meta"]["quality_hash"]


def test_association_artifacts_are_published_without_exposing_private_controls(
    config, pipeline_config
):
    from types import SimpleNamespace

    from ingesta_delta_lake.association_cas import read_blocks
    from ingesta_delta_lake.association_storage import artifact

    cfg = replace(config, publication_root=pipeline_config.live.exchange)
    descriptor = artifact(cfg, {"approved": "decision"})
    assert str(pipeline_config.live.exchange) in descriptor["path"]
    consumer = SimpleNamespace(control_root=pipeline_config.live.exchange / "artifacts")
    assert b'"approved":"decision"' in b"".join(read_blocks(consumer, descriptor))
    assert not config.control_root.exists()
