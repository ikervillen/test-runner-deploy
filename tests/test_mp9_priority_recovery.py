"""MP9 is the source of truth; catalog and assignments must follow it immediately."""

import json
import sys
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from deltalake import DeltaTable
from test_mp9 import line
from test_pipeline_runtime import pipeline_config as pipeline_config

from ingesta_delta_lake.catalog import production_id
from ingesta_delta_lake.historical_recovery import recover_history
from ingesta_delta_lake.pipeline_intake import Intake
from ingesta_delta_lake.pipeline_runtime import PipelineWorker

GOLD_BACKEND = Path(__file__).resolve().parents[2] / "gold" / "backend"


def _live_config(config):
    return replace(
        config,
        timestamp_policy="local_naive_test_v1",
        line_by_origin=(("AV21", "AV21"),),
    )


def _mp9_snapshot(*productions):
    rows = []
    for identifier, machine, on, off in productions:
        rows.append(line(identifier, 754, on=on, off=off, machine=machine, zone=1))
        rows.append(
            line(
                identifier + 1000,
                754,
                on=on,
                off=off,
                machine=machine,
                zone=2,
                rel=identifier,
            )
        )
    return "".join(rows)


def _write_rech_backlog(folder, count=40):
    for index in range(count):
        stamp = f"13122026_{index:06d}"
        (folder / f"{stamp}_LISTA_RECH.csv").write_text("not-a-lista-rech\n", encoding="utf-8")


def _captured_names(worker, family):
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        return {
            Path(row[0]).name
            for row in intake.db.execute("SELECT source_path FROM inputs WHERE family=?", (family,))
        }


def _table(worker, name):
    path = worker.storage.silver / worker.source.plant / name
    if not path.exists():
        return []
    return DeltaTable(str(path)).to_pyarrow_table().to_pylist()


def _pending_family(worker, family):
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        return intake.db.execute(
            "SELECT COUNT(*) FROM inputs WHERE family=? AND state!='HANDLED'",
            (family,),
        ).fetchone()[0]


def _catalog_by_root(worker):
    return {row["id_zc_raiz"]: row for row in _table(worker, "catalogo_producciones")}


def test_recovery_consolidates_mp9_and_catalog_before_lista_rech_backlog(
    config, pipeline_config, tmp_path
):
    live = _live_config(config)
    source = live.sources[0][1]
    (source / "SIP_MODELO.csv").write_text("754;3081/360;1;\n", encoding="utf-8")
    closed = _mp9_snapshot(
        (1561, 1, "23/12/2026 6:08:00", "23/12/2026 14:07:00"),
        (1562, 2, "23/12/2026 7:08:00", "23/12/2026 15:07:00"),
    )
    opened = closed + _mp9_snapshot((1563, 3, "23/12/2026 16:08:00", ""))
    recovery = tmp_path / "DANTA" / "AV21"
    recovery.mkdir(parents=True)
    _write_rech_backlog(recovery)
    (recovery / "23122026_180000_MP9_CAMBIO_MODELO.csv").write_text(closed, encoding="utf-8")
    (source / "MP9_CAMBIO_MODELO.csv").write_text(opened, encoding="utf-8")
    worker = PipelineWorker(pipeline_config, "live", live)

    partial = recover_history(
        worker,
        tmp_path / "DANTA",
        include_live_sources=True,
        turns=2,
        batch_files=2,
        publish_force_scores=False,
    )
    captured_rech = _captured_names(worker, "LISTA_RECH")
    assert len(captured_rech) < 40, partial
    assert "23122026_180000_MP9_CAMBIO_MODELO.csv" in _captured_names(worker, "MP9_CAMBIO_MODELO")
    mp9_ids = {row["ID"] for row in _table(worker, "mp9_cambio_modelo")}
    assert {1561, 1562, 1563} <= mp9_ids, partial
    catalog = _catalog_by_root(worker)
    assert catalog[1561]["fecha_fin_zf"] == datetime(2026, 12, 23, 14, 7)
    assert catalog[1562]["fecha_fin_zf"] == datetime(2026, 12, 23, 15, 7)
    assert catalog[1563]["fecha_fin_zf"] is None
    assert production_id("AIALA", "AV21", 1563) == catalog[1563]["id_produccion"]
    assert "derived_pending" in partial

    finished = recover_history(
        worker,
        tmp_path / "DANTA",
        include_live_sources=True,
        batch_files=2,
        publish_force_scores=False,
    )
    again = recover_history(
        worker,
        tmp_path / "DANTA",
        include_live_sources=True,
        batch_files=2,
        publish_force_scores=False,
    )
    assert again["captured"] == 0
    catalog_again = _catalog_by_root(worker)
    assert catalog_again[1561]["fecha_fin_zf"] == catalog[1561]["fecha_fin_zf"]
    assert catalog_again[1563]["id_produccion"] == catalog[1563]["id_produccion"]
    assert finished["captured"] >= 0
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        state = json.loads(intake.setting("historical_recovery"))
        assert state["turns"] >= partial["turns"]


def test_live_cycle_updates_catalog_from_fenix_mp9_despite_lista_rech_backlog(
    config, pipeline_config, tmp_path
):
    live = _live_config(config)
    source = live.sources[0][1]
    (source / "SIP_MODELO.csv").write_text("754;3081/360;1;\n", encoding="utf-8")
    (source / "MP9_CAMBIO_MODELO.csv").write_text(
        _mp9_snapshot(
            (1561, 1, "23/12/2026 6:08:00", "23/12/2026 14:07:00"),
            (1562, 2, "23/12/2026 7:08:00", "23/12/2026 15:07:00"),
            (1563, 3, "23/12/2026 16:08:00", ""),
        ),
        encoding="utf-8",
    )
    _write_rech_backlog(source, count=8)
    (source / "23122026_160800_LISTA_RECH.csv").write_text("not-a-lista-rech\n", encoding="utf-8")
    worker = PipelineWorker(pipeline_config, "live", live)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        worker.cycle(intake)
    catalog = _catalog_by_root(worker)
    assert {1561, 1562, 1563} <= set(catalog)
    assert catalog[1561]["fecha_fin_zf"] is not None
    assert catalog[1563]["fecha_fin_zf"] is None
    assert _pending_family(worker, "LISTA_RECH") > 0


def test_gold_productions_follow_the_reconciled_catalog(config, pipeline_config, tmp_path):
    live = _live_config(config)
    source = live.sources[0][1]
    (source / "SIP_MODELO.csv").write_text("754;3081/360;1;\n", encoding="utf-8")
    recovery = tmp_path / "DANTA" / "AV21"
    recovery.mkdir(parents=True)
    _write_rech_backlog(recovery, count=12)
    (recovery / "23122026_180000_MP9_CAMBIO_MODELO.csv").write_text(
        _mp9_snapshot(
            (1561, 1, "23/12/2026 6:08:00", "23/12/2026 14:07:00"),
            (1562, 2, "23/12/2026 7:08:00", "23/12/2026 15:07:00"),
        ),
        encoding="utf-8",
    )
    (source / "MP9_CAMBIO_MODELO.csv").write_text(
        _mp9_snapshot(
            (1561, 1, "23/12/2026 6:08:00", "23/12/2026 14:07:00"),
            (1562, 2, "23/12/2026 7:08:00", "23/12/2026 15:07:00"),
            (1563, 3, "23/12/2026 16:08:00", ""),
        ),
        encoding="utf-8",
    )
    worker = PipelineWorker(pipeline_config, "live", live)
    recover_history(
        worker,
        tmp_path / "DANTA",
        include_live_sources=True,
        turns=2,
        batch_files=2,
        publish_force_scores=False,
    )
    assert len(_captured_names(worker, "LISTA_RECH")) < 12
    catalog_by_root = _catalog_by_root(worker)
    catalog = list(catalog_by_root.values())
    mp9 = _table(worker, "mp9_cambio_modelo")
    models = _table(worker, "sip_modelo")
    # Gold marks a production CLOSED from catalog fecha_fin_zf; CI has no Gold checkout.
    assert catalog_by_root[1561]["fecha_fin_zf"] == datetime(2026, 12, 23, 14, 7)
    assert catalog_by_root[1562]["fecha_fin_zf"] == datetime(2026, 12, 23, 15, 7)
    assert catalog_by_root[1563]["fecha_fin_zf"] is None
    gold_context = GOLD_BACKEND / "app" / "gold" / "context.py"
    if not gold_context.is_file():
        return
    sys.path.insert(0, str(GOLD_BACKEND))
    from app.gold.context import productions

    rows, _pending = productions(catalog, mp9, models, [], [])
    by_root = {row["id_zc_raiz"]: row for row in rows}
    assert by_root[1561]["estado_produccion"] == "CLOSED"
    assert by_root[1562]["estado_produccion"] == "CLOSED"
    assert by_root[1563]["estado_produccion"] == "OPEN"
    assert by_root[1561]["fecha_fin_zc"] == datetime(2026, 12, 23, 14, 7)
