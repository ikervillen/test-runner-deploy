import json
import os
import signal
import sqlite3
import time
from pathlib import Path

import portalocker
import pytest

from ingesta_delta_lake import runtime
from ingesta_delta_lake.common import IngestaError, IntegrityError
from ingesta_delta_lake.service import run


@pytest.fixture
def mounted(tmp_path, monkeypatch):
    # Solo sustituye las dos raíces de montaje; se ejercitan Config/Delta reales.
    def mapped(value):
        text = str(value)
        for prefix in ("/input", "/lake"):
            if text == prefix or text.startswith(prefix + "/"):
                return tmp_path / text[1:]
        return Path(value)

    monkeypatch.setattr(runtime, "Path", mapped)
    monkeypatch.setattr(os, "chown", lambda *_: None, raising=False)
    (tmp_path / "input" / "AV32").mkdir(parents=True)
    (tmp_path / "lake").mkdir()
    settings = {
        "plant": "AIALA",
        "sources": {"AV32": "AV32"},
        "encoding": "utf-8",
        "line_by_origin": {"AV32": "AV32"},
        "line_code_by_origin": {"AV32": 32},
    }
    monkeypatch.setenv("INGESTA_WORKERS", "1")
    monkeypatch.setenv("INGESTA_CHANNEL", "develop")
    monkeypatch.setenv("INGESTA_INSTANCE", "1" * 32)
    monkeypatch.setenv("INGESTA_ACTIVATION", "a" * 32)
    monkeypatch.setenv("INGESTA_SETTINGS", json.dumps(settings))
    return tmp_path


def test_bootstrap_is_explicit_repeatable_and_does_not_initialize_delta(mounted):
    assert runtime.bootstrap()["status"] == "PREPARED"
    assert runtime.bootstrap()["status"] == "ALREADY_PREPARED"
    assert not list(mounted.rglob("*.sqlite")) and not list(mounted.rglob("_delta_log"))
    assert runtime.check()["status"] == "COMPATIBLE"
    assert all(v is None for v in runtime.check()["versions"].values())


def test_existing_storage_repairs_directory_ownership_without_touching_data(mounted, monkeypatch):
    runtime.bootstrap()
    payload = mounted / "lake/bronze/existing.csv"
    payload.write_bytes(b"original\n")
    (mounted / "lake/gold").mkdir()
    changed = []
    monkeypatch.setattr(os, "chown", lambda *args: changed.append(args))

    assert runtime.bootstrap()["status"] == "ALREADY_PREPARED"
    assert set(changed) == {
        (mounted / "lake" / name, 10001, 10001) for name in runtime.STORAGE_DIRECTORIES
    }
    assert payload.read_bytes() == b"original\n"


@pytest.mark.parametrize("invalid", ["missing", "file", "wrong-environment"])
def test_existing_storage_is_validated_before_any_ownership_change(mounted, monkeypatch, invalid):
    runtime.bootstrap()
    bronze = mounted / "lake/bronze"
    if invalid == "wrong-environment":
        monkeypatch.setenv("INGESTA_CHANNEL", "main")
    else:
        bronze.rmdir()
        if invalid == "file":
            bronze.write_text("not a directory")
    changed = []
    monkeypatch.setattr(os, "chown", lambda *args: changed.append(args))

    with pytest.raises(IngestaError):
        runtime.bootstrap()
    assert not changed


@pytest.mark.parametrize("name", runtime.STORAGE_DIRECTORIES)
def test_worker_refuses_unwritable_storage_before_reporting_ready(mounted, monkeypatch, name):
    runtime.bootstrap()
    denied = mounted / "lake" / name
    original = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: path != denied and original(path, mode))

    with pytest.raises(IntegrityError, match="Sin permiso de escritura"):
        runtime.worker(10)
    assert not runtime.token_paths()[1].exists()


def test_storage_check_does_not_write_probe_files(mounted):
    runtime.bootstrap()
    before = {p: p.read_bytes() for p in (mounted / "lake").rglob("*") if p.is_file()}
    assert runtime.storage_check() == {"status": "WRITABLE"}
    assert before == {p: p.read_bytes() for p in (mounted / "lake").rglob("*") if p.is_file()}


@pytest.mark.parametrize("budget", [1, 3, 5])
def test_mia_turn_budget_is_configurable_without_changing_batch_memory(
    mounted, monkeypatch, budget
):
    monkeypatch.setenv("INGESTA_MIA_BATCHES_PER_TURN", str(budget))
    assert runtime.settings()[2].mia_batches_per_turn == budget


@pytest.mark.parametrize("budget", ["0", "101", "invalid"])
def test_invalid_mia_budget_is_rejected_before_ingestion(mounted, monkeypatch, budget):
    monkeypatch.setenv("INGESTA_MIA_BATCHES_PER_TURN", budget)
    with pytest.raises((ValueError, IngestaError)):
        runtime.settings()


def test_wrong_environment_or_nonempty_unknown_volume_is_never_adopted(mounted, monkeypatch):
    (mounted / "lake" / "unknown.txt").write_text("existing")
    with pytest.raises(IntegrityError, match="no vacío"):
        runtime.bootstrap()
    (mounted / "lake" / "unknown.txt").unlink()
    runtime.bootstrap()
    monkeypatch.setenv("INGESTA_CHANNEL", "main")
    with pytest.raises(IntegrityError, match="otro entorno"):
        runtime.check()


def test_check_validates_accepted_table_without_writes_and_rejects_pending(mounted):
    runtime.bootstrap()
    _, _, config = runtime.settings()
    (config.sources[0][1] / "SIP_MODELO.csv").write_text("1;3081/360;1;\n")
    run(config)
    before = {str(p): p.read_bytes() for p in config.silver_root.rglob("*") if p.is_file()}
    assert runtime.check()["versions"]["SIP_MODELO"] == 0
    assert before == {str(p): p.read_bytes() for p in config.silver_root.rglob("*") if p.is_file()}
    with sqlite3.connect(config.control_path) as db:
        db.execute("UPDATE batches SET state='UNKNOWN'")
    db.close()
    with pytest.raises(IntegrityError, match="Recuperar"):
        runtime.check()
    assert runtime.check(allow_pending=True)["pending"][0]["state"] == "UNKNOWN"


def test_check_rejects_incompatible_existing_binding(mounted):
    runtime.bootstrap()
    _, _, config = runtime.settings()
    (config.sources[0][1] / "SIP_MODELO.csv").write_text("1;3081/360;1;\n")
    run(config)
    with sqlite3.connect(config.control_path) as db:
        db.execute("UPDATE settings SET value='{}' WHERE key='binding'")
    db.close()
    with pytest.raises(IntegrityError, match="incompatibles"):
        runtime.check()


def test_health_activation_and_stale_heartbeat_are_separate_from_quality(mounted):
    runtime.bootstrap()
    token, status, activation = runtime.token_paths()
    runtime.atomic_json(status, {"token": token, "phase": "READY"})
    assert not activation.exists()
    assert runtime.activate()["status"] == "ACTIVATED"
    assert json.loads(activation.read_text()) == {"token": token}
    runtime.atomic_json(status, {"token": token, "phase": "RUNNING"})
    assert runtime.health()["phase"] == "RUNNING"
    os.utime(status, (time.time() - 100, time.time() - 100))
    with pytest.raises(IntegrityError, match="atrasado"):
        runtime.health()


def test_sigterm_finishes_current_unit_and_never_starts_next_one(mounted, monkeypatch):
    from ingesta_delta_lake import service

    runtime.bootstrap()
    token, _, activation = runtime.token_paths()
    runtime.atomic_json(activation, {"token": token})
    callbacks, processed = {}, []
    monkeypatch.setattr(
        signal, "signal", lambda number, callback: callbacks.update({number: callback})
    )

    def unit(config, **kwargs):
        assert kwargs["runtime_owner"] is True
        assert kwargs["stop_requested"]() is False
        processed.append(config.family)
        callbacks[signal.SIGTERM]()
        assert kwargs["stop_requested"]() is True
        return {"status": "NO_CHANGE"}

    monkeypatch.setattr(service, "run", unit)
    assert runtime.worker(10)["status"] == "STOPPED"
    assert processed == ["SIP_MODELO"]
    assert len(list((mounted / "lake/logs").glob("*.jsonl"))) == 1
    event = json.loads(next((mounted / "lake/logs").glob("*.jsonl")).read_text())
    assert event["activation_token"] == token and event["channel"] == "develop"
    with pytest.raises(IntegrityError, match="no preparado"):
        runtime.health()


def test_manual_ingest_cannot_overlap_whole_worker(config, source):
    config.silver_root.mkdir()
    with portalocker.Lock(str(config.silver_root / ".runtime.lock"), mode="a", timeout=0):
        with pytest.raises(IngestaError, match="otro escritor"):
            run(config)
        # El worker que ya posee ese bloqueo sigue usando el bloqueo por unidad.
        assert run(config, runtime_owner=True)["status"] == "APPLIED"


def test_parallel_worker_runs_dependency_phases_and_audits_each_child(mounted, monkeypatch):
    from ingesta_delta_lake import workers

    monkeypatch.setenv("INGESTA_WORKERS", "2")
    runtime.bootstrap()
    token, status, activation = runtime.token_paths()
    runtime.atomic_json(activation, {"token": token})
    stop_file = status.with_suffix(".stop")
    stop_file.touch()  # A stop request from a previous process must not stop this activation.
    callbacks, phases = {}, []
    monkeypatch.setattr(signal, "signal", lambda n, f: callbacks.update({n: f}))

    def phase(base, families, stop, stop_path, record, active, lane="all", **_):
        assert not stop_file.exists()
        assert stop_path == stop_file
        phases.append(families)
        active([{"family": families[0], "pid": 123}])
        for family in families:
            record(family, {"status": "NO_CHANGE"}, 1)
        active([])
        if families == workers.PHASES[-1]:
            callbacks[signal.SIGTERM]()

    monkeypatch.setattr(workers, "run_phase", phase)
    assert runtime.worker(10)["status"] == "STOPPED"
    assert tuple(phases) == workers.PHASES
    events = [
        json.loads(line)
        for line in next((mounted / "lake/logs").glob("*.jsonl")).read_text().splitlines()
    ]
    assert len(events) == len(runtime.ORDER)
    assert all(e["activation_token"] == token and e["seconds"] == 1 for e in events)


def test_image_selftest_runs_real_delta_recovery_without_test_dependencies():
    from ingesta_delta_lake.runtime_selftest import self_test

    assert self_test()["status"] == "PASSED"


def test_runtime_cli_describe_and_report_failure(mounted, capsys):
    from ingesta_delta_lake.contracts import MIA_DEFECT_SCHEMA, get_contract
    from ingesta_delta_lake.live_epoch import BOOTSTRAP
    from ingesta_delta_lake.sources import SILVER_EXPORTS
    from ingesta_delta_lake.workers import PHASES

    assert runtime.main(["describe"]) == 0
    value = json.loads(capsys.readouterr().out)
    contracts = value["contracts"]
    family = "SIP_MP9_DEFECTO_MIA"
    contract = get_contract(family)
    published = contracts[family]
    # Bronze captures the exact suffix, Silver publishes this contract, Gold reads
    # codigo_defecto with codigo_zona == 1. The family name is the join key.
    assert set(contracts) == set(runtime.ORDER)
    assert family in SILVER_EXPORTS
    assert family in BOOTSTRAP
    assert any(family in phase for phase in PHASES)
    assert published["name"] == contract.name == "sip_mp9_defecto_mia_aiala_v1"
    assert contract.key == "clave_defecto_mia"
    assert published["schema"] == str(MIA_DEFECT_SCHEMA)
    assert [field.name for field in MIA_DEFECT_SCHEMA] == [
        "clave_defecto_mia",
        "id_defecto_fenix",
        "codigo_defecto",
        "codigo_zona",
        "descripcion",
    ]
    assert runtime.main(["check"]) == 3
    assert json.loads(capsys.readouterr().err)["status"] == "FAILED"


def test_preflight_never_ignores_wal_and_owner_reads_it_before_recovery(tmp_path):
    path = tmp_path / "source.sqlite"
    with sqlite3.connect(path) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE sample(value TEXT)")
        writer.execute("INSERT INTO sample VALUES('confirmed')")
        writer.commit()
        files = {str(p): p.read_bytes() for p in tmp_path.iterdir() if not p.name.endswith("-shm")}
        with pytest.raises(IntegrityError, match="Recuperar WAL"):
            with runtime.control_read(path):
                pytest.fail("No debe leer una versión que omita WAL")
        with runtime.control_read(path, allow_pending=True) as reader:
            assert reader.execute("SELECT value FROM sample").fetchone()[0] == "confirmed"
        assert files == {
            str(p): p.read_bytes() for p in tmp_path.iterdir() if not p.name.endswith("-shm")
        }


@pytest.mark.parametrize(
    "key,value",
    [
        ("INGESTA_CHANNEL", "development"),
        ("INGESTA_INSTANCE", "short"),
        ("INGESTA_SETTINGS", '{"plant":"AIALA"}'),
    ],
)
def test_runtime_settings_reject_invalid_or_unknown_input(mounted, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(IngestaError):
        runtime.settings()


def test_continuous_backlog_cannot_starve_derived(mounted, monkeypatch):
    from ingesta_delta_lake import service

    runtime.bootstrap()
    _, _, activation = runtime.token_paths()
    runtime.atomic_json(activation, {"token": "a" * 32})
    callbacks, calls, waits = {}, [], []
    monkeypatch.setattr(signal, "signal", lambda n, f: callbacks.update({n: f}))
    original_wait = runtime.threading.Event.wait

    def wait(event, timeout=None):
        if timeout is not None:
            waits.append(timeout)
        return original_wait(event, None if timeout is None else min(timeout, 0.01))

    monkeypatch.setattr(runtime.threading.Event, "wait", wait)

    def unit(cfg, **kwargs):
        calls.append(cfg.family)
        assert cfg.mia_batches_per_turn == 3
        if cfg.family == "ASIGNACION_PRODUCCION_RAMAL":
            callbacks[signal.SIGTERM]()
        remaining = 2 if calls.count("LISTA_AR") == 1 and cfg.family == "LISTA_RECH" else 0
        return {"status": "NO_CHANGE", "remaining_versions": remaining}

    monkeypatch.setattr(service, "run", unit)
    runtime.worker(600)
    assert calls.count("LISTA_AR") == calls.count("CONT_ZC") == 1
    assert calls.count("ASIGNACION_PRODUCCION_RAMAL") == 1
    assert 600 not in waits
    events = [
        json.loads(line)
        for line in next((mounted / "lake/logs").glob("*.jsonl")).read_text().splitlines()
    ]
    assert not any(e["result"]["status"] == "DEFERRED_BACKLOG" for e in events)


def test_idle_after_catchup_uses_next_scan_deadline_not_another_full_interval(mounted, monkeypatch):
    from ingesta_delta_lake import service

    runtime.bootstrap()
    _, _, activation = runtime.token_paths()
    runtime.atomic_json(activation, {"token": "a" * 32})
    callbacks, calls, waits = {}, [], []
    monkeypatch.setattr(signal, "signal", lambda n, f: callbacks.update({n: f}))
    original = runtime.threading.Event.wait

    def wait(event, timeout=None):
        if timeout is not None:
            waits.append(timeout)
        return original(event, None if timeout is None else min(timeout, 0.001))

    def unit(cfg, **_):
        calls.append(cfg.family)
        if calls.count("SIP_MODELO") > 1:
            callbacks[signal.SIGTERM]()
        return {"status": "NO_CHANGE", "next_input_scan_at": time.time() + 2}

    monkeypatch.setattr(runtime.threading.Event, "wait", wait)
    monkeypatch.setattr(service, "run", unit)
    monkeypatch.setattr("ingesta_delta_lake.common.history_yields", lambda moment=None: False)
    runtime.worker(600)
    assert calls.count("SIP_MODELO") == 2
    assert any(1 <= delay <= 2 for delay in waits)
    assert not any(500 < delay <= 600 for delay in waits)


@pytest.mark.parametrize("count", [1, 2])
def test_derived_cadence_is_bounded_with_permanent_backlog(mounted, monkeypatch, count):
    from ingesta_delta_lake import service, workers

    monkeypatch.setenv("INGESTA_WORKERS", str(count))
    runtime.bootstrap()
    _, _, activation = runtime.token_paths()
    runtime.atomic_json(activation, {"token": "a" * 32})
    callbacks, derived, clock = {}, [], [0]
    monkeypatch.setattr(signal, "signal", lambda n, f: callbacks.update({n: f}))
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(runtime.threading.Event, "wait", lambda *_: False)

    def unit(cfg, **_):
        if cfg.family == "SIP_MODELO":
            clock[0] += 200
        if cfg.family == "ASIGNACION_PRODUCCION_RAMAL":
            derived.append(clock[0])
            if len(derived) == 2:
                callbacks[signal.SIGTERM]()
        return {"status": "NO_CHANGE", "remaining_versions": 1}

    def phase(base, families, stop, stop_path, record, active, lane="all", **_):
        for family in families:
            record(family, unit(__import__("dataclasses").replace(base, family=family)), 0)

    monkeypatch.setattr(service, "run", unit)
    monkeypatch.setattr(workers, "run_phase", phase)
    assert runtime.worker(600)["status"] == "STOPPED"
    assert derived == [200, 800]
