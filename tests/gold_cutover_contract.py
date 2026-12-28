"""Runs explicitly with the pinned Gold environment on Windows and Linux."""

import json
import time
from pathlib import Path

import pytest


def test_cutover_requires_full_equality_and_resumes_after_partial_removal(
    tmp_path, monkeypatch, capsys
):
    from tests.gold.test_industrial import _create_legacy_176_store

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scripts import live_cutover as cut

    _, root, _, _ = _create_legacy_176_store(tmp_path, historical_pins=True)
    checkpoint = root.parent / "checkpoint"
    checkpoint.mkdir(exist_ok=True)
    (checkpoint / "identity.json").write_text('{"lane":"live"}')
    start = min(r["inicio"] for r in cut.snapshot(root).rows("quality_scores"))
    monkeypatch.setenv("FENIX_LIVE_T0", start.isoformat())

    def execute():
        cut.run(root, time.monotonic() + 120)

    reader = root / "readers" / "active.json"
    reader.parent.mkdir(exist_ok=True)
    reader.write_text(json.dumps({"publication_id": cut.snapshot(root).publication_id}))
    with pytest.raises(RuntimeError, match="Pinned reader"):
        execute()
    reader.unlink()
    dirs = [root / "tables" / n for n in cut.ind.LEGACY_TABLES]
    assert len(dirs) == 36 and all(d.is_dir() for d in dirs)
    (root / "verified-cutover-stale.json").write_text("invalid")
    (root / "history-cutover.json").write_text('{"verified":999999}')

    def forbid(*args, **kwargs):
        pytest.fail("No publication-chain recovery during industrial cutover")

    monkeypatch.setattr(cut.business, "_fill_from_pins", forbid)
    actual = cut.actual

    def changed(head, name, **kwargs):
        index = actual(head, name, **kwargs)
        if name == "score_components":
            index[next(iter(index))] = b"changed"
        return index

    with monkeypatch.context() as patch:
        patch.setattr(cut, "actual", changed)
        with pytest.raises(RuntimeError, match="Full row equivalence failed"):
            execute()
    assert all(d.is_dir() for d in dirs)
    retire = cut.maint._retire_live_tables

    def interrupt(root, pins, sweep):
        file_limit = 8192
        sweep.files = file_limit - 1
        assert not sweep.done
        retire(root, pins, sweep)
        assert sweep.files == file_limit and sweep.done
        raise RuntimeError("interrupted")

    def industrial_rows():
        head = cut.snapshot(root)
        cut.validate_target(head)
        return {
            name: sorted(
                cut.signature(row)
                for batch in head.batches(name, _physical=True)
                for row in batch.to_pylist()
            )
            for name in cut.ind.INDUSTRIAL
        }

    with monkeypatch.context() as patch:
        patch.setattr(cut.maint, "_retire_live_tables", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            execute()
    assert "PENDING" in capsys.readouterr().out
    before_resume = industrial_rows()
    execute()
    assert all(not d.exists() for d in dirs)
    assert industrial_rows() == before_resume
    rows = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.startswith('{"table":')
    ]
    progress = json.loads((root / "group-cutover.json").read_text())
    assert progress["phase"] == "complete"
    assert progress["physical_bytes_released"] > 0
    assert len(rows) == 36
    assert {row["table"] for row in rows} == set(cut.ind.LEGACY_TABLES)
    assert all(row["state"] == "REMOVED" and not row["dependencies"] for row in rows)
    with capsys.disabled():
        for row in rows:
            print("Synthetic Delta:", json.dumps(row))
    first = cut.snapshot(root).publication_id
    execute()
    assert cut.snapshot(root).publication_id == first
    assert capsys.readouterr().out.count('"state": "ALREADY_ABSENT"') == 36


@pytest.mark.parametrize("incremental", [False, True])
def test_exact_mia_precision_and_real_discrepancies(monkeypatch, incremental):
    from datetime import datetime, timedelta

    from app.domain.errors import ApplicationError
    from app.gold import metrics
    from app.gold.compact_results import replay
    from app.gold.scenarios import rates_from_amounts
    from app.gold.scoring import calculate

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scripts.cutover_equivalence import compare

    config = json.loads(
        (Path(metrics.__file__).parents[3] / "config/customer_score.json").read_text()
    )
    start = datetime(2026, 1, 1)
    end = start + timedelta(hours=1)
    window = metrics.Window("production", "HOUR", start, end, end)
    sample = dict(
        id_produccion="production", linea="line", ramal=1, periodo_inicio=start, periodo_fin=end
    )
    defect = dict(espacio_defecto="MIA", codigo_defecto="7")
    mia = metrics.mia_bases(
        [{**sample, **defect, "rechazos": 7}], [{**sample, "inspeccionadas": 1600}], window
    )
    if incremental:
        mia["rates"] = rates_from_amounts(mia["amounts"], mia["exposure"])
    ar = dict(
        exposure=dict(**window.key, capacity_basis_id="capacity", tiempo_disponible_us=1000),
        amounts=[],
    )
    zc = [dict(**window.key, id_base_zc="zc", rueda=100, teoricos=100, muestras=1)]
    refs = dict(
        sets=[dict(reference_id="ref")],
        values=[
            dict(
                **defect,
                reference_id="ref",
                media_percent=0.1,
                sigma_percent=0.0,
                muestras=4,
                estado="READY",
            )
        ],
    )
    tables = calculate(
        window,
        mia=mia,
        ar=ar,
        zc=zc,
        reference=refs,
        config=config,
        config_id="config",
        profile_confirmed=True,
        coverage_ready=True,
        calculation_time=end,
        line="line",
    ).tables
    score = tables.pop("quality_scores")[0]
    assert tables["quality_score_components"][0]["contribucion"] == (
        0.0937 if incremental else 0.0938
    )
    tables.update(
        mia_window_exposures=[mia["exposure"]],
        mia_window_bases=mia["amounts"],
        ar_window_exposures=[ar["exposure"]],
        ar_window_bases=[],
        zc_window_bases=zc,
        productions=[dict(id_produccion="production", linea="line")],
    )
    ref = dict(mia_reference_sets=refs["sets"], mia_reference_values=refs["values"])
    scope = dict(
        scope_id=window.identity,
        source="quality_scores",
        id_produccion="production",
        period_start=start,
        period_end=end,
        estado="READY",
        reason_code=None,
    )
    if not incremental:
        with pytest.raises(ApplicationError, match="no reproducen exactamente"):
            replay(
                dict(
                    score=score,
                    scope=scope,
                    tables=tables,
                    reference=ref,
                    config=dict(score=config, catalogs={}),
                    publication="pub",
                )
            )
    compare(score, scope, tables, ref, config)
    with pytest.raises(ValueError, match="total_penalty"):
        compare(
            {**score, "total_penalty": score["total_penalty"] + 0.0001}, scope, tables, ref, config
        )
    with pytest.raises(ValueError, match="period_end"):
        compare(score, {**scope, "period_end": start}, tables, ref, config)
    with pytest.raises(ValueError, match="mia_window_exposures"):
        compare(score, scope, {**tables, "mia_window_exposures": []}, ref, config)


def test_resume_199_no_legacy_business_sources_and_block_on_replay(tmp_path, monkeypatch, capsys):
    from tests.gold.test_industrial import _create_legacy_176_store

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scripts import cutover_equivalence as eq
    from scripts import live_cutover as cut

    _, root, _, _ = _create_legacy_176_store(tmp_path, historical_pins=True)
    checkpoint = root.parent / "checkpoint"
    checkpoint.mkdir(exist_ok=True)
    (checkpoint / "identity.json").write_text('{"lane":"live"}')
    start = min(r["inicio"] for r in cut.snapshot(root).rows("quality_scores"))
    monkeypatch.setenv("FENIX_LIVE_T0", start.isoformat())
    cut.ind.migrate(root, cleanup=False)
    keep = {f"tables/{name}" for name in cut.ind.OMITTED}
    cut.maint._retire_live_tables(
        root, keep, cut.maint._LiveSweep(time.monotonic() + 30, time.time())
    )

    def remaining():
        return {n for n in cut.ind.LEGACY_TABLES if (root / "tables" / n).exists()}

    assert remaining() == cut.ind.OMITTED and len(remaining()) == 17

    def forbidden(*args, **kwargs):
        pytest.fail("No reconstruction from retired sources")

    monkeypatch.setattr(cut, "check_source", forbidden)
    monkeypatch.setattr(cut, "transfer", forbidden)
    load = eq.configuration

    def wrong_weight(root, key):
        value = load(root, key)
        value["score"]["weights"]["dar"] += 1
        return value

    with monkeypatch.context() as patch:
        patch.setattr(eq, "configuration", wrong_weight)
        with pytest.raises(RuntimeError, match="DAR.peso"):
            cut.run(root, time.monotonic() + 120)
    log = capsys.readouterr().out
    assert "id_resultado" in log and "DAR.peso" in log
    assert remaining() == cut.ind.OMITTED
    assert not cut.snapshot(root).manifest.get("business_history")
    cut.run(root, time.monotonic() + 120)
    assert not remaining()
    assert cut.snapshot(root).manifest["business_history"]["verified"] > 0
