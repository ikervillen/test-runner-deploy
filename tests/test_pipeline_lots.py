"""Global ownership, durable single retry and priority recovery use real captures/Delta."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from deltalake import DeltaTable
from test_lista_defectos import line
from test_mia_batches import csv_row
from test_pipeline_runtime import pipeline_config as pipeline_config

from ingesta_delta_lake.defects_control import DefectsControl
from ingesta_delta_lake.pipeline_intake import Intake, selected_snapshots
from ingesta_delta_lake.pipeline_lots import read_manifest
from ingesta_delta_lake.pipeline_publications import SilverSnapshot
from ingesta_delta_lake.pipeline_runtime import PipelineWorker
from ingesta_delta_lake.workers import run_phase


@pytest.fixture
def clock(monkeypatch):
    # Source 09:20 in Europe/Madrid; technical clocks are UTC.
    class Clock(datetime):
        value = datetime(2026, 11, 18, 8, 25, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.value.astimezone(tz) if tz else cls.value.replace(tzinfo=None)

    monkeypatch.setattr("ingesta_delta_lake.pipeline_runtime.datetime", Clock)
    monkeypatch.setattr(
        "ingesta_delta_lake.pipeline_publications.now", lambda: Clock.value.isoformat()
    )
    return Clock


def worker_pair(config, pipelines):
    workers = tuple(PipelineWorker(pipelines, lane, config) for lane in ("live", "history"))
    for worker in workers:
        worker.prepare()
    return workers


def open_intake(worker):
    return closing(Intake(worker.source.intake_path, lane=worker.lane, identity=worker.identity))


def test_frontier_is_global_frozen_and_history_never_claims_live_blocks(
    config, pipeline_config, clock, tmp_path
):
    other = config.input_root / "AV22"
    other.mkdir(parents=True)
    config = replace(config, sources=(*config.sources, ("AV22", other.resolve())))
    (config.sources[0][1] / "18112026_092000_SIP_MODELO.csv").write_text("2;MODEL;1;\n")
    (other / "18112026_091000_SIP_MODELO.csv").write_text("1;OLD;1;\n")
    live, history = worker_pair(config, pipeline_config)
    with open_intake(history) as intake:
        history.capture(intake)
        assert not intake.pending("SIP_MODELO", 10)  # Wait for the authoritative boundary.
    with open_intake(live) as intake:
        live.capture(intake)
        assert intake.setting("initial_frontier") == "2026-11-18T09:20:00"
    (other / "18112026_093000_SIP_MODELO.csv").write_text("3;NEW;1;\n")
    with open_intake(history) as intake:
        history.capture(intake)
        ids = intake.pending("SIP_MODELO", 10)
        assert len(ids) == 1
        stamp = intake.db.execute(
            "SELECT producer_time FROM inputs WHERE input_id=?", ids
        ).fetchone()[0]
        assert stamp == "2026-11-18T09:10:00"
    with open_intake(live) as intake:
        live.capture(intake)
        assert intake.setting("initial_frontier") == "2026-11-18T09:20:00"
        assert len(intake.pending("SIP_MODELO", 10)) == 2


def test_one_retry_at_source_hour_end_survives_restart_then_waits_for_eight_hours(
    config, pipeline_config, clock
):
    source = config.sources[0][1] / "18112026_092000_SIP_MODELO.csv"
    source.write_text("2;MODEL;1;\n")
    live, _history = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        window, _ = live.capture(intake)
        cfg = live.selected_config(intake, "SIP_MODELO", window)
        intake.lots.claim(cfg.intake_ids, live.policy, clock.value)
        live.record(intake, cfg, {"status": "FAILED", "error": "injected"}, 0)
        assert not intake.pending("SIP_MODELO", 10)
        clock.value = datetime(2026, 11, 18, 8, 59, 59, tzinfo=UTC)
        live.capture(intake)
        assert not intake.pending("SIP_MODELO", 10)
    live = PipelineWorker(pipeline_config, "live", config)
    with open_intake(live) as intake:
        clock.value += timedelta(seconds=1)
        window, _ = live.capture(intake)
        retried = live.selected_config(intake, "SIP_MODELO", window)
        assert retried.intake_ids == cfg.intake_ids
        live.record(intake, retried, {"status": "FAILED", "error": "again"}, 0)
        assert not intake.pending("SIP_MODELO", 10)
        clock.value += timedelta(hours=1)
        live.capture(intake)
        assert not intake.pending("SIP_MODELO", 10)
        lot = read_manifest(live.storage, "lots")["lots"][0]
        assert lot["retry_used"] == 1 and lot["state"] == "WAITING_HISTORY_REVIEW"
        assert lot["first_attempt"] == "2026-11-18T08:25:00+00:00"
        clock.value = datetime(2026, 11, 18, 16, 25, tzinfo=UTC)
        live.history_enabled = False
        live.capture(intake)
        assert read_manifest(live.storage, "lots")["lots"][0]["state"] == "WAITING_HISTORY_REVIEW"
        live.history_enabled = True
        live.capture(intake)
        lot = read_manifest(live.storage, "lots")["lots"][0]
        assert lot["state"] == "TRANSFERRED_FOR_REVIEW"
        assert lot["first_publication"] is None


def test_hour_retry_recaptures_corrected_bytes_and_publishes_real_silver(
    config, pipeline_config, clock
):
    source = config.sources[0][1] / "18112026_092000_SIP_MODELO.csv"
    source.write_text("2;OLD;1;\n")
    live, _ = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        window, _ = live.capture(intake)
        cfg = live.selected_config(intake, "SIP_MODELO", window)
        intake.lots.claim(cfg.intake_ids, live.policy, clock.value)
        live.record(intake, cfg, {"status": "FAILED"}, 0)
        source.write_text("2;CORRECTED;1;\n")
        live.capture(intake)
        assert not intake.pending("SIP_MODELO", 10)
        clock.value = datetime(2026, 11, 18, 9, tzinfo=UTC)
        result = live.cycle(intake, phases=(("SIP_MODELO",),))
        assert result["SIP_MODELO"]["status"] == "APPLIED"
        table = DeltaTable(str(live.source.table_path))
        assert table.to_pyarrow_table()["codigo_modelo_botella"].to_pylist() == ["CORRECTED"]
        lot = read_manifest(live.storage, "lots")["lots"][0]
        assert lot["state"] == "PUBLISHED"
        assert lot["first_publication"] == clock.value.isoformat()


def test_retry_is_released_while_another_family_in_the_lot_is_active(
    config, pipeline_config, clock
):
    root = config.sources[0][1]
    (root / "18112026_092000_SIP_MODELO.csv").write_text("2;MODEL;1;\n")
    (root / "18112026_092000_LISTA_DEFECTOS.csv").write_text(line())
    live, _ = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        window, _ = live.capture(intake)
        failed = live.selected_config(intake, "SIP_MODELO", window)
        active = intake.pending("LISTA_DEFECTOS", 10)
        intake.lots.claim(failed.intake_ids, live.policy, clock.value)
        live.record(intake, failed, {"status": "FAILED"}, 0, active_ids=active)

        clock.value = datetime(2026, 11, 18, 8, 59, 59, tzinfo=UTC)
        live.capture(intake, active_ids=active)
        assert not intake.pending("SIP_MODELO", 10)

        clock.value += timedelta(seconds=1)
        live.capture(intake, active_ids=active)
        assert intake.pending("SIP_MODELO", 10) == failed.intake_ids
        assert intake.pending("LISTA_DEFECTOS", 10) == active
        assert read_manifest(live.storage, "lots")["lots"][0]["retry_used"] == 1

        live.record(intake, failed, {"status": "FAILED"}, 0, active_ids=active)
        live.capture(intake, active_ids=active)
        assert not intake.pending("SIP_MODELO", 10)


def test_live_defects_confirms_selected_capture_despite_control_backlog(
    config, pipeline_config, clock
):
    config = replace(config, timestamp_policy="local_naive_test_v1")
    root = config.sources[0][1]
    (root / "18112026_092000_LISTA_DEFECTOS.csv").write_text(line(defect=15))
    live, _ = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        window, _ = live.capture(intake)
        older = live.selected_config(intake, "LISTA_DEFECTOS", window)
        with closing(DefectsControl(older)) as control:
            control.receipts(control.start_attempt(), list(selected_snapshots(older)))

        clock.value += timedelta(minutes=10)
        (root / "18112026_093000_LISTA_DEFECTOS.csv").write_text(line(defect=16))
        window, _ = live.capture(intake)
        current = live.selected_config(intake, "LISTA_DEFECTOS", window)
        assert len(current.intake_ids) == 1 and current.intake_ids != older.intake_ids
        intake.lots.claim(current.intake_ids, live.policy, clock.value)

        # The first child commits, then its result is replayed before intake confirms it.
        first, _ = live.transform(current, run_phase)
        assert first["status"] == "APPLIED"
        replay, seconds = live.transform(current, run_phase)
        assert replay["status"] == "NO_CHANGE" and replay["processed_versions"] == 0
        assert replay["remaining_versions"] == 0
        live.record(intake, current, replay, seconds)
        assert "publication_error" not in replay
        assert intake.pending("LISTA_DEFECTOS", 10) == older.intake_ids
        batches = read_manifest(live.storage, "lots")["lots"]
        current_lot = next(lot for lot in batches if lot["start"] == "2026-11-18T09:30:00")
        assert current_lot["state"] == "PUBLISHED"
        assert current_lot["inputs"][0]["state"] == "HANDLED"
        assert json.loads(current_lot["inputs"][0]["confirmation"])["version"] == 0
        assert DeltaTable(str(current.table_path)).version() == 0


def test_late_rech_reopens_a_published_lot_without_rewinding_its_live_clock(
    config, pipeline_config, clock
):
    live, _ = worker_pair(replace(config, timestamp_policy="local_naive_test_v1"), pipeline_config)
    folder = config.sources[0][1]
    origin = config.sources[0][0]
    family = "LISTA_RECH"
    with open_intake(live) as intake:
        for slot, sample in (("092000", 0), ("093000", 1)):
            (folder / f"18112026_{slot}_{family}.csv").write_text(csv_row(family, sample))
            window, _ = live.capture(intake)
            selected = live.selected_config(intake, family, window)
            intake.lots.claim(selected.intake_ids, live.policy, clock.value)
            result, seconds = live.transform(selected, run_phase)
            assert result["status"] == "APPLIED"
            live.record(intake, selected, result, seconds)
            assert "publication_error" not in result
            clock.value += timedelta(minutes=10)

        snapshot = SilverSnapshot.open(live.storage)
        assert snapshot.control(family)["meta"]["live_until"] == {origin: "2026-11-18T09:30:00"}
        late = folder / f"18112026_092001_{family}.csv"
        late.write_text(csv_row(family, 2))
        window, _ = live.capture(intake)
        selected = live.selected_config(intake, family, window, backlog=True)
        assert [s.source_path for s in selected_snapshots(selected)] == [str(late)]
        intake.lots.claim(selected.intake_ids, live.policy, clock.value)
        result, seconds = live.transform(selected, run_phase)
        assert result["status"] == "APPLIED"
        live.record(intake, selected, result, seconds)
        assert "publication_error" not in result
        after = SilverSnapshot.open(live.storage)
        assert after.table(family).version() == snapshot.table(family).version() + 1
        assert after.control(family)["meta"]["live_until"] == {origin: "2026-11-18T09:30:00"}


@pytest.mark.parametrize("family", ["LISTA_DEFECTOS", "LISTA_RECH"])
def test_live_confirms_timed_capture_before_processing_untimed_exports(
    config, pipeline_config, clock, family
):
    config = replace(config, timestamp_policy="local_naive_test_v1")
    root = config.sources[0][1]
    (root / f"18112026_092000_{family}.csv").write_text(csv_row(family, 0))
    live, _ = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        window, _ = live.capture(intake)
        timed = live.selected_config(intake, family, window)
        intake.lots.claim(timed.intake_ids, live.policy, clock.value)
        first, _ = live.transform(timed, run_phase)
        assert first["status"] == "APPLIED"

        # The timed CSV was committed but its intake receipt has not been written.
        (root / f"{family}.csv").write_text(csv_row(family, 1))
        (root / f"20261118_{family}.csv").write_text(csv_row(family, 2))
        window, _ = live.capture(intake)
        replay = live.selected_config(intake, family, window)
        result, seconds = live.transform(replay, run_phase)
        assert result["status"] == "NO_CHANGE"
        assert result["processed_versions"] == result["remaining_versions"] == 0
        assert replay.intake_ids == timed.intake_ids
        live.record(intake, replay, result, seconds)
        lot = read_manifest(live.storage, "lots")["lots"][0]
        assert lot["state"] == "PUBLISHED"

        untimed = live.selected_config(intake, family, window)
        assert len(untimed.intake_ids) == 2
        result, seconds = live.transform(untimed, run_phase)
        assert result["status"] == "APPLIED"
        assert result["processed_versions"] == 2 and result["remaining_versions"] == 0
        live.record(intake, untimed, result, seconds)
        assert not intake.pending(family, 10)
        assert DeltaTable(str(timed.table_path)).count() == 3


def test_successful_live_lot_is_not_transformed_again_when_frontier_advances(
    config, pipeline_config, clock
):
    root = config.sources[0][1]
    (root / "18112026_092000_SIP_MODELO.csv").write_text("2;MODEL;1;\n")
    live, history = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        live.cycle(intake, phases=(("SIP_MODELO",),))
        clock.value += timedelta(minutes=10)
        (root / "18112026_093000_SIP_MODELO.csv").write_text("3;NEW;1;\n")
        live.capture(intake)
    with open_intake(history) as intake:
        history.capture(intake)
        assert not intake.pending("SIP_MODELO", 10)
        assert not history.source.table_path.exists()


def test_history_retries_transferred_lot_before_backfill_and_reads_new_fenix_bytes(
    config, pipeline_config, clock
):
    root = config.sources[0][1]
    source = root / "18112026_092000_SIP_MODELO.csv"
    source.write_text("2;BAD;1;\n")
    (root / "18102026_000000_SIP_MODELO.csv").write_text("1;HISTORY;1;\n")
    live, history = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        window, _ = live.capture(intake)
        cfg = live.selected_config(intake, "SIP_MODELO", window)
        intake.lots.claim(cfg.intake_ids, live.policy, clock.value)
        live.record(intake, cfg, {"status": "FAILED"}, 0)
        clock.value += timedelta(hours=8)
        live.capture(intake)
    source.write_text("2;RECOVERED;1;\n")
    with open_intake(history) as intake:
        window, _ = history.capture(intake)
        cfg = history.selected_config(intake, "SIP_MODELO", window)
        assert cfg.scheduled_lot_attempt
        assert (
            intake.db.execute(
                "SELECT producer_time FROM inputs WHERE input_id=?", (cfg.intake_ids[0],)
            ).fetchone()[0]
            == "2026-11-18T09:20:00"
        )
        result, seconds = history.transform(cfg, run_phase)
        history.record(intake, cfg, result, seconds)
        assert result["status"] == "APPLIED"
        assert (
            read_manifest(history.storage, "lot-reviews")["reviews"][0]["state"]
            == "ARCHIVED_CONFIRMED"
        )


def test_tampered_frontier_fails_closed(config, pipeline_config, clock):
    from ingesta_delta_lake.common import IntegrityError

    (config.sources[0][1] / "18112026_092000_SIP_MODELO.csv").write_text("2;MODEL;1;\n")
    live, history = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        live.capture(intake)
    pointer = json.loads((live.storage.exchange / "lots/current.json").read_text())
    path = live.storage.exchange / "lots" / (pointer["publication_id"] + ".json")
    path.write_text("{}")
    with open_intake(history) as intake, pytest.raises(IntegrityError, match="changed"):
        history.capture(intake)


def test_success_archives_results_after_publication_retention_without_csv_reprocessing(
    config, pipeline_config, clock
):
    (config.sources[0][1] / "18112026_092000_SIP_MODELO.csv").write_text("2;MODEL;1;\n")
    live, history = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        live.cycle(intake, phases=(("SIP_MODELO",),))
    clock.value += timedelta(hours=8)
    with open_intake(history) as intake:
        history.cycle(intake, phases=())
        assert not intake.pending("SIP_MODELO", 10)
    target = history.storage.silver / "archive" / "sip_modelo"
    assert DeltaTable(str(target)).count() == 1
    assert not history.source.table_path.exists()
    with open_intake(live) as intake:
        live.capture(intake)
        assert intake.db.execute("SELECT state FROM lots").fetchone()[0] == "ARCHIVED_CONFIRMED"
        assert read_manifest(live.storage, "lots")["lots"] == []


def test_corrupt_optional_history_does_not_block_new_live_capture(config, pipeline_config, clock):
    (config.sources[0][1] / "18112026_092000_SIP_MODELO.csv").write_text("2;MODEL;1;\n")
    live, history = worker_pair(config, pipeline_config)
    root = history.storage.exchange / "lot-reviews"
    root.mkdir()
    (root / "current.json").write_text('{"publication_id": "bad"}')
    with open_intake(live) as intake:
        result = live.cycle(intake, phases=(("SIP_MODELO",),))
        assert result["SIP_MODELO"]["status"] == "APPLIED"


def test_running_live_unit_is_not_transferred_mid_transaction(config, pipeline_config, clock):
    (config.sources[0][1] / "18112026_092000_SIP_MODELO.csv").write_text("2;MODEL;1;\n")
    live, _ = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        window, _ = live.capture(intake)
        cfg = live.selected_config(intake, "SIP_MODELO", window)
        intake.lots.claim(cfg.intake_ids, live.policy, clock.value)
        clock.value += timedelta(hours=8)
        live.capture(intake, active_ids=cfg.intake_ids)
        assert intake.db.execute("SELECT state FROM lots").fetchone()[0] == "PROCESSING"
        assert intake.pending("SIP_MODELO", 10)


def test_continuous_live_drains_old_windows_after_restart(config, pipeline_config, clock):
    from ingesta_delta_lake.service import run

    config = replace(config, timestamp_policy="local_naive_test_v1")
    root = config.sources[0][1]
    families = ("SIP_MODELO", "LISTA_DEFECTOS")
    start = datetime(2026, 11, 18, 9, 20)

    def arrive(index):
        slot = start + timedelta(minutes=10 * index)
        filename = slot.strftime("%d%m%Y_%H%M%S")
        (root / f"{filename}_SIP_MODELO.csv").write_text(f"{index + 1};MODEL{index};1;\n")
        observation = (slot - timedelta(minutes=1)).strftime("%d/%m/%Y %H:%M:%S")
        (root / f"{filename}_LISTA_DEFECTOS.csv").write_text(line(date=observation))
        clock.value = (slot - timedelta(minutes=55)).replace(tzinfo=UTC)
        return slot.isoformat()

    first = PipelineWorker(pipeline_config, "live", config)
    first.prepare()
    with open_intake(first) as intake:
        oldest = arrive(0)
        first.capture(intake)
        second = arrive(1)
        first.capture(intake)
        assert all(len(intake.pending(family, 10)) == 2 for family in families)

    live = PipelineWorker(pipeline_config, "live", config)
    live.prepare()
    live.policy = replace(live.policy, poll_seconds=1)
    original_capture = live.capture
    next_index = 2
    latest = arrive(next_index)
    dispatches = []
    observed_handled = set()
    paths = {}

    turns = 0

    def capture(intake, **kwargs):
        nonlocal next_index, turns
        turns += 1
        observed_handled.update(
            tuple(row)
            for row in intake.db.execute(
                "SELECT family,producer_time FROM inputs WHERE state='HANDLED' "
                "AND producer_time IN (?,?)",
                (oldest, second),
            )
        )
        if len(observed_handled) == 4 or turns >= 40:
            live.stop.set()
            return original_capture(intake, **kwargs)
        if next_index < 5:
            arrive(next_index)
            next_index += 1
        return original_capture(intake, **kwargs)

    def execute(_config, phase, _stop, _stop_file, callback, *, configs, lane, **_):
        (family,) = phase
        cfg = configs[family]
        if cfg.intake_ids:
            dispatches.append((family, cfg.processing_window[0]))
            paths[family] = cfg.table_path
        callback(family, run(cfg, runtime_owner=True, lane=lane), 0)

    live.capture = capture
    with open_intake(live) as intake:
        live.continuous(intake, phases=(families,), executor=execute)
        assert observed_handled == {
            (family, slot) for family in families for slot in (oldest, second)
        }
        assert dispatches[0][1] == latest
        for family in families:
            assert [slot for f, slot in dispatches if f == family and slot in {oldest, second}] == [
                second,
                oldest,
            ]
        assert len(dispatches) == len(set(dispatches))
        assert all(DeltaTable(str(paths[family])).count() >= 3 for family in families)


def test_late_slot_receipt_survives_the_recent_capture_ring(config, pipeline_config, clock):
    from ingesta_delta_lake.pipeline_publications import _carry_slot_receipts

    root = config.sources[0][1]
    (root / "18112026_092000_LISTA_DEFECTOS.csv").write_text("")
    live = PipelineWorker(pipeline_config, "live", config)
    live.prepare()
    with open_intake(live) as intake:
        live.capture(intake)
        (old_id,) = intake.pending("LISTA_DEFECTOS", 10)
        intake.set("published_capture_sequence", "4096")
        assert intake.slot_receipts("LISTA_DEFECTOS", (), {}) == []
        (receipt,) = intake.slot_receipts("LISTA_DEFECTOS", (old_id,), {"status": "APPLIED"})
        assert receipt[1:] == [old_id, "AV21", "2026-11-18T09:20:00", 2]
        assert _carry_slot_receipts([], [receipt]) == [receipt]
        pending_review = [4096, "new-revision", "AV21", "2026-11-18T09:20:01", False]
        assert _carry_slot_receipts([pending_review], [receipt]) == [pending_review]


def test_lot_index_migration_and_restart_reuse_legacy_records(config, pipeline_config, clock):
    from ingesta_delta_lake import pipeline_lots

    config = replace(config, timestamp_policy="local_naive_test_v1")
    root = config.sources[0][1]
    (root / "18112026_092000_LISTA_DEFECTOS.csv").write_text(line())
    live, _ = worker_pair(config, pipeline_config)
    exchange = live.storage.exchange / "lots"
    with open_intake(live) as intake:
        live.capture(intake)
        original = read_manifest(live.storage, "lots")
        old_id = pipeline_lots.publish(
            live.storage, "lots", {key: original[key] for key in ("owner", "frontier", "lots")}
        )
        records = set((exchange / "records").glob("*.json"))
        old_path = exchange / (old_id + ".json")
        old_bytes = old_path.read_bytes()
        assert read_manifest(live.storage, "lots")["schema_id"] == "fenix-lots-v1"

    with open_intake(live) as intake:
        identity = intake.lots.publish(live.storage)
        migrated = read_manifest(live.storage, "lots")
        assert migrated["schema_id"] == "fenix-lots-v2"
        assert migrated["legacy_publication"] == old_id
        assert migrated["lots"] == original["lots"]
        assert (
            read_manifest(live.storage, "lots", publication_id=old_id)["lots"] == original["lots"]
        )
        assert old_path.read_bytes() == old_bytes
        assert set((exchange / "records").glob("*.json")) == records
        assert intake.lots.publish(live.storage) == identity


def test_lot_index_replays_after_pointer_commit(config, pipeline_config, clock, monkeypatch):
    from ingesta_delta_lake import pipeline_lots

    root = config.sources[0][1]
    (root / "18112026_092000_LISTA_DEFECTOS.csv").write_text(line())
    live, _ = worker_pair(config, pipeline_config)
    with open_intake(live) as intake:
        window, _ = live.capture(intake)
        selected = live.selected_config(intake, "LISTA_DEFECTOS", window)
        intake.lots.claim(selected.intake_ids, live.policy, clock.value)
        promote = pipeline_lots.atomic_json

        def publish_then_fail(path, value):
            promote(path, value)
            raise OSError("crash after pointer")

        with monkeypatch.context() as patch:
            patch.setattr(pipeline_lots, "atomic_json", publish_then_fail)
            with pytest.raises(OSError, match="after pointer"):
                intake.lots.publish(live.storage)
        exchange = live.storage.exchange / "lots"
        pointer = json.loads((exchange / "current.json").read_text())
        written = set(exchange.rglob("*.json"))
        assert intake.db.execute("SELECT count(*) FROM lot_publication_changes").fetchone()[0] == 1

    with open_intake(live) as intake:
        assert intake.lots.publish(live.storage) == pointer["publication_id"]
        assert set(exchange.rglob("*.json")) == written
        assert read_manifest(live.storage, "lots")["lots"][0]["state"] == "PROCESSING"
        assert intake.db.execute("SELECT count(*) FROM lot_publication_changes").fetchone()[0] == 0


def test_lot_index_reuses_pages_and_reads_only_transfers(tmp_path, monkeypatch):
    from ingesta_delta_lake import pipeline_lot_index as storage
    from ingesta_delta_lake.common import digest

    index = storage.LotIndex(tmp_path / "pages")
    entries = {digest(i): [digest(f"record-{i}"), False] for i in range(600)}
    old = index.update(None, entries)
    first_pages = set(index.directory.glob("*.json"))
    lot_id = next(iter(entries))
    replacement = [digest("new"), True]
    new = index.update(old, {lot_id: replacement})
    added = set(index.directory.glob("*.json")) - first_pages
    assert 2 <= len(added) <= 4
    assert dict((key, [identity, flag]) for key, identity, flag in index.records(old)) == entries
    checked = storage.checked_json
    reads = []

    def track(directory, identity):
        reads.append(identity)
        return checked(directory, identity)

    monkeypatch.setattr(storage, "checked_json", track)
    assert list(index.records(new, transferred_only=True)) == [(lot_id, *replacement)]
    assert len(reads) == len(added)
    assert list(index.records(index.update(new, {lot_id: None}), transferred_only=True)) == []
