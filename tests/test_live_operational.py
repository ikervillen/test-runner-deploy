"""Definitive Live operational contract: current production first, then newest history."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from deltalake import DeltaTable
from test_lista_defectos import line
from test_pipeline_intake import policy as policy
from test_pipeline_runtime import pipeline_config as pipeline_config

from deployment.independent import ContainerPipelines, render
from ingesta_delta_lake.pipeline_intake import Intake, discover_lanes
from ingesta_delta_lake.pipeline_runtime import PipelineWorker
from ingesta_delta_lake.workers import run_phase

ROOT = Path(__file__).resolve().parents[1]
SMOKE = (ROOT / "scripts/smoke_independent_compose.py").read_text(encoding="utf-8")
T0 = "2026-10-14T12:00:00"


def _write_defectos(folder, stamp, date):
    (folder / f"{stamp}_LISTA_DEFECTOS.csv").write_text(line(date=date), encoding="utf-8")


def _defectos_table(worker):
    return worker.storage.silver / worker.source.plant / "lista_defectos"


def _pending_times(intake, ids):
    return [
        row[0]
        for row in intake.db.execute(
            "SELECT producer_time FROM inputs WHERE input_id IN ({})".format(
                ",".join("?" * len(ids))
            ),
            ids,
        )
    ]


def test_live_keeps_the_current_ten_minute_window_ahead_of_pending_history(
    config, pipeline_config, monkeypatch
):
    monkeypatch.setenv("FENIX_LIVE_T0", T0)
    config = replace(config, timestamp_policy="local_naive_test_v1")
    folder = config.sources[0][1]
    _write_defectos(folder, "14102026_120000", "14/10/2026 12:00:00")
    _write_defectos(folder, "15102026_120000", "15/10/2026 12:00:00")
    _write_defectos(folder, "16102026_120000", "16/10/2026 12:00:00")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        window, _ = worker.capture(intake)
        assert window.start.isoformat() == "2026-10-16T12:00:00"
        selected = worker.selected_config(intake, "LISTA_DEFECTOS", window)
        assert selected.processing_window == ("2026-10-16T12:00:00", "2026-10-16T12:10:00")
        assert _pending_times(intake, selected.intake_ids) == ["2026-10-16T12:00:00"]


def test_idle_live_recovers_pending_history_from_newest_to_oldest(
    config, pipeline_config, monkeypatch
):
    monkeypatch.setenv("FENIX_LIVE_T0", T0)
    config = replace(config, timestamp_policy="local_naive_test_v1")
    folder = config.sources[0][1]
    for stamp, date in (
        ("14102026_120000", "14/10/2026 12:00:00"),
        ("15102026_120000", "15/10/2026 12:00:00"),
        ("16102026_120000", "16/10/2026 12:00:00"),
    ):
        _write_defectos(folder, stamp, date)
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    recovered = []
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        for _ in range(3):
            window, _ = worker.capture(intake)
            selected = worker.selected_config(intake, "LISTA_DEFECTOS", window)
            recovered.append(selected.processing_window[0])
            intake.lots.claim(selected.intake_ids, worker.policy, datetime.now())
            result, seconds = worker.transform(selected, run_phase)
            assert result["status"] == "APPLIED"
            worker.record(intake, selected, result, seconds)
    assert recovered == [
        "2026-10-16T12:00:00",
        "2026-10-15T12:00:00",
        "2026-10-14T12:00:00",
    ]
    days = {
        value.day
        for value in DeltaTable(str(_defectos_table(worker)))
        .to_pyarrow_table()["FECHA"]
        .to_pylist()
    }
    assert days == {14, 15, 16}


def test_historical_capture_uses_the_newest_unseen_delivery_after_the_current_window(
    config, policy, tmp_path
):
    folder = config.sources[0][1]
    for stamp in ("14102026_120000", "15102026_120000", "16102026_120000"):
        (folder / f"{stamp}_SIP_MODELO.csv").write_text("1;OLD;1;\n", encoding="utf-8")
    lanes, window, errors = discover_lanes(config.sources, policy)
    assert not errors and window.start.isoformat() == "2026-10-16T12:00:00"
    candidates = lanes["live"] + lanes["history"]
    with closing(Intake(tmp_path / "intake.sqlite", lane="live", identity="live")) as intake:
        first = intake.capture_live(
            config, replace(policy, live_batch_files=1), candidates, window=window
        )
        assert first["captured"] == 1
        captured = [
            Path(row[0]).name
            for row in intake.db.execute("SELECT source_path FROM inputs ORDER BY rowid")
        ]
        assert captured == ["16102026_120000_SIP_MODELO.csv"]
        second = intake.capture_live(
            config, replace(policy, live_batch_files=1), candidates, window=window
        )
        assert second["captured"] == 1
        captured = [
            Path(row[0]).name
            for row in intake.db.execute("SELECT source_path FROM inputs ORDER BY rowid")
        ]
        assert captured == [
            "16102026_120000_SIP_MODELO.csv",
            "15102026_120000_SIP_MODELO.csv",
        ]


def test_restart_resumes_historical_recovery_without_republishing(
    config, pipeline_config, monkeypatch
):
    monkeypatch.setenv("FENIX_LIVE_T0", T0)
    config = replace(config, timestamp_policy="local_naive_test_v1")
    folder = config.sources[0][1]
    _write_defectos(folder, "14102026_120000", "14/10/2026 12:00:00")
    _write_defectos(folder, "16102026_120000", "16/10/2026 12:00:00")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        window, _ = worker.capture(intake)
        selected = worker.selected_config(intake, "LISTA_DEFECTOS", window)
        intake.lots.claim(selected.intake_ids, worker.policy, datetime.now())
        result, seconds = worker.transform(selected, run_phase)
        worker.record(intake, selected, result, seconds)
    version = DeltaTable(str(_defectos_table(worker))).version()
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        window, _ = worker.capture(intake)
        selected = worker.selected_config(intake, "LISTA_DEFECTOS", window)
        assert selected.processing_window[0] == "2026-10-14T12:00:00"
        intake.lots.claim(selected.intake_ids, worker.policy, datetime.now())
        result, seconds = worker.transform(selected, run_phase)
        worker.record(intake, selected, result, seconds)
        assert not intake.pending("LISTA_DEFECTOS", 10)
    table = DeltaTable(str(_defectos_table(worker)))
    assert table.version() == version + 1
    days = {value.day for value in table.to_pyarrow_table()["FECHA"].to_pylist()}
    assert days == {14, 16}
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        window, _ = worker.capture(intake)
        selected = worker.selected_config(intake, "LISTA_DEFECTOS", window)
        assert selected.intake_ids == ()
    assert DeltaTable(str(_defectos_table(worker))).version() == version + 1


def test_live_scheduler_has_no_mandatory_historical_dispatch_quota():
    source = (ROOT / "src/ingesta_delta_lake/pipeline_runtime.py").read_text(encoding="utf-8")
    assert "_LIVE_BACKLOG_CREDIT" not in source
    assert "live_dispatch_backlog" not in source
    assert "backlog.credit" not in source


def test_operational_compose_keeps_history_workers_disabled():
    site = json.loads((ROOT / "deployment/independent.example.json").read_text())
    plan = ContainerPipelines(json.loads((ROOT / "deployment/pipelines.example.json").read_text()))
    services = render(site, plan)["services"]
    active = {
        name for name, service in services.items() if "history" not in service.get("profiles", [])
    }
    assert active == {"initialize", "ingesta-live", "gold-live", "backend"}
    assert services["ingesta-live"]["environment"]["FENIX_HISTORY_ENABLED"] == "0"
    assert services["backend"]["environment"]["APP_GOLD_HISTORY_ENABLED"] == "false"


def test_github_smoke_rebuilds_live_history_without_history_workers():
    assert "with_history=True" not in SMOKE
    assert "FENIX_LIVE_T0" in SMOKE
    assert 'for lane, model in (("live", 2), ("history", 1))' not in SMOKE
    assert "ingesta-history" not in SMOKE
    assert "gold-history" not in SMOKE
    assert "APP_GOLD_HISTORY_ROOT" not in SMOKE
    assert "quality_scores" in SMOKE
    assert "calculation_bases" in SMOKE
    assert "assert scores" in SMOKE or "if not scores" in SMOKE
    assert 'live.rows("quality_scores")' not in SMOKE or "assert scores" in SMOKE
    assert "{14, 15}" in SMOKE
    assert "days == [15]" in SMOKE
    assert "maintain_live" in SMOKE
    assert "MP9_CAMBIO_MODELO" in SMOKE
    assert "LISTA_RECH" in SMOKE
    assert "catalogo_producciones" in SMOKE
    assert "raise SystemExit(0 if scopes else 1)" not in SMOKE
