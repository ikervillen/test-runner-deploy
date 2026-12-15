from datetime import datetime, timedelta
from pathlib import Path

import pyarrow as pa
from deltalake import CommitProperties, DeltaTable, WriterProperties, write_deltalake

from app.gold.calculation_storage import write_blocks
from app.gold.industrial import BASES, BASES_BLOCK, PACKED, _pack, fold

from .test_pipeline import calculation as calculation


def _base(start, code, rejected=10):
    row = {
        "id_produccion": "production",
        "tipo_ventana": "HOUR",
        "inicio": start,
        "fin": start + timedelta(hours=1),
        "corte": start + timedelta(hours=1),
        "seleccion_id": "all",
        "espacio_defecto": "fenix_mia",
        "codigo_defecto": str(code),
        "rechazos": rejected,
        "inspected_basis_id": "denominator",
        "model_key": "derived-dimension",
    }
    return row


def _arrow(rows):
    return pa.Table.from_pylist(
        [_pack(BASES, "mia_window_bases", row) for row in rows],
        schema=PACKED[BASES],
    )


def test_persists_numeric_windows_without_transient_inspections_and_zero_amounts():
    start = datetime(2026, 12, 14, 8)
    persisted = fold(
        {
            "inspection_bases": [{"id_base": "paired-only-during-calculation"}],
            "mia_window_bases": [_base(start, 1, 0), _base(start, 2)],
        }
    )
    assert len(persisted[BASES]) == 1
    assert persisted[BASES][0]["rechazos"] == 10
    assert "model_key" not in persisted[BASES][0]
    assert persisted[BASES][0][BASES_BLOCK] == "2026-12-14-08"


def test_append_noop_and_correction_preserve_unaffected_parquet(tmp_path):
    start = datetime(2026, 12, 14, 8)
    current_hour = start + timedelta(hours=2)
    historical = [_base(start, code) for code in range(500)]
    new = [_base(current_hour, 1), _base(current_hour, 2)]
    writer = WriterProperties(compression="ZSTD")
    write_deltalake(tmp_path, _arrow(historical), partition_by=[BASES_BLOCK])
    initial = DeltaTable(str(tmp_path))
    historical_files = set(initial.file_uris())
    assert (
        write_blocks(
            initial, _arrow(new), CommitProperties(), writer, hours=[("production", current_hour)]
        )
        == "append"
    )
    after_append = DeltaTable(str(tmp_path))
    assert write_blocks(after_append, _arrow(new), CommitProperties(), writer) == "reuse"
    assert DeltaTable(str(tmp_path)).version() == after_append.version()
    updated = [_base(current_hour, 1, 11), _base(current_hour, 3)]
    assert (
        write_blocks(
            after_append,
            _arrow(updated),
            CommitProperties(),
            writer,
            hours=[("production", current_hour)],
        )
        == "block_merge"
    )
    final = DeltaTable(str(tmp_path))
    assert historical_files <= set(final.file_uris())
    assert final.history(1)[0]["operationMetrics"]["num_target_rows_copied"] == 0
    assert final.to_pyarrow_table().num_rows == len(historical) + len(updated)
    active = {Path(path) for path in final.file_uris()}
    retired = set(tmp_path.rglob("*.parquet")) - active
    assert sum(path.stat().st_size for path in retired) > 0


def test_six_table_cutover_preserves_scores_components_and_simulation(
    tmp_path, calculation, monkeypatch
):
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.factory import create_app
    from app.gold.business_history import advance
    from app.gold.calculation_storage import upgrade
    from app.gold.common import atomic_json
    from app.gold.live_retention import migrate
    from app.gold.maintenance import maintain_live
    from app.gold.pipeline import build
    from app.gold.publications import Publisher, Snapshot

    from .test_api import payload
    from .test_pipeline import CUTOFF, bundle

    source, config = calculation
    root = tmp_path / "gold"
    tables, _ = build(
        source, bundle=bundle(), config=config, cutoff=CUTOFF, calculation_time=CUTOFF
    )
    try:
        Publisher(root, environment="test", plant="AV").publish(
            source,
            fold(tables, legacy_bases=True),
            config_id="old",
            cutoff=CUTOFF.isoformat(),
            coverage=[],
        )
    finally:
        tables.close()
    before = Snapshot.open(root, scoped=True)
    score = before.rows("quality_scores")[0]
    atomic_json(
        root / "configs" / f"{score['config_id']}.json",
        {"schema_id": "quality-effective-config-v1", "score": config, "catalogs": bundle()},
    )
    settings = Settings(
        data_root=tmp_path / "unused",
        data_backend="gold",
        gold_root=root,
        customer_score_config_path=tmp_path / "unused.json",
    )
    client = TestClient(create_app(settings))
    names = ("quality_scores", "quality_score_components", "aql_score_details", "zc_score_details")
    expected = {name: sorted(before.rows(name), key=str) for name in names}
    request = {**payload(), "score_config_override": {"weights": {"dar": 12}}}
    response = client.post("/api/customer-score/query", json=request)
    assert response.status_code == 200 and response.json()["productions"]
    assert upgrade(root, before)
    after = Snapshot.open(root, require_gold_contract=True, scoped=True)
    assert len(after.manifest["tables"]) == 6
    assert {name: sorted(after.rows(name), key=str) for name in names} == expected
    assert not after.rows("inspection_bases")
    assert not upgrade(root, after)
    floor = min(row["inicio"] for row in before.rows("quality_scores"))
    monkeypatch.setenv("FENIX_LIVE_T0", floor.isoformat())
    for _ in range(24):
        state = advance(root, seconds=25, floor=floor)
        if state["status"] == "INDEPENDENT":
            break
        if state["status"] == "ARCHIVE_CATCHUP":
            migrate(root, max_publications=16, budget=64)
    assert state["status"] == "INDEPENDENT"
    assert maintain_live(root, seconds=20, phase=0, offline=True)["files"] > 0
    assert not (root / before.ref(BASES)["uri"]).exists()
    replay = client.post("/api/customer-score/query", json=request)
    assert replay.status_code == 200
    assert replay.json()["productions"] == response.json()["productions"]
