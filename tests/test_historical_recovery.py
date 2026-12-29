import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import portalocker
import pytest
from deltalake import DeltaTable
from test_mp9 import line
from test_pipeline_runtime import pipeline_config as pipeline_config

from ingesta_delta_lake.common import ConfigurationError, IntegrityError
from ingesta_delta_lake.historical_recovery import (
    discover_recovery,
    recover_history,
    recovery_sources,
)
from ingesta_delta_lake.pipeline_intake import Intake
from ingesta_delta_lake.pipeline_runtime import PipelineWorker
from ingesta_delta_lake.sources import parse_name


def _live_config(config):
    return replace(
        config,
        timestamp_policy="local_naive_test_v1",
        line_by_origin=(("AV21", "AV21"),),
    )


def test_recovery_root_uses_parent_folder_and_existing_name_parser(tmp_path):
    root = tmp_path / "DANTA"
    folder = root / "AV21"
    folder.mkdir(parents=True)
    (folder / "13122026_00008_LISTA_DEFECTOS.csv").write_text("x\n", encoding="utf-8")
    (folder / "13122026_92028_LISTA_AR.csv").write_text("x\n", encoding="utf-8")
    sources = recovery_sources(root, ("AV21", "AV22"))
    candidates, errors = discover_recovery(sources)
    assert not errors
    assert {item.origin for item in candidates} == {"AV21"}
    assert {item.family for item in candidates} == {"LISTA_DEFECTOS", "LISTA_AR"}
    assert (
        parse_name("13122026_00008_LISTA_DEFECTOS.csv", "LISTA_DEFECTOS") == "2026-12-13T00:00:08"
    )
    assert parse_name("13122026_92028_LISTA_AR.csv", "LISTA_AR") == "2026-12-13T09:20:28"


def test_missing_recovery_root_is_rejected(tmp_path):
    with pytest.raises(ConfigurationError, match="inexistente"):
        recovery_sources(tmp_path / "missing", ("AV21",))


def test_historical_capture_does_not_wait_for_live_stability(
    config, pipeline_config, tmp_path, monkeypatch
):
    from ingesta_delta_lake import historical_recovery as recovery
    from ingesta_delta_lake.sources import capture as live_capture

    live = _live_config(config)
    source = live.sources[0][1]
    (source / "SIP_MODELO.csv").write_text("754;3081/360;1;\n", encoding="utf-8")
    folder = tmp_path / "DANTA" / "AV21"
    folder.mkdir(parents=True)
    (folder / "13122026_060800_SIP_MODELO.csv").write_text("801;REC/001;1;\n", encoding="utf-8")
    worker = PipelineWorker(pipeline_config, "live", live)
    seen = []

    def wrapped(*args, **kwargs):
        seen.append((Path(args[2]).name, kwargs.get("settle", True)))
        return live_capture(*args, **kwargs)

    monkeypatch.setattr(recovery, "capture", wrapped)
    report = recover_history(worker, tmp_path / "DANTA", include_live_sources=True, batch_files=8)
    assert report["failed"] == 0
    assert ("13122026_060800_SIP_MODELO.csv", False) in seen
    assert ("SIP_MODELO.csv", True) in seen


def test_recovery_ingests_historical_mp9_and_is_idempotent(config, pipeline_config, tmp_path):
    live = _live_config(config)
    source = live.sources[0][1]
    (source / "SIP_MODELO.csv").write_text("754;3081/360;1;\n", encoding="utf-8")
    recovery = tmp_path / "DANTA" / "AV21"
    recovery.mkdir(parents=True)
    (recovery / "13122026_060800_SIP_MODELO.csv").write_text("754;3081/360;1;\n", encoding="utf-8")
    (recovery / "16122026_060800_MP9_CAMBIO_MODELO.csv").write_text(
        line(1557, 754, on="16/12/2026 6:08:00", machine=4),
        encoding="utf-8",
    )
    (recovery / "18122026_060800_MP9_CAMBIO_MODELO.csv").write_text(
        line(1557, 754, on="16/12/2026 6:08:00", off="18/12/2026 6:07:00", machine=4),
        encoding="utf-8",
    )
    worker = PipelineWorker(pipeline_config, "live", live)
    first = recover_history(worker, tmp_path / "DANTA", include_live_sources=True)
    assert first["sources_complete"] is True, first
    assert first["complete"] is False
    assert first["derived_pending"]
    assert first["captured"] >= 3
    table = DeltaTable(str(worker.storage.silver / live.plant / "mp9_cambio_modelo"))
    rows = table.to_pyarrow_table().to_pylist()
    productions = [row for row in rows if row["ID"] == 1557]
    assert len(productions) == 1
    assert productions[0]["FECHA_OFF"] is not None
    request = json.loads((worker.storage.exchange / "force_score_recalc.json").read_text())
    assert request["start"] == "2026-12-13T00:00:00"
    assert request["reuse_prior_results"] is False
    assert request["origins"] == ["AV21"]
    second = recover_history(worker, tmp_path / "DANTA", include_live_sources=True)
    assert second["sources_complete"] is True, second
    assert second["complete"] is False
    assert second["derived_pending"]
    assert second["captured"] == 0
    again_request = json.loads((worker.storage.exchange / "force_score_recalc.json").read_text())
    assert again_request["start"] == request["start"]
    assert again_request["reuse_prior_results"] is False
    if again_request["end"] == request["end"]:
        assert again_request["request_id"] == request["request_id"]
    again = DeltaTable(str(worker.storage.silver / live.plant / "mp9_cambio_modelo"))
    assert again.version() == table.version()
    assert len([row for row in again.to_pyarrow_table().to_pylist() if row["ID"] == 1557]) == 1


def test_recovery_can_rebuild_catalog_without_requesting_gold_rescoring(
    config, pipeline_config, tmp_path
):
    live = _live_config(config)
    source = live.sources[0][1]
    (source / "SIP_MODELO.csv").write_text("754;3081/360;1;\n", encoding="utf-8")
    recovery = tmp_path / "DANTA" / "AV21"
    recovery.mkdir(parents=True)
    (recovery / "16122026_060800_MP9_CAMBIO_MODELO.csv").write_text(
        line(1557, 754, on="16/12/2026 6:08:00", machine=4),
        encoding="utf-8",
    )
    worker = PipelineWorker(pipeline_config, "live", live)
    report = recover_history(
        worker, tmp_path / "DANTA", include_live_sources=True, publish_force_scores=False
    )
    assert report["sources_complete"] is True, report
    assert "force_score_recalc" not in report
    assert not (worker.storage.exchange / "force_score_recalc.json").exists()
    table = DeltaTable(str(worker.storage.silver / live.plant / "mp9_cambio_modelo"))
    assert [row for row in table.to_pyarrow_table().to_pylist() if row["ID"] == 1557]


def test_recovery_refuses_to_write_while_live_holds_the_worker_lock(
    config, pipeline_config, tmp_path
):
    live = _live_config(config)
    recovery = tmp_path / "DANTA" / "AV21"
    recovery.mkdir(parents=True)
    (recovery / "13122026_060800_SIP_MODELO.csv").write_text("1;3081/360;1;\n", encoding="utf-8")
    worker = PipelineWorker(pipeline_config, "live", live)
    worker.prepare()
    lock = worker.storage.checkpoint / "worker.lock"
    with portalocker.Lock(str(lock), mode="a", timeout=0):
        with pytest.raises(portalocker.exceptions.LockException):
            recover_history(worker, tmp_path / "DANTA", include_live_sources=False)


def test_recovery_resumes_from_its_own_checkpoint(config, pipeline_config, tmp_path):
    live = _live_config(config)
    recovery = tmp_path / "DANTA" / "AV21"
    recovery.mkdir(parents=True)
    (live.sources[0][1] / "SIP_MODELO.csv").write_text("754;3081/360;1;\n", encoding="utf-8")
    (recovery / "13122026_060800_SIP_MODELO.csv").write_text("801;REC/001;1;\n", encoding="utf-8")
    (recovery / "14122026_060800_SIP_MODELO.csv").write_text("800;TEST/001;1;\n", encoding="utf-8")
    worker = PipelineWorker(pipeline_config, "live", live)
    partial = recover_history(
        worker, tmp_path / "DANTA", include_live_sources=True, turns=1, batch_files=1
    )
    assert partial["complete"] is False
    assert partial["captured"] == 1
    finished = recover_history(worker, tmp_path / "DANTA", include_live_sources=True, batch_files=1)
    assert finished["sources_complete"] is True, finished
    assert finished["complete"] is False
    assert finished["derived_pending"]
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        state = json.loads(intake.setting("historical_recovery"))
        assert state["complete"] is False
        assert state["derived_pending"] == finished["derived_pending"]
        captured = {
            Path(row[0]).name
            for row in intake.db.execute("SELECT source_path FROM inputs WHERE family='SIP_MODELO'")
        }
    assert {"13122026_060800_SIP_MODELO.csv", "14122026_060800_SIP_MODELO.csv"} <= captured


def test_history_lane_cannot_run_live_recovery(config, pipeline_config, tmp_path):
    worker = PipelineWorker(pipeline_config, "history", _live_config(config))
    (tmp_path / "DANTA" / "AV21").mkdir(parents=True)
    with pytest.raises(IntegrityError, match="Live"):
        recover_history(worker, tmp_path / "DANTA")


def test_recovery_keeps_omissions_pending_and_deduplicates_danta_by_delivery(
    config, pipeline_config, tmp_path, monkeypatch
):
    from ingesta_delta_lake import historical_recovery as recovery

    live = _live_config(config)
    root = tmp_path / "DANTA"
    directory = root / "AV21"
    directory.mkdir(parents=True)
    for name in ("12122026_235000", "13122026_001000", "13122026_002000"):
        (directory / f"{name}_LISTA_RECH.csv").write_bytes(b"")
    (live.sources[0][1] / "13122026_001000_LISTA_RECH.csv").write_bytes(b"")
    (directory / "13122026_001000_CONT_ZC.csv").write_bytes(b"")
    worker = PipelineWorker(pipeline_config, "live", live)
    blocked = set()

    def transform(cfg, executor):
        if cfg.family == "LISTA_RECH" and not blocked:
            blocked.add(cfg.intake_ids[0])
        return {
            "status": "NO_CHANGE",
            "complete": True,
            "source_files": len(set(cfg.intake_ids) - blocked),
        }, 0

    def record(intake, cfg, result, seconds):
        intake.acknowledge(cfg.intake_ids, result, published_at="2026-12-14T01:00:00")

    monkeypatch.setattr(worker, "transform", transform)
    monkeypatch.setattr(worker, "record", record)
    monkeypatch.setattr(recovery, "_process_derived", lambda *_: {})
    report = recover_history(worker, root, batch_files=10)
    assert report["captured"] == 3 and report["skipped_hash"] == 1
    assert report["before_start"] == 1 and not report["complete"]
    assert report["processed"]["LISTA_RECH"] == report["processed"]["CONT_ZC"] == 1
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        assert {row[2] for row in recovery._pending_inputs(intake)} == blocked
    blocked.clear()
    monkeypatch.setattr(
        worker,
        "transform",
        lambda cfg, _: ({"status": "APPLIED", "source_files": len(cfg.intake_ids)}, 0),
    )
    resumed = recover_history(worker, root, batch_files=10)
    assert resumed["complete"] and resumed["captured"] == 0
    assert resumed["processed"]["LISTA_RECH"] == 1 and resumed["processed"]["CONT_ZC"] == 0


def test_associations_split_bad_interval_without_skipping_earlier_days(
    config, pipeline_config, tmp_path, monkeypatch
):
    from ingesta_delta_lake import historical_recovery as recovery

    worker = PipelineWorker(pipeline_config, "live", _live_config(config))
    path = replace(worker.source, family="LISTA_RECH").control_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    visited = []

    def run(worker, intake, family, ids, window=None):
        if window:
            left, right = window
            if left <= "2026-12-15T12:00:00" < right:
                return {"status": "FAILED", "error": "bad interval"}
            visited.append(window)
        return {"status": "NO_CHANGE", "complete": True}

    monkeypatch.setattr(recovery, "_run_family", run)
    pending = recovery._process_derived(
        worker, None, ("2026-12-13T00:00:00", "2026-12-30T00:00:00")
    )
    assert list(pending) == ["ASIGNACION_PRODUCCION_RAMAL:2026-12-15T12:00:00..2026-12-15T13:00:00"]
    assert min(visited)[0] == "2026-12-13T00:00:00" and max(visited)[1] == "2026-12-30T00:00:00"
