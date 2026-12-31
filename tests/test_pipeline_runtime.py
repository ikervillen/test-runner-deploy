import json
import threading
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import portalocker
import pytest
from deltalake import DeltaTable

from ingesta_delta_lake.common import IntegrityError
from ingesta_delta_lake.contracts import CONTRACTS
from ingesta_delta_lake.pipeline_bronze import BronzeFeed
from ingesta_delta_lake.pipeline_intake import Intake, discover_lanes
from ingesta_delta_lake.pipeline_policy import STORES, IndependentPipelines, Window
from ingesta_delta_lake.pipeline_publications import SilverSnapshot
from ingesta_delta_lake.pipeline_runtime import PipelineWorker


@pytest.fixture
def pipeline_config(tmp_path):
    value = json.loads(Path("deployment/pipelines.example.json").read_text())
    value["policy"]["stable_wait_seconds"] = 0.01
    for lane in ("live", "history"):
        value[lane] = {name: str(tmp_path / lane / name) for name in STORES}
    path = tmp_path / "pipelines.json"
    path.write_text(json.dumps(value))
    return IndependentPipelines.load(path)


def test_historical_delta_and_checkpoint_locks_do_not_block_live(config, pipeline_config):
    source = config.sources[0][1]
    (source / "16112026_080000_SIP_MODELO.csv").write_text("1;3081/360;1;\n")
    (source / "17112026_164000_SIP_MODELO.csv").write_text("2;3082/360;1;\n")
    live = PipelineWorker(pipeline_config, "live", config)
    history = PipelineWorker(pipeline_config, "history", config)
    live.prepare()
    history.prepare()
    lock_path = history.source.silver_root / ".writer-AIALA-SIP_MODELO.lock"
    with closing(
        Intake(history.source.intake_path, lane="history", identity=history.identity)
    ) as old:
        old.db.execute("BEGIN EXCLUSIVE")
        with portalocker.Lock(str(lock_path), mode="a", timeout=0):
            with closing(
                Intake(live.source.intake_path, lane="live", identity=live.identity)
            ) as intake:
                began = time.monotonic()
                result = live.cycle(intake, phases=(("SIP_MODELO",),))
                assert time.monotonic() - began < pipeline_config.policy.latency_seconds
                assert result["SIP_MODELO"]["status"] == "APPLIED"
                assert not intake.pending("SIP_MODELO", 10)
        old.db.rollback()
    table = DeltaTable(str(live.source.table_path))
    assert table.to_pyarrow_table()["id_modelo_fenix"].to_pylist() == [2]
    assert not history.source.table_path.exists()


def test_worker_restart_preserves_lane_checkpoint_and_does_not_republish(config, pipeline_config):
    (config.sources[0][1] / "SIP_MODELO.csv").write_text("2;3082/360;1;\n")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    for _ in range(2):
        with closing(
            Intake(worker.source.intake_path, lane="live", identity=worker.identity)
        ) as intake:
            result = worker.cycle(intake, phases=(("SIP_MODELO",),))
            assert result["SIP_MODELO"]["status"] != "FAILED"
        worker = PipelineWorker(pipeline_config, "live", config)
        worker.prepare()
    assert DeltaTable(str(worker.source.table_path)).version() == 0
    assert worker.health()["lane"] == "live"


@pytest.mark.parametrize("control_format", [2, 3])
def test_rech_late_delivery_uses_scoped_cdf_and_certifies_only_accepted_files(
    config, pipeline_config, monkeypatch, control_format
):
    from ingesta_delta_lake import defects_service
    from ingesta_delta_lake.pipeline_coverage import Coverage
    from ingesta_delta_lake.service import run

    family = "LISTA_RECH"
    monkeypatch.setenv("FENIX_LIVE_T0", "2026-11-25T08:00:00")
    worker = PipelineWorker(
        pipeline_config,
        "live",
        replace(config, control_format=control_format, timestamp_policy="local_naive_test_v1"),
    )
    worker.prepare()
    folder = config.sources[0][1]
    later = folder / "25112026_083000_LISTA_RECH.csv"
    older = folder / "25112026_081000_LISTA_RECH.csv"
    later.write_text("25/11/2026 08:30:00;0;1;13;96;12;0;;;\n", encoding="utf-8")
    monkeypatch.setattr(defects_service, "files", lambda *_: pytest.fail("full file inventory"))

    def execute(_base, _families, _stop, _stop_path, on_result, *, lane, configs, **_):
        on_result(family, run(configs[family], runtime_owner=True, lane=lane), 0)

    def cycle():
        with closing(
            Intake(worker.source.intake_path, lane="live", identity=worker.identity)
        ) as intake:
            return worker.cycle(intake, phases=((family,),), executor=execute)[family]

    assert cycle()["status"] == "APPLIED"
    # A problem in the newest revision must not certify that slot or veto
    # a valid delivery for an older slot processed in the same lane.
    later.write_text("25/11/2026 08:30:00;0;1;13;96;99;0;;;\n", encoding="utf-8")
    assert cycle()["status"] in {"PARTIAL", "BLOCKED"}
    older.write_text("25/11/2026 08:10:00;0;1;13;96;12;0;;;\n", encoding="utf-8")
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        window, _ = worker.capture(intake)
        delayed = worker.selected_config(intake, family, window, backlog=True)
        assert delayed.intake_ids
        result, seconds = worker.transform(delayed, execute)
        worker.record(intake, delayed, result, seconds)
    assert result["status"] == "PARTIAL" and len(result["confirmed_input_ids"]) == 1
    silver = SilverSnapshot.open(worker.storage)
    owner = Coverage(worker.storage.exchange / "silver", silver.manifest["coverage_root"])
    assert owner.lookup(family, "AV21", "2026-11-25T08:10:00")[2] == "data"
    assert owner.lookup(family, "AV21", "2026-11-25T08:30:00")[2] == "pending"
    assert silver.table(family).to_pyarrow_table()["INSPECC"].to_pylist() == [96, 96]


def test_ar_discovery_frontier_survives_restart_without_scheduled_csv(config, pipeline_config):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    origin = config.sources[0][0]
    cut = datetime.fromisoformat("2026-11-25T10:00:00")
    step = timedelta(minutes=10)
    path = worker.storage.exchange / "ar-intake.json"
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        worker.ar_discovery = (cut.replace(tzinfo=UTC).isoformat(), set(), Window(cut, cut + step))
        worker.publish_ar_intake(intake)
        assert json.loads(path.read_text())["discovered_through"][origin] == cut.isoformat()

        restarted = PipelineWorker(pipeline_config, "live", config)
        next_cut = cut + step
        restarted.ar_discovery = (
            next_cut.replace(tzinfo=UTC).isoformat(),
            {origin},
            Window(next_cut, next_cut + step),
        )
        restarted.publish_ar_intake(intake)
        state = json.loads(path.read_text())
        assert state["discovered_through"][origin] == cut.isoformat()
        assert state["producer_cut"] == next_cut.isoformat()
        assert origin in state["blocked_origins"]
        assert not (worker.storage.exchange / "silver" / "coverage").exists()


def test_mia_contract_upgrade_publishes_on_existing_live_generation(
    config, pipeline_config, monkeypatch
):
    family = "SIP_MP9_DEFECTO_MIA"
    monkeypatch.setenv("FENIX_LIVE_T0", "2026-11-24T10:20:00")
    (config.sources[0][1] / "SIP_MODELO.csv").write_text("2;3082/360;1;\n")
    with monkeypatch.context() as legacy:
        legacy.delitem(CONTRACTS, family)
        assert len(CONTRACTS) == 13
        old = PipelineWorker(pipeline_config, "live", config)
        old.run(once=True, phases=(("SIP_MODELO",),))

    identity_marker = old.marker.read_bytes()
    exchange = old.storage.exchange / "bronze"
    first = list(BronzeFeed(old.storage).captures(after=0, limit=1))[0]
    prior_silver = SilverSnapshot.open(old.storage)
    with closing(Intake(old.source.intake_path, lane="live", identity=old.identity)) as intake:
        old_receipts = [tuple(row) for row in intake.db.execute("SELECT * FROM receipts")]
        old_inputs = [tuple(row) for row in intake.db.execute("SELECT * FROM inputs")]
        assert old_receipts and len(old_inputs) == 1
        assert intake.setting("published_capture_sequence") == "1"

    assert len(CONTRACTS) == 14
    with monkeypatch.context() as changed:
        changed.setenv("FENIX_LIVE_T0", "2026-11-24T10:30:00")
        with pytest.raises(IntegrityError, match="Lane storage identity"):
            PipelineWorker(pipeline_config, "live", config)
    for changed_config in (
        replace(config, plant="OTHER"),
        replace(config, sources=(("AV21", config.sources[0][1].parent),)),
    ):
        with pytest.raises(IntegrityError, match="Lane storage identity"):
            PipelineWorker(pipeline_config, "live", changed_config)
    changed_storage = replace(old.storage, gold=old.storage.gold.with_name("other-gold"))
    with pytest.raises(IntegrityError, match="Lane storage identity"):
        PipelineWorker(replace(pipeline_config, live=changed_storage), "live", config)
    with monkeypatch.context() as changed:
        changed.setitem(CONTRACTS, "SIP_MODELO", replace(CONTRACTS["SIP_MODELO"], name="changed"))
        with pytest.raises(IntegrityError, match="Lane storage identity"):
            PipelineWorker(pipeline_config, "live", config)

    (config.sources[0][1] / (family + ".csv")).write_text("93;105;Ciclo Frio;Ciclo Frio;0;3;1;3;\n")
    upgraded = PipelineWorker(pipeline_config, "live", config)
    upgraded.run(once=True, phases=((family,),))

    assert upgraded.identity == old.identity
    assert upgraded.marker.read_bytes() == identity_marker
    published = list(BronzeFeed(upgraded.storage).captures(after=0, limit=2))
    assert published[0] == first
    bronze = json.loads((exchange / "current.json").read_bytes())
    assert bronze["identity"] == old.identity and bronze["sequence"] == 2
    assert published[1].family == family
    silver = SilverSnapshot.open(upgraded.storage)
    assert silver.manifest["identity"] == old.identity
    assert silver.manifest["tables"]["SIP_MODELO"] == prior_silver.manifest["tables"]["SIP_MODELO"]
    assert silver.table(family).to_pyarrow_table()["descripcion"].to_pylist() == ["Ciclo Frio"]
    with closing(Intake(upgraded.source.intake_path, lane="live", identity=old.identity)) as intake:
        assert intake.setting("published_capture_sequence") == "2"
        assert intake.setting("initial_frontier") == "2026-11-24T10:20:00"
        assert [tuple(row) for row in intake.db.execute("SELECT * FROM inputs WHERE rowid=1")] == (
            old_inputs
        )
        receipts = {tuple(row) for row in intake.db.execute("SELECT * FROM receipts")}
        assert set(old_receipts) < receipts


def test_worker_never_adopts_unmarked_existing_data(config, pipeline_config):
    pipeline_config.live.silver.mkdir(parents=True)
    (pipeline_config.live.silver / "existing.txt").write_text("unowned")
    with pytest.raises(IntegrityError, match="nonempty"):
        PipelineWorker(pipeline_config, "live", config).prepare()


def test_operating_budget_change_does_not_reset_live_identity(config, pipeline_config):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    adjusted = replace(pipeline_config, policy=replace(pipeline_config.policy, poll_seconds=10))
    restarted = PipelineWorker(adjusted, "live", config)
    assert restarted.identity == worker.identity
    restarted.prepare()


def test_unconfirmed_result_cannot_be_acknowledged(config, pipeline_config):
    (config.sources[0][1] / "SIP_MODELO.csv").write_text("2;3082/360;1;\n")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()

    def failed(base, phase, stop, stop_path, on_result, *args, **kwargs):
        on_result("SIP_MODELO", {"status": "FAILED", "error": "injected"}, 0)

    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        worker.cycle(intake, phases=(("SIP_MODELO",),), executor=failed)
        assert intake.pending("SIP_MODELO", 10)


def test_runtime_paths_remain_within_own_lane(config, pipeline_config):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    assert worker.source.runtime_root.is_relative_to(pipeline_config.live.checkpoint)
    assert not pipeline_config.history.checkpoint.exists()
    assert not pipeline_config.history.control.exists()


@pytest.mark.parametrize(
    "status,state",
    [
        ("PARTIAL", "WAITING_REVIEW"),
        ("BLOCKED", "WAITING_REVIEW"),
        ("RETRY_WAIT", "WAITING_RETRY"),
        ("PAUSED_RETRY_EXHAUSTED", "WAITING_RETRY"),
    ],
)
def test_waiting_work_remains_durable_and_can_be_released(config, pipeline_config, status, state):
    (config.sources[0][1] / "SIP_MODELO.csv").write_text("2;3082/360;1;\n")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        window, _ = worker.capture(intake)
        cfg = worker.selected_config(intake, "SIP_MODELO", window)
        worker.record(intake, cfg, {"status": status}, 0)
        assert not intake.pending("SIP_MODELO", 10)
        assert tuple(intake.db.execute("SELECT state,published_at FROM inputs").fetchone()) == (
            state,
            None,
        )
        intake.release("SIP_MODELO", state)
        assert intake.pending("SIP_MODELO", 10) == cfg.intake_ids


def test_retry_queue_respects_native_pause_and_due_time(config, pipeline_config):
    import sqlite3

    (config.sources[0][1] / "SIP_MODELO.csv").write_text("2;3082/360;1;\n")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        window, _ = worker.capture(intake)
        ids = worker.selected_config(intake, "SIP_MODELO", window).intake_ids
        with sqlite3.connect(worker.source.control_path) as db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            for paused, due, expected in [
                (True, 0, False),
                (False, time.time() + 100, False),
                (False, 0, True),
            ]:
                intake.defer(ids, {"status": "RETRY_WAIT"})
                db.execute(
                    "INSERT OR REPLACE INTO settings VALUES('retry_state',?)",
                    (json.dumps({"paused": paused, "next_at": due}),),
                )
                db.commit()
                worker.release_retries(intake, set())
                assert bool(intake.pending("SIP_MODELO", 10)) == expected


def test_slow_derivation_does_not_hold_up_next_live_publication(config, pipeline_config):
    from ingesta_delta_lake.workers import run_phase

    source = config.sources[0][1] / "SIP_MODELO.csv"
    source.write_text("2;3082/360;1;\n")
    pipelines = replace(pipeline_config, policy=replace(pipeline_config.policy, poll_seconds=1))
    worker = PipelineWorker(pipelines, "live", config)
    entered, release = threading.Event(), threading.Event()

    def execution(base, phase, stop, stop_path, on_result, *args, **kwargs):
        if phase == ("ASIGNACION_PRODUCCION_RAMAL",):
            entered.set()
            release.wait()
            on_result(phase[0], {"status": "NO_INPUTS"}, 0)
        else:
            run_phase(base, phase, stop, stop_path, on_result, *args, **kwargs)

    errors = []

    def run_worker():
        try:
            worker.run(
                phases=(("SIP_MODELO",), ("ASIGNACION_PRODUCCION_RAMAL",)), executor=execution
            )
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=run_worker)
    thread.start()
    try:
        assert entered.wait(15)
        source.write_text("2;3082/360;1;\n3;3083/360;1;\n")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if DeltaTable.is_deltatable(str(worker.source.table_path)):
                table = DeltaTable(str(worker.source.table_path))
                if table.count() == 2:
                    break
            time.sleep(0.1)
        else:
            pytest.fail("Next live input waited for the blocked derived job")
        assert not release.is_set()
    finally:
        worker.stop.set()
        release.set()
        thread.join(15)
    assert not thread.is_alive() and not errors


def test_ingestion_does_not_claim_or_modify_the_gold_owners_store(config, pipeline_config):
    pipeline_config.live.gold.mkdir(parents=True)
    marker = pipeline_config.live.gold / "already-owned-by-gold.json"
    marker.write_text("gold owner")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    assert marker.read_text() == "gold owner"
    assert worker.source.runtime_root.exists()


def test_approved_decision_paths_belong_to_their_lane(config, pipeline_config):
    decision = config.control_root / "associations" / "decisions.json"
    source = replace(config, association_decisions=decision)
    live, history = (PipelineWorker(pipeline_config, lane, source) for lane in ("live", "history"))
    assert (
        live.source.association_decisions
        == pipeline_config.live.control / "associations/decisions.json"
    )
    assert (
        history.source.association_decisions
        == pipeline_config.history.control / "associations/decisions.json"
    )
    assert not decision.exists()  # Moving the path never silently imports old decisions.


def test_consumer_validates_source_metadata_without_mounting_fenix(config):
    from ingesta_delta_lake.common import ConfigurationError

    missing = config.input_root.parent / "not-mounted"
    consumer = replace(config, input_root=missing, sources=(("AV21", missing / "AV21"),))
    with pytest.raises(ConfigurationError):
        consumer.validate()
    consumer.validate(require_inputs=False)


def test_live_cont_zc_dispatch_groups_every_ready_origin_in_the_current_cut(
    config, pipeline_config
):
    paths = {"AV21": config.input_root / "AV21"}
    for origin in ("AV22", "AV23"):
        paths[origin] = config.input_root / origin
        paths[origin].mkdir()
    for offset, (origin, directory) in enumerate(paths.items()):
        (directory / f"23112026_17300{offset}_CONT_ZC.csv").write_text(origin)
    worker = PipelineWorker(pipeline_config, "live", replace(config, sources=tuple(paths.items())))
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        window, summary = worker.capture(intake)
        selected = worker.selected_config(intake, "CONT_ZC", window)
        assert summary["captured"] == len(selected.intake_ids) == 3
        assert selected.processing_window == ("2026-11-23T17:30:00", "2026-11-23T17:40:00")

        def executor(base, phase, stop, stop_path, on_result, **kwargs):
            assert kwargs["configs"]["CONT_ZC"].intake_ids == selected.intake_ids
            on_result("CONT_ZC", {"status": "NO_CHANGE"}, 0.1)

        result, _ = worker.transform(selected, executor)
        timings = result["timing_zc"]
        assert (
            timings["oldest_capture_to_dispatch_seconds"]
            >= timings["newest_capture_to_dispatch_seconds"]
            >= 0
        )


def test_live_lista_rech_follows_the_current_slot_ahead_of_its_backlog(config, pipeline_config):
    folder = config.sources[0][1]
    (folder / "23112026_163000_LISTA_RECH.csv").write_text("old\n", encoding="utf-8")
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        earlier, first_window, errors = discover_lanes(config.sources, worker.policy)
        assert not errors
        intake.capture_live(config, worker.policy, earlier["live"], window=first_window)
        (folder / "23112026_173000_LISTA_RECH.csv").write_text("now\n", encoding="utf-8")
        lanes, window, errors = discover_lanes(config.sources, worker.policy)
        assert not errors and window.start.isoformat() == "2026-11-23T17:30:00"
        intake.capture_live(config, worker.policy, lanes["live"] + lanes["history"], window=window)
        selected = worker.selected_config(intake, "LISTA_RECH", window)
        assert selected.processing_window == ("2026-11-23T17:30:00", "2026-11-23T17:40:00")
        times = {
            row[0]
            for row in intake.db.execute(
                "SELECT producer_time FROM inputs WHERE input_id IN ({})".format(
                    ",".join("?" * len(selected.intake_ids))
                ),
                selected.intake_ids,
            )
        }
        assert times == {"2026-11-23T17:30:00"}
