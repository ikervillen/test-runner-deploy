from datetime import datetime

from app.gold.common import canonical, digest
from app.gold.evidence import referenced_files
from app.gold.industrial import INDUSTRIAL, fold, legacy_rows
from app.gold.schemas import SCHEMAS


def _row(name, **values):
    row = {}
    for field in SCHEMAS[name]:
        if field.name in values:
            row[field.name] = values[field.name]
        elif field.nullable:
            row[field.name] = None
        elif str(field.type).startswith("timestamp"):
            row[field.name] = datetime(2026, 11, 24, 10, 20)
        elif str(field.type).startswith("int") or str(field.type).startswith("double"):
            row[field.name] = 1
        elif str(field.type).startswith("bool"):
            row[field.name] = True
        else:
            row[field.name] = "x"
    row.update(values)
    return row


def test_fold_keeps_the_score_and_the_numeric_base():
    start = datetime(2026, 11, 24, 11, 0)
    end = datetime(2026, 11, 24, 12, 0)
    score = _row(
        "quality_scores",
        id_resultado="hour",
        id_produccion="prod",
        tipo_ventana="HOUR",
        inicio=start,
        fin=end,
        corte=end,
        seleccion_id="all",
        config_id="cfg",
        formula_version="shared-score-math-v1",
        total_penalty=4.0,
        normalized_score=4.0,
        evaluated_weight=1.0,
        estado_interpretacion="OK",
        fecha_calculo=end,
        basis_publication_id="old-publication",
    )
    base = _row(
        "mia_window_bases",
        id_produccion="prod",
        tipo_ventana="HOUR",
        inicio=start,
        fin=end,
        corte=end,
        seleccion_id="all",
        espacio_defecto="fenix_mia",
        codigo_defecto="9",
        rechazos=3,
        inspected_basis_id="base",
    )
    stored = fold(
        {
            "quality_scores": [score],
            "productions": [
                _row(
                    "productions",
                    id_produccion="prod",
                    planta="AV",
                    linea="L1",
                    estado_produccion="OPEN",
                    estado_dato="VALID",
                )
            ],
            "quality_score_components": [
                _row(
                    "quality_score_components",
                    id_resultado="hour",
                    componente="MIA",
                    score=4.0,
                    peso=1.0,
                    contribucion=4.0,
                    basis_reference="base",
                )
            ],
            "mia_window_bases": [base],
        }
    )
    assert set(stored) == set(INDUSTRIAL)
    assert stored["quality_scores"][0]["linea"] == "L1"
    assert stored["quality_scores"][0]["total_penalty"] == 4.0
    assert stored["quality_scores"][0]["basis_publication_id"] is None
    restored = legacy_rows(stored["calculation_bases"], "mia_window_bases")
    assert restored[0]["rechazos"] == 3
    assert restored[0]["codigo_defecto"] == "9"


def test_referenced_files_includes_a_direct_uri(tmp_path):
    target = tmp_path / "data" / "part.parquet"
    target.parent.mkdir()
    target.write_bytes(b"parquet")
    body = {"tables": [{"name": "scores", "uri": "data/part.parquet", "hash": "abc", "rows": 1}]}
    identity = digest(body)
    (tmp_path / f"{identity}.json").write_bytes(canonical(body))
    assert target.resolve() in referenced_files(tmp_path, identity)


def _create_legacy_176_store(tmp_path, *, name="gold", historical_pins=False):
    """Materialize a real #176 36-table Gold Delta store (partitioned old quality_scores)."""
    from pathlib import Path

    import pyarrow as pa
    from deltalake import CommitProperties, Transaction, write_deltalake

    from app.gold.common import atomic_json, read_json
    from app.gold.contracts import CONTRACT_VERSION
    from app.gold.industrial import LEGACY_CONTRACT_ID, LEGACY_TABLES
    from app.gold.pipeline import build
    from app.gold.publications import RETENTION, Snapshot, promote, reference
    from app.gold.schemas import check_row

    from .test_pipeline import CUTOFF, accepted, bundle

    source_root = tmp_path / f"source_{name}"
    gold_root = tmp_path / name
    accepted(source_root)
    config = read_json(Path(__file__).parents[3] / "config/customer_score.json")
    source_snap = Snapshot.open(source_root)
    tables, coverage = build(
        source_snap,
        bundle=bundle(),
        config=config,
        cutoff=CUTOFF,
        calculation_time=CUTOFF,
    )
    added_178_cols = {
        "linea",
        "id_maquina_fenix",
        "codigo_modelo_botella",
        "estado",
        "motivo",
        "revision",
        "vigente",
    }
    legacy_score_schema = pa.schema(
        [field for field in SCHEMAS["quality_scores"] if field.name not in added_178_cols]
    )
    operation_id = digest(["legacy-176-seed", source_snap.publication_id, name])
    refs = []
    try:
        for table_name in sorted(LEGACY_TABLES):
            rows = list(tables[table_name]) if table_name in tables else []
            if table_name == "quality_scores":
                if historical_pins:
                    rows = [{**row, "basis_publication_id": operation_id} for row in rows]
                prepared = [
                    {
                        k: v
                        for k, v in check_row("quality_scores", row).items()
                        if k not in added_178_cols
                    }
                    for row in rows
                ]
                arrow = pa.Table.from_pylist(prepared, schema=legacy_score_schema)
                partitions = ["id_produccion"]
            else:
                prepared = [check_row(table_name, row) for row in rows]
                arrow = pa.Table.from_pylist(prepared, schema=SCHEMAS[table_name])
                partitions = []
            target = gold_root / "tables" / table_name
            write_deltalake(
                target,
                arrow,
                mode="error",
                partition_by=partitions or None,
                configuration=RETENTION,
                commit_properties=CommitProperties(
                    custom_metadata={"gold_operation_id": operation_id},
                    app_transactions=[Transaction(f"gold:{operation_id}:{table_name}", 1)],
                ),
            )
            refs.append(reference(gold_root, table_name, f"tables/{table_name}", 0, operation_id))
    finally:
        tables.close()

    config_id = digest([config, bundle()])
    atomic_json(
        gold_root / "configs" / f"{config_id}.json",
        {"schema_id": "quality-effective-config-v1", "score": config, "catalogs": bundle()},
    )
    manifest = promote(
        gold_root,
        refs,
        environment="test",
        plant="AV",
        input_id=source_snap.publication_id,
        operation_id=operation_id,
        generation=1,
        previous=None,
        coverage=[
            {
                "source": "publication_scope_status",
                "source_discovery_at": None,
                "rows": len(coverage),
                "estado": "READY",
            }
        ],
        contract={"version": CONTRACT_VERSION, "id": LEGACY_CONTRACT_ID},
    )
    atomic_json(
        gold_root / "lanes" / "live.json",
        {
            "status": "ACKNOWLEDGED",
            "horizon": "COMPLETE",
            "input_publication_id": source_snap.publication_id,
            "mia_reference_mode": None,
            "effective_config_id": None,
            "publication_id": manifest["publication_id"],
        },
    )
    return source_root, gold_root, config, manifest


def test_upgrade_from_176_store_reads_resumes_protects_leases_and_migrates_in_place(tmp_path):
    from datetime import UTC, timedelta

    import pytest
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.factory import create_app
    from app.gold.common import atomic_json, read_json
    from app.gold.industrial import (
        INDUSTRIAL_PREFIX,
        LEGACY_CONTRACT_ID,
        LEGACY_TABLES,
        industrial_id,
        migrate,
    )
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    from .test_api import payload
    from .test_pipeline import CUTOFF, bundle

    source_root, gold_root, config, legacy_manifest = _create_legacy_176_store(tmp_path)

    # 1. Read compatibility BEFORE migration: #176 store opens and serves API/simulator cleanly.
    legacy_snap = Snapshot.open(gold_root, require_gold_contract=True)
    assert legacy_snap.manifest["contract"]["id"] == LEGACY_CONTRACT_ID
    assert len(legacy_snap.manifest["tables"]) == 36
    settings = Settings(
        data_root=tmp_path / "unused",
        data_backend="gold",
        gold_root=gold_root,
        customer_score_config_path=tmp_path / "missing.json",
    )
    client = TestClient(create_app(settings))
    before_live = client.get("/api/live/scores")
    assert before_live.status_code == 200
    before_base = client.post("/api/customer-score/query", json=payload()).json()
    before_sim = client.post(
        "/api/customer-score/query",
        json={**payload(), "score_config_override": {"weights": {"dar": 12}}},
    ).json()
    assert before_base["productions"]
    assert before_sim["productions"]

    # 2. Active reader lease must prevent deleting legacy tables; crash mid-migration must resume.
    lease_path = gold_root / "leases" / "active.json"
    atomic_json(
        lease_path,
        {
            "publication_id": legacy_manifest["publication_id"],
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
    )

    def interrupt(point: str) -> None:
        if point == "migrate:calculation_bases":
            raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError, match="simulated crash"):
        migrate(gold_root, batch_size=2, min_free_bytes=0, failpoint=interrupt)

    # Readers still see the #176 publication untouched after an interrupted migration.
    still_legacy = Snapshot.open(gold_root, require_gold_contract=True)
    assert still_legacy.publication_id == legacy_manifest["publication_id"]

    # Resume migration: completed tables are reused without rewriting, and cutover succeeds.
    result = migrate(gold_root, batch_size=2, min_free_bytes=0)
    assert result["status"] == "MIGRATED"
    assert {"quality_scores", "score_components", "calculation_bases"} <= set(result["resumed"])
    assert not gold_root.with_name(gold_root.name + ".six").exists()
    assert set(result["deferred"]) == set(LEGACY_TABLES)
    assert result["removed"] == []
    assert (gold_root / "tables" / "quality_scores").is_dir()

    # Release the reader lease and finish safe physical deletion of retired tables.
    lease_path.unlink()
    cleanup = migrate(gold_root, min_free_bytes=0)
    assert cleanup["status"] == "INDUSTRIAL"
    assert set(cleanup["removed"]) == set(LEGACY_TABLES)
    assert cleanup["deferred"] == []
    for old_name in LEGACY_TABLES:
        assert not (gold_root / "tables" / old_name).exists()

    # 3. Verify 6-table contract, equivalence on baseline + weight override, and follow-up cycles.
    migrated = Snapshot.open(gold_root, require_gold_contract=True)
    assert migrated.manifest["contract"]["id"] == industrial_id()
    assert migrated.manifest["previous_publication_id"] == legacy_manifest["publication_id"]
    assert read_json(gold_root / "lanes" / "live.json")["publication_id"] == migrated.publication_id
    assert client.get("/api/live/scores").status_code == 200
    assert {ref["name"] for ref in migrated.manifest["tables"]} == set(INDUSTRIAL)
    assert all(
        ref["uri"].startswith(f"{INDUSTRIAL_PREFIX}/") for ref in migrated.manifest["tables"]
    )
    after_base = client.post("/api/customer-score/query", json=payload()).json()
    after_sim = client.post(
        "/api/customer-score/query",
        json={**payload(), "score_config_override": {"weights": {"dar": 12}}},
    ).json()
    assert [
        (p["production_id"], p["total_penalty"], p["dar"]["weight"])
        for p in after_base["productions"]
    ] == [
        (p["production_id"], p["total_penalty"], p["dar"]["weight"])
        for p in before_base["productions"]
    ]
    assert [
        (p["production_id"], p["total_penalty"], p["dar"]["weight"])
        for p in after_sim["productions"]
    ] == [
        (p["production_id"], p["total_penalty"], p["dar"]["weight"])
        for p in before_sim["productions"]
    ]
    assert after_sim["productions"][0]["dar"]["weight"] == 12

    # Subsequent pipeline run publishes onto the migrated 6-table store; replay writes 0 Parquet.
    follow = run(
        source_root,
        gold_root,
        bundle=bundle(),
        config=config,
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
    )
    assert follow["status"] in {"PUBLISHED", "UNCHANGED"}
    parquets_before = sorted(gold_root.rglob("*.parquet"))
    replay = run(
        source_root,
        gold_root,
        bundle=bundle(),
        config=config,
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
    )
    assert replay["status"] == "UNCHANGED"
    assert sorted(gold_root.rglob("*.parquet")) == parquets_before


def test_pipeline_run_auto_migrates_existing_176_store_to_six_tables(tmp_path):
    from app.gold.industrial import industrial_id
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    from .test_pipeline import CUTOFF, bundle

    source_root, gold_root, config, legacy = _create_legacy_176_store(tmp_path, name="auto")
    outcome = run(
        source_root,
        gold_root,
        bundle=bundle(),
        config=config,
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
    )
    assert outcome["status"] in {"PUBLISHED", "UNCHANGED"}
    snap = Snapshot.open(gold_root, require_gold_contract=True)
    assert snap.manifest["contract"]["id"] == industrial_id()
    assert {ref["name"] for ref in snap.manifest["tables"]} == set(INDUSTRIAL)
    historical = Snapshot.open(
        gold_root, publication_id=legacy["publication_id"], require_gold_contract=True
    )
    assert historical.rows("mia_inspections")
    assert (gold_root / "tables" / "dim_model").is_dir()


def test_automatic_retirement_preserves_archive_cursor_and_score_data(tmp_path):
    import os
    from datetime import UTC, timedelta

    from app.gold.common import atomic_json
    from app.gold.industrial import LEGACY_TABLES, migrate
    from app.gold.live_retention import migrate as migrate_archive
    from app.gold.maintenance import maintain_live
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    from .test_pipeline import CUTOFF, bundle

    source, root, config, legacy = _create_legacy_176_store(tmp_path, name="retirement")
    migrate(root, min_free_bytes=0, cleanup=False)
    run(source, root, bundle=bundle(), config=config, cutoff=CUTOFF, environment="test", plant="AV")
    snapshot = Snapshot.open(root, scoped=True)
    assert snapshot.manifest["previous_publication_id"] != legacy["publication_id"]
    before = {
        name: snapshot.rows(name)
        for name in (*INDUSTRIAL, "mia_reference_values", "mia_window_bases", "ar_window_bases")
    }
    now = datetime.now(UTC) + timedelta(days=2)
    archive = root / "live-archive" / "root.json"
    atomic_json(archive, {"cursor": {"publication_id": legacy["publication_id"], "complete": True}})
    assert maintain_live(root, seconds=30, phase=0, now=now)["files"] == 0
    assert all((root / "tables" / name).is_dir() for name in LEGACY_TABLES)
    # The existing archive cursor must traverse the accredited transition first.
    for _ in range(3):
        progress = migrate_archive(root, max_publications=1)
        if progress["status"] == "COMPLETE":
            break
    assert progress["status"] == "COMPLETE"
    assert progress["cursor"]["publication_id"] == snapshot.publication_id
    assert maintain_live(root, seconds=30, phase=0, now=now)["files"] > 0
    assert not any((root / "tables" / name).exists() for name in LEGACY_TABLES)
    after = Snapshot.open(root, scoped=True)
    assert after.publication_id == snapshot.publication_id
    assert {name: after.rows(name) for name in before} == before
    assert maintain_live(root, seconds=30, phase=0, now=now)["files"] == 0

    physical = root / after.manifest["tables"][0]["uri"]
    orphan = physical / "orphan.parquet"
    orphan.write_bytes(b"synthetic abandoned write")
    old = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    os.utime(orphan, (old, old))
    vacuum = maintain_live(root, seconds=30, phase=3)
    assert vacuum["files"] == 1
    assert not orphan.is_file()
    assert maintain_live(root, seconds=30, phase=3)["files"] == 0
    after_vacuum = Snapshot.open(root, scoped=True)
    assert {name: after_vacuum.rows(name) for name in before} == before


def test_offline_cutover_removes_legacy_storage_and_preserves_simulation(tmp_path, monkeypatch):
    from datetime import UTC, timedelta

    import pytest
    from deltalake import CommitProperties, DeltaTable
    from deltalake.exceptions import TableNotFoundError

    from app.config import Settings
    from app.gold.business_history import advance, basis_publication
    from app.gold.common import atomic_json
    from app.gold.industrial import LEGACY_TABLES, migrate
    from app.gold.live_archive import archive
    from app.gold.maintenance import _carried_dependencies, maintain_live
    from app.gold.publications import Snapshot, envelope, promote, reference
    from app.gold.score_simulation import simulate
    from app.infrastructure.cache import LruCache

    _, root, _, legacy = _create_legacy_176_store(tmp_path, historical_pins=True)
    migrate(root, min_free_bytes=0, cleanup=False)
    current = Snapshot.open(root, scoped=True)
    score = next(
        row
        for row in current.rows("quality_scores")
        if row["tipo_ventana"] == "HOUR" and row["formula_version"] == "shared-score-math-v1"
    )
    floor = min(row["inicio"] for row in current.rows("quality_scores"))
    monkeypatch.setenv("FENIX_LIVE_T0", floor.isoformat())
    settings = Settings(data_root=tmp_path / "source", data_backend="gold", gold_root=root)
    when = (score["fin"] + timedelta(days=1)).replace(tzinfo=UTC)
    before = simulate(
        settings, current.publication_id, score["id_resultado"], {"weights.dar": 12}, moment=when
    )
    assert basis_publication(current, score) == legacy["publication_id"]
    assert maintain_live(root, seconds=20, phase=0, offline=True)["status"] == (
        "BUSINESS_HISTORY_REQUIRED"
    )
    # This accepted legacy score needs an exact numerator unavailable in the six-table head.
    base = next(
        row
        for row in current.rows("calculation_bases")
        if row["base_kind"] == "mia_window_bases"
        and row["id_produccion"] == score["id_produccion"]
        and row["inicio"] == score["inicio"]
    )
    pointer, manifest = envelope(root)
    refs = {ref["name"]: ref for ref in manifest["tables"]}
    uri = refs["calculation_bases"]["uri"]
    operation = digest(["legacy-basis-only", base["base_id"]])
    table = DeltaTable(str(root / uri))
    table.delete(
        f"base_id = '{base['base_id']}'",
        commit_properties=CommitProperties(custom_metadata={"gold_operation_id": operation}),
    )
    refs["calculation_bases"] = reference(
        root, "calculation_bases", uri, DeltaTable(str(root / uri)).version(), operation
    )
    promote(
        root,
        list(refs.values()),
        environment=manifest["environment"],
        plant=manifest["plant"],
        input_id=manifest["input_publication_id"],
        operation_id=operation,
        generation=pointer["generation"] + 1,
        previous=manifest["publication_id"],
        coverage=manifest["coverage"],
        dependencies=_carried_dependencies(manifest, refs),
        contract=manifest["contract"],
    )

    reader = root / "readers" / "active.json"
    atomic_json(reader, {"publication_id": current.publication_id})
    for _ in range(24):
        state = advance(root, seconds=30, floor=floor)
        if state["status"] == "INDEPENDENT":
            break
    assert state["status"] == "INDEPENDENT"
    assert maintain_live(root, seconds=20, phase=0, offline=True)["status"] == "READER_PINNED"
    reader.unlink()
    pending = root / "operations" / "pending.json"
    atomic_json(pending, {"state": "PREPARED", "base_publication_id": current.publication_id})
    assert maintain_live(root, seconds=20, phase=0, offline=True)["status"] == "PENDING_OPERATION"
    pending.unlink()
    assert maintain_live(root, seconds=20, phase=0, offline=True)["files"] > 0
    assert not any((root / "tables" / name).exists() for name in LEGACY_TABLES)
    snap = Snapshot.open(root, scoped=True)
    assert basis_publication(snap, score) is None
    assert base["base_id"] in {row["base_id"] for row in snap.rows("calculation_bases")}
    with pytest.raises(TableNotFoundError):
        Snapshot.open(root, publication_id=legacy["publication_id"]).table("quality_scores")
    after = simulate(
        settings, snap.publication_id, score["id_resultado"], {"weights.dar": 12}, moment=when
    )
    assert {k: v for k, v in before.items() if k != "publication_id"} == {
        k: v for k, v in after.items() if k != "publication_id"
    }
    shifts = archive(settings, LruCache(1), moment=when)["shifts"]
    assert any(
        result["result_id"] == score["id_resultado"]
        for shift in shifts
        for hour in shift["hours"]
        for result in hour["results"]
    )
