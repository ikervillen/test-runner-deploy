"""Independent Gold reads confirmed publications without opening a foreign control."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pyarrow as pa
import pytest

from app.gold.common import IntegrityError
from app.gold.evidence import Evidence, registry, save


@pytest.fixture
def native(monkeypatch):
    return pytest.importorskip("ingesta_delta_lake")


@pytest.fixture
def independent(tmp_path, native):
    from ingesta_delta_lake.config import Config
    from ingesta_delta_lake.pipeline_intake import Intake
    from ingesta_delta_lake.pipeline_policy import STORES, IndependentPipelines
    from ingesta_delta_lake.pipeline_runtime import PipelineWorker

    source = tmp_path / "fenix" / "AV21"
    source.mkdir(parents=True)
    cfg = Config(
        plant="AIALA",
        input_root=source.parent.resolve(),
        sources=(("AV21", source.resolve()),),
        bronze_root=(tmp_path / "unused-bronze").resolve(),
        silver_root=(tmp_path / "unused-silver").resolve(),
        control_root=(tmp_path / "unused-control").resolve(),
        timestamp_policy="local_naive_test_v1",
        stable_wait_seconds=0.001,
    )
    template = json.loads(
        (Path(native.__file__).parents[2] / "deployment/pipelines.example.json").read_text()
    )
    for lane in ("live", "history"):
        template[lane] = {name: str((tmp_path / lane / name).resolve()) for name in STORES}
    path = tmp_path / "pipelines.json"
    path.write_text(json.dumps(template))
    plan = IndependentPipelines.load(path)
    worker = PipelineWorker(plan, "live", cfg)
    worker.prepare()
    (source / "SIP_MODELO.csv").write_text("2;MODEL;1;\n")
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        worker.cycle(intake, phases=(("SIP_MODELO",),))
    return plan, cfg


def test_independent_bridge_reads_no_active_sqlite(independent, monkeypatch):
    from app.gold.independent_inputs import export

    plan, cfg = independent
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: pytest.fail("Gold opened SQLite"))
    result = export(plan, "live", cfg)
    assert result.rows("SIP_MODELO", max_rows=10) == [
        {"id_modelo_fenix": 2, "codigo_modelo_botella": "MODEL"}
    ]
    assert result.rows("LISTA_RECH", max_rows=10) == []
    assert result.proofs(max_rows=10)["SIP_MODELO"]
    assert result.document["lane"] == "live"
    assert not plan.history.control.exists()
    assert export(plan, "live", cfg).publication_id == result.publication_id


@pytest.mark.parametrize("count", [0, 2, 3, 10, 23, 24, 25])
def test_recovery_page_resumes_after_the_last_processed_close(count):
    from app.gold.independent_inputs import _recovery_page
    from app.gold.live_hours import RECOVERY_BATCH

    candidates = [[f"position-{n:02}", "2026-11-25T09:00:00"] for n in range(count)]
    page, cursor = _recovery_page(candidates, RECOVERY_BATCH)
    assert len(page) == min(count, RECOVERY_BATCH)
    if count <= RECOVERY_BATCH:
        assert cursor is None
    else:
        assert cursor == [page[-1][1], page[-1][0]]
        remaining = [row for row in candidates if (row[1], row[0]) > tuple(cursor)]
        next_page, next_cursor = _recovery_page(remaining, RECOVERY_BATCH)
        assert page + next_page == candidates
        assert next_cursor is None
    assert _recovery_page(candidates, 12 - RECOVERY_BATCH) == ([], None)


def test_recovery_page_gives_each_position_work_before_filling_remaining_places():
    from app.gold.independent_inputs import _recovery_page

    candidates = [(f"production-{i}", f"{i:02}", "end", "cutoff") for i in range(24)]
    positions = {row[0]: max(0, i - 17) for i, row in enumerate(candidates)}
    page, cursor = _recovery_page(candidates, 7, positions)
    assert {positions[row[0]] for row in page} == set(range(7))
    assert cursor == ["00", "production-0"]
    assert len(_recovery_page(candidates, 12, positions)[0]) == 12


@pytest.mark.parametrize("rule", ["ar_attribution_rule", "mia_attribution_rule"])
def test_assignment_rule_changes_evidence_with_same_silver_pin(independent, monkeypatch, rule):
    from ingesta_delta_lake import associations

    from app.gold.independent_inputs import export

    plan, cfg = independent
    monkeypatch.setattr(associations, rule.upper(), "old-test", raising=False)
    before = export(plan, "live", cfg)
    monkeypatch.setattr(associations, rule.upper(), "new-test")
    after = export(plan, "live", cfg)
    assert after.document["source_vector"] == before.document["source_vector"]
    assert after.publication_id != before.publication_id
    assert after.document[rule] == "new-test"
    assert export(plan, "live", cfg).publication_id == after.publication_id


def test_fenix_mia_labels_use_the_cold_zone_when_codes_overlap():
    from types import SimpleNamespace

    from app.gold.catalogs import build

    bundle = {
        "schema_id": "quality-catalog-bundle-v1",
        "defect_categories": {},
        "mia_labels": {"15": "Corpo", "99": "Legacy"},
        "profiles": [],
        "model_segments": [],
        "zone_rules": {},
    }
    fenix = [
        {"codigo_defecto": 15, "codigo_zona": 0, "id_defecto_fenix": 80, "descripcion": "Pared ZC"},
        {"codigo_defecto": 15, "codigo_zona": 1, "id_defecto_fenix": 16, "descripcion": "Pared"},
    ]
    tables, _ = build(
        SimpleNamespace(rows=lambda _name: []), bundle, mia_source=("silver-v1", fenix)
    )
    assert {row["codigo"]: row["descripcion"] for row in tables["defect_catalog"]} == {
        "15": "Pared",
        "99": "",
    }


def test_retired_evidence_leaves_only_the_accredited_catalog(tmp_path, native):
    from datetime import UTC, datetime, timedelta
    from time import monotonic

    from app.gold.catalogs import MIA_DEFECT_FAMILY
    from app.gold.defect_labels import known
    from app.gold.maintenance import _LiveSweep, _sweep_evidence

    def mia(code, zone, identity, label):
        return {
            "codigo_defecto": code,
            "codigo_zona": zone,
            "id_defecto_fenix": identity,
            "descripcion": label,
        }

    root = tmp_path / "gold"
    copies = root / "evidence"
    before = save(
        copies,
        {"confirmed_at": "2026-11-25T10:00:00+00:00"},
        {
            "SIP_DEFECTO": pa.Table.from_pylist(
                [{"codigo_aviso_rechazo": 15, "id_defecto_fenix": 1, "descripcion": "Claro"}]
            ),
            MIA_DEFECT_FAMILY: pa.Table.from_pylist(
                [
                    mia(15, 0, 9, "Pared ZC"),
                    mia(15, 1, 2, "Pared"),
                    mia(16, 1, 3, "Nombre ambiguo"),
                    mia(16, 1, 4, "Nombre ambiguo"),
                ]
            ),
        },
    )
    after = save(
        copies,
        {"confirmed_at": "2026-11-26T10:00:00+00:00"},
        {
            MIA_DEFECT_FAMILY: pa.Table.from_pylist([mia(15, 1, 2, "Pared nueva")]),
        },
    )
    floor = (datetime.now(UTC) + timedelta(days=2)).timestamp()
    sweep = _LiveSweep(monotonic() + 10, floor)
    _sweep_evidence(copies, set(), sweep, label_store=root)
    assert sweep.physical > 0
    assert not list((copies / "data").glob("*.parquet"))
    assert not (copies / f"{before.publication_id}.json").exists()
    assert known(root, before.publication_id, None) == {
        ("fenix_ar", "15"): "Claro",
        ("fenix_mia", "15"): "Pared",
    }
    assert known(root, after.publication_id, None) == {("fenix_mia", "15"): "Pared nueva"}


def test_fenix_mia_dictionary_flows_from_bronze_to_gold_by_code_and_zone(request, monkeypatch):
    from datetime import datetime

    from ingesta_delta_lake.pipeline_intake import Intake
    from ingesta_delta_lake.pipeline_runtime import PipelineWorker

    from app.gold.catalogs import MIA_DEFECT_FAMILY
    from app.gold.common import read_json
    from app.gold.independent_inputs import export
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    native = request.getfixturevalue("native")
    from ingesta_delta_lake.contracts import CONTRACTS

    # The standalone Gold CI also exercises compatibility with its older native pin.
    if MIA_DEFECT_FAMILY not in CONTRACTS:
        pytest.skip(f"{native.__name__} predates the Fenix MIA catalog contract")
    monkeypatch.setenv("FENIX_LIVE_T0", "2026-11-24T10:20:00")
    plan, cfg = request.getfixturevalue("independent")
    original = export(plan, "live", cfg)
    bundle = {
        "schema_id": "quality-catalog-bundle-v1",
        "defect_categories": {},
        "mia_labels": {"15": "Corpo", "99": "Legacy"},
        "profiles": [],
        "model_segments": [],
        "zone_rules": {},
    }

    root = plan.live.gold / "published"
    config = read_json(Path(__file__).parents[3] / "config/customer_score.json")

    def publish(evidence):
        return run(
            evidence.root,
            root,
            confirmed_input=evidence,
            bundle=bundle,
            config=config,
            cutoff=datetime(2026, 11, 24, 11, 0),
            lane="live",
            current_slot_seconds=plan.policy.window_seconds,
            environment=cfg.environment,
            plant=cfg.plant,
        )

    assert publish(original)["status"] == "PUBLISHED"
    before = Snapshot.open(root, require_gold_contract=True)
    assert "defect_catalog" not in {row["name"] for row in before.manifest["tables"]}

    folder = cfg.sources[0][1]
    (folder / f"20261014_{MIA_DEFECT_FAMILY}.csv").write_text(
        "80;15;Pared ZC;Pared;0;;;0;\n16;15;Pared;Pared;0;;;1;\n",
        encoding="utf-8",
    )
    worker = PipelineWorker(plan, "live", cfg)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        worker.cycle(intake, phases=((MIA_DEFECT_FAMILY,),))
    evidence = export(plan, "live", cfg)
    assert {r["codigo_zona"] for r in evidence.rows(MIA_DEFECT_FAMILY, max_rows=10)} == {0, 1}
    assert len(evidence.proofs(max_rows=10)[MIA_DEFECT_FAMILY]) == 2
    assert publish(evidence)["status"] == "PUBLISHED"
    after = Snapshot.open(root, require_gold_contract=True)
    assert "defect_catalog" not in {row["name"] for row in after.manifest["tables"]}
    assert {
        row["codigo"]: (row["descripcion"], row["id_fenix"])
        for row in after.rows("defect_catalog")
        if row["espacio_codigo"] == "fenix_mia"
    } == {"15": ("Pared", 16)}
    assert not [r for r in before.rows("defect_catalog") if r["espacio_codigo"] == "fenix_mia"]
    assert before.rows("quality_scores") == after.rows("quality_scores")
    assert export(plan, "live", cfg).publication_id == evidence.publication_id
    assert publish(evidence)["status"] == "UNCHANGED"


def test_evidence_verifies_bytes_and_rejects_unbounded_read(tmp_path, native):
    evidence = save(tmp_path, {}, {"rows": pa.table({"a": [1, 2]})})
    with pytest.raises(IntegrityError, match="budget"):
        evidence.table("rows", max_rows=1)
    path = tmp_path / evidence.document["tables"][0]["uri"]
    path.write_bytes(b"corrupt")
    with pytest.raises(IntegrityError, match="bytes"):
        Evidence.open(tmp_path).table("rows", max_rows=2)


def test_gold_bridge_accepts_multiple_confirmed_families(independent, native):
    from ingesta_delta_lake.pipeline_intake import Intake
    from ingesta_delta_lake.pipeline_runtime import PipelineWorker

    from app.gold.independent_inputs import export

    plan, cfg = independent
    folder = cfg.sources[0][1]
    values = ["15/10/2026 12:00:00", 0, 1, 13, 15, 96, 2, 2, *([0] * 9), ""]
    (folder / "15102026_120000_LISTA_DEFECTOS.csv").write_text(";".join(map(str, values)) + ";\n")
    worker = PipelineWorker(plan, "live", cfg)
    worker.prepare()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        worker.cycle(intake, phases=(("LISTA_DEFECTOS",),))
    result = export(plan, "live", cfg)
    assert len(result.rows("LISTA_DEFECTOS", max_rows=10)) == 1
    assert len(result.rows("SIP_MODELO", max_rows=10)) == 1


def test_param_priority_incorporates_every_revision_ahead_of_the_general_cursor(
    independent, native
):
    from dataclasses import replace

    from ingesta_delta_lake.pipeline_intake import Intake
    from ingesta_delta_lake.pipeline_runtime import PipelineWorker
    from ingesta_delta_lake.sources import capture

    from app.gold.evidence import Evidence
    from app.gold.independent_inputs import auxiliary_turn

    plan, cfg = independent
    plan = replace(plan, policy=replace(plan.policy, live_batch_files=1))
    worker = PipelineWorker(plan, "live", cfg)
    worker.prepare()
    folder = cfg.sources[0][1]
    auxiliary_turn(plan, "live", encoding=cfg.encoding)
    before = Evidence.open(plan.live.gold / "checkpoint" / "auxiliary")
    general = before.document["cursor"]

    def publish(name, family, content):
        path = folder / name
        path.write_bytes(content)
        snapshot = capture(
            replace(worker.source, family=family, stable_wait_seconds=0.001),
            "AV21",
            path,
            None,
            settle=False,
        )
        with closing(
            Intake(worker.source.intake_path, lane="live", identity=worker.identity)
        ) as intake:
            intake.remember(family, snapshot)
            intake.publish_captures(plan.live.exchange, limit=8)

    publish("backlog_a.csv", "CONT_GEN", b"1;01/11/2026 06:00:00;1;0;0;0;\n")
    publish("backlog_b.csv", "CONT_GEN", b"1;01/11/2026 06:10:00;1;0;0;0;\n")
    publish(
        "01_MP9_PARAM_MODELO.csv",
        "MP9_PARAM_MODELO",
        b"1;9;01/11/2026 06:00;NULL;8;0;0;0;0;\n",
    )
    publish(
        "02_MP9_PARAM_MODELO.csv",
        "MP9_PARAM_MODELO",
        b"1;9;01/11/2026 06:00;01/11/2026 14:00;8;0;0;0;0;\n"
        b"2;10;01/11/2026 14:00;NULL;12;0;0;0;0;\n",
    )
    tables, cursor, _ = auxiliary_turn(plan, "live", encoding=cfg.encoding)
    rows = {
        (row["id"], row["id_cambio_modelo"], row["fecha_off"], row["num_secciones"])
        for row in tables["production_parameters"].to_pylist()
    }
    after = Evidence.open(plan.live.gold / "checkpoint" / "auxiliary")
    assert cursor == general + 1
    assert after.document["cursor"] == general + 1
    assert after.document["param_cursor"] > after.document["cursor"]
    assert rows == {
        (1, 9, datetime(2026, 11, 1, 14), 8),
        (2, 10, None, 12),
    }
    again, again_cursor, _ = auxiliary_turn(plan, "live", encoding=cfg.encoding)
    assert again_cursor == general + 2
    assert again["production_parameters"].to_pylist() == tables["production_parameters"].to_pylist()


def test_param_recovery_reads_the_family_index_without_walking_the_bronze_backlog(
    independent, native, monkeypatch
):
    from dataclasses import replace

    from ingesta_delta_lake.pipeline_bronze import BronzeFeed
    from ingesta_delta_lake.pipeline_intake import Intake
    from ingesta_delta_lake.pipeline_runtime import PipelineWorker
    from ingesta_delta_lake.sources import capture

    from app.gold.evidence import Evidence
    from app.gold.independent_inputs import auxiliary_turn

    plan, cfg = independent
    plan = replace(plan, policy=replace(plan.policy, live_batch_files=1))
    worker = PipelineWorker(plan, "live", cfg)
    worker.prepare()
    folder = cfg.sources[0][1]
    auxiliary_turn(plan, "live", encoding=cfg.encoding)
    before = Evidence.open(plan.live.gold / "checkpoint" / "auxiliary")
    general = before.document["cursor"]

    def publish(name, family, content):
        path = folder / name
        path.write_bytes(content)
        snapshot = capture(
            replace(worker.source, family=family, stable_wait_seconds=0.001),
            "AV21",
            path,
            None,
            settle=False,
        )
        with closing(
            Intake(worker.source.intake_path, lane="live", identity=worker.identity)
        ) as intake:
            intake.remember(family, snapshot)
            intake.publish_captures(plan.live.exchange, limit=8)

    for index in range(40):
        publish(
            f"backlog_{index:02d}.csv",
            "CONT_GEN",
            f"1;01/11/2026 06:{index:02d}:00;1;0;0;0;\n".encode(),
        )
    publish(
        "01_MP9_PARAM_MODELO.csv",
        "MP9_PARAM_MODELO",
        b"1;9;01/11/2026 06:00;NULL;8;0;0;0;0;\n",
    )
    publish(
        "02_MP9_PARAM_MODELO.csv",
        "MP9_PARAM_MODELO",
        b"1;9;01/11/2026 06:00;01/11/2026 14:00;8;0;0;0;0;\n"
        b"2;10;01/11/2026 14:00;NULL;12;0;0;0;0;\n",
    )
    seen = []
    original = BronzeFeed.captures

    def bounded(self, *, after, limit):
        seen.append(limit)
        if limit > plan.policy.live_batch_files:
            raise AssertionError("Gold walked the pending Bronze backlog")
        yield from original(self, after=after, limit=limit)

    monkeypatch.setattr(BronzeFeed, "captures", bounded)
    tables, cursor, _ = auxiliary_turn(plan, "live", encoding=cfg.encoding)
    rows = {
        (row["id"], row["id_cambio_modelo"], row["fecha_off"], row["num_secciones"])
        for row in tables["production_parameters"].to_pylist()
    }
    after = Evidence.open(plan.live.gold / "checkpoint" / "auxiliary")
    assert seen and max(seen) <= plan.policy.live_batch_files
    assert cursor == general + 1
    assert after.document["param_cursor"] > after.document["cursor"]
    assert rows == {
        (1, 9, datetime(2026, 11, 1, 14), 8),
        (2, 10, None, 12),
    }


def test_auxiliary_cursor_without_scoring_changes_does_not_export(independent, monkeypatch):
    from app.gold import independent_inputs

    plan, cfg = independent
    original = independent_inputs.export(plan, "live", cfg)
    tables, cursor, version = independent_inputs.auxiliary_turn(plan, "live", encoding=cfg.encoding)
    monkeypatch.setattr(
        independent_inputs, "auxiliary_turn", lambda *a, **k: (tables, cursor + 1, version)
    )
    assert independent_inputs.export(plan, "live", cfg).publication_id == original.publication_id

    monkeypatch.setattr(
        independent_inputs,
        "auxiliary_turn",
        lambda *a, **k: (tables, cursor + 1, (version[0], version[1], cursor + 1)),
    )
    slot_changed = independent_inputs.export(plan, "live", cfg)
    assert slot_changed.publication_id != original.publication_id
    assert (
        independent_inputs.export(plan, "live", cfg).publication_id == slot_changed.publication_id
    )

    monkeypatch.setattr(
        independent_inputs,
        "auxiliary_turn",
        lambda *a, **k: (tables, cursor + 2, (version[0], cursor + 2, cursor + 1)),
    )
    updated = independent_inputs.export(plan, "live", cfg)
    assert updated.publication_id != original.publication_id
    assert updated.document["silver_read"]["rows"] == 0
    assert "SIP_MODELO" in updated.document["silver_read"]["reused_catalogues"]
    update = independent_inputs.fragment_delta.update

    def one_family_fallback(snapshot, previous, family, *args, **kwargs):
        if family == "CONT_ZC":
            raise independent_inputs.FullReadRequired
        return update(snapshot, previous, family, *args, **kwargs)

    monkeypatch.setattr(independent_inputs.fragment_delta, "update", one_family_fallback)
    monkeypatch.setattr(
        independent_inputs,
        "auxiliary_turn",
        lambda *a, **k: (tables, cursor + 3, (version[0], cursor + 3, cursor + 1)),
    )
    revised = independent_inputs.export(plan, "live", cfg)
    stats = revised.document["silver_read"]
    assert stats["full_read_families"] == []
    assert set(stats["reconciliation"]) == {"CONT_ZC"}
    assert stats["reconciliation"]["CONT_ZC"]["examined"] == 0
    assert revised.document["silver_read"]["incremental"] is True


def test_registry_never_resolves_same_revision_by_arrival(native):
    from app.gold.common import digest

    values = [{"a": {"revision": 1}}, {"a": {"revision": 1, "actor": "other"}}]
    with pytest.raises(IntegrityError, match="revisions"):
        registry([{"registry": r, "registry_hash": digest(r)} for r in values])


def test_independent_gold_publishes_self_contained_evidence(independent, tmp_path):
    from datetime import datetime

    from app.gold.common import read_json
    from app.gold.independent_inputs import export, published_evidence
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    plan, cfg = independent
    evidence = export(plan, "live", cfg)
    root = plan.live.gold / "published"
    from .test_pipeline import bundle

    kwargs = dict(
        confirmed_input=evidence,
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        cutoff=datetime(2026, 11, 17, 16, 40),
        lane="live",
        current_slot_seconds=plan.policy.window_seconds,
        environment=cfg.environment,
        plant=cfg.plant,
    )
    result = run(evidence.root, root, **kwargs)
    assert result["status"] == "PUBLISHED"
    stored = result["write_telemetry"]["evidence"]
    assert stored.get("new_links", 0) >= 0
    assert result["write_telemetry"]["tables"]["processing_state"]["commits"] == 1
    assert published_evidence(root).publication_id == evidence.publication_id
    assert (root / "evidence" / f"{evidence.publication_id}.json").is_file()
    snapshot = Snapshot.open(root, require_gold_contract=True)
    assert snapshot.rows("productions") == []
    assert snapshot.rows("publication_scope_status") == []
    assert run(evidence.root, root, **kwargs)["status"] == "UNCHANGED"


def industrial_evidence(root, lane, *, recent, native, horizon=None, window_seconds=None):
    from copy import deepcopy
    from datetime import timedelta
    from decimal import Decimal

    from ingesta_delta_lake.contracts import CONTRACTS
    from ingesta_delta_lake.pipeline_rows import business_key, portable, review_hash

    from app.gold.evidence import attribution
    from app.gold.producer import FAMILIES, auxiliary

    from .test_pipeline import CUTOFF, START, inputs

    horizon = horizon or CUTOFF
    data = deepcopy(inputs())
    for row in data["CATALOGO_PRODUCCIONES"]:
        row["id_modelo_fenix"] = 10
    data["SIP_DEFECTO_AR"][0]["descripcion"] = "INSPECTION ZF"
    for family in ("LISTA_RECH", "LISTA_DEFECTOS"):
        for row in data[family]:
            if not recent:
                row["FECHA"] -= timedelta(minutes=10)
                row["INSPECC"] = 500
    tables, lineages = {}, {}
    for family in FAMILIES:
        schema = CONTRACTS[family].schema
        rows = []
        for original in data.get(family, []):
            row = dict(original)
            for field in schema:
                if field.name not in row:
                    row[field.name] = (
                        None
                        if field.nullable
                        else 0
                        if pa.types.is_integer(field.type)
                        else Decimal("0")
                        if pa.types.is_decimal(field.type)
                        else START
                        if pa.types.is_timestamp(field.type)
                        else ""
                    )
            rows.append(row)
        table = pa.Table.from_pylist(rows, schema=schema)
        tables[family] = table
        lineages[family] = {
            business_key(family, r): [
                {
                    "source_table": "owner-" + family,
                    "source_version": 2 if recent else 1,
                    "row_hash": review_hash(family, r),
                }
            ]
            for r in table.to_pylist()
        }
    registry, composition = {}, {}
    for n, row in enumerate(data["CATALOGO_PRODUCCIONES"]):
        identity = row["id_produccion"]
        spans = [
            portable(r) for r in data["MP9_CAMBIO_MODELO"] if r["ID"] in {n * 2 + 1, n * 2 + 2}
        ]
        composition[identity] = {"coverage": "VALID", "root": spans[0], "zf": [spans[1]]}
        for zone, kind in (("ZF", "ZF_ASSOCIATION"), ("ZC", "ZC_PRESENCE")):
            key = f"{zone}-{n}"
            registry[key] = {
                "id": key,
                "kind": kind,
                "origin": "AV23",
                "production": identity,
                "start": spans[0]["FECHA_ON"],
                "end": spans[0]["FECHA_OFF"],
                "revision": 1,
                "actor": "approved fixture",
                ("branch" if zone == "ZF" else "machine"): 1 if zone == "ZF" else 23,
            }
    document = {
        "lane": lane,
        "environment": "test",
        "plant": "AV",
        "row_budget": 100000,
        "confirmed_at": CUTOFF.isoformat(),
        "lineages": lineages,
        "rejections": {},
        "registry": registry,
        "lines": {"AV23": "AV23"},
        "association_cases": [],
        "bundle": {
            "plant": "AV",
            "topology_enabled": False,
            "line_codes": {},
            "catalog_composition": composition,
            "cases": {f: [] for f in FAMILIES},
        },
        "coverage": [
            {
                "source": f,
                "origin": "AV23",
                "estado": "READY",
                "covered_from": START.isoformat(),
                "covered_until": horizon.isoformat(),
                "live_until": horizon.isoformat(),
            }
            for f in FAMILIES
        ],
    }
    tables.update(attribution(document, tables))
    tables.update(
        auxiliary(
            root,
            (),
            captures=(),
            initial={
                "production_parameters": data["production_parameters"],
                "gobs_dictionary": data["gobs_dictionary"],
                "machine_gobs": data["machine_gobs"],
            },
        )
    )
    return save(root, document, tables, window_seconds=window_seconds)


def test_cross_boundary_facts_recalculate_the_same_as_one_complete_input(tmp_path, native):
    from app.gold.common import read_json
    from app.gold.evidence import combine
    from app.gold.pipeline import build

    from .test_pipeline import CUTOFF, bundle

    live = industrial_evidence(tmp_path / "live", "live", recent=True, native=native)
    history = industrial_evidence(tmp_path / "history", "history", recent=False, native=native)
    source = combine(live, history, max_rows=100000)
    assert len(source.rows("LISTA_RECH")) == 8
    assert len(source.rows("SIP_MODELO")) == 1
    scratch = tmp_path / "gold" / "checkpoint" / "facts-work"
    tables, _ = build(
        source,
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        cutoff=CUTOFF,
        calculation_time=CUTOFF,
        spill_root=scratch,
        spill_db_bytes=32 * 1024**2,
    )
    try:
        assert tables.store.path.parent.parent == scratch
        exposures = [r for r in tables["mia_window_exposures"] if r["tipo_ventana"] == "PRODUCTION"]
        assert len(exposures) == 4
        assert {r["inspeccionadas"] for r in exposures} == {1500}
        assert len(tables["mia_inspections"]) == 8
        # 40 + 40 rejections over 500 + 1000 inspected: amounts are combined before division.
        amounts = [
            r
            for r in tables["mia_window_bases"]
            if r["tipo_ventana"] == "PRODUCTION" and r["id_produccion"] == "production-3"
        ]
        assert sum(r["rechazos"] for r in amounts) == 80
    finally:
        tables.close()


def test_gold_context_uses_the_confirmed_historical_mp9_closure(tmp_path, native):
    from ingesta_delta_lake.mp9 import key
    from ingesta_delta_lake.pipeline_rows import portable

    from app.gold.context import catalog_mp9

    evidence = industrial_evidence(tmp_path, "live", recent=True, native=native)
    rows = evidence.rows("MP9_CAMBIO_MODELO")
    old = next(r for r in rows if r["STATUS"] == 2 and r["FECHA_OFF"] is not None)
    opened = [{**r, "FECHA_OFF": None} if r == old else r for r in rows]
    accepted = {key(row): portable(row) for row in rows}
    bundle = {
        **evidence.document["bundle"],
        "catalog_composition": {
            identity: {
                **entry,
                "root": accepted[key(entry["root"])],
                "zf": [accepted[key(row)] for row in entry["zf"]],
            }
            for identity, entry in evidence.document["bundle"]["catalog_composition"].items()
        },
        "historical_mp9_closures": [{"publication_id": "history"}],
    }
    assert catalog_mp9(opened, bundle) == portable(rows)


def test_combined_gold_never_counts_a_capture_twice(tmp_path, native):
    from app.gold.evidence import combine

    first = industrial_evidence(tmp_path / "live", "live", recent=True, native=native)
    again = industrial_evidence(tmp_path / "history", "history", recent=True, native=native)
    combined = combine(first, again, max_rows=100000)
    assert len(combined.rows("LISTA_RECH")) == 4
    with pytest.raises(IntegrityError, match="budget"):
        combine(first, again, max_rows=1)


def test_combined_query_pins_both_publications_and_recalculates(tmp_path, native):
    from app.config import Settings
    from app.gold.combined_query import CombinedQuery
    from app.gold.common import read_json
    from app.gold.pipeline import run
    from app.gold.service import GoldService

    from .test_pipeline import CUTOFF, bundle

    roots = {}
    for lane, recent in (("live", True), ("history", False)):
        source = industrial_evidence(tmp_path / lane / "inputs", lane, recent=recent, native=native)
        roots[lane] = tmp_path / lane / "published"
        result = run(
            source.root,
            roots[lane],
            confirmed_input=source,
            bundle=bundle(),
            config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
            cutoff=CUTOFF,
            environment="test",
            plant="AV",
        )
        assert result["status"] == "PUBLISHED"
    query = CombinedQuery(roots["live"], roots["history"], max_rows=100000, total_rows=100000)
    # A later broken pointer cannot mix versions into the already pinned query.
    (roots["history"] / "current.json").write_text("corrupt")
    exposures = query.rows("mia_window_exposures")
    assert {r["inspeccionadas"] for r in exposures if r["tipo_ventana"] == "PRODUCTION"} == {1500}
    assert len(query.rows("mia_inspections")) == 8
    assert query.fork(None) is query
    settings = Settings(
        data_root=roots["live"],
        data_backend="gold",
        gold_root=roots["live"],
        gold_history_root=roots["history"],
        gold_history_enabled=False,
    )
    direct = GoldService(settings).query()
    assert not isinstance(direct, CombinedQuery)
    assert direct.snapshot.publication_id == query.live.snapshot.publication_id


def test_live_gold_keeps_facts_until_historical_gold_confirms_them(independent, native):
    from app.gold.common import read_json
    from app.gold.independent_inputs import OPERATIONS, retain_live
    from app.gold.pipeline import run

    from .test_pipeline import CUTOFF, bundle

    plan, _cfg = independent
    previous = industrial_evidence(plan.live.gold / "inputs", "live", recent=True, native=native)
    empty = {f: previous.table(f, max_rows=100000).slice(0, 0) for f in OPERATIONS}
    document = {"lineages": {}, "rejections": {f: [] for f in OPERATIONS}}
    retain_live(plan, empty, document)
    assert empty["LISTA_RECH"].num_rows == 4
    assert not plan.history.gold.exists()
    copy = industrial_evidence(plan.history.gold / "inputs", "history", recent=True, native=native)
    run(
        copy.root,
        plan.history.gold / "published",
        confirmed_input=copy,
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
    )
    empty = {f: previous.table(f, max_rows=100000).slice(0, 0) for f in OPERATIONS}
    document = {"lineages": {}, "rejections": {f: [] for f in OPERATIONS}}
    retain_live(plan, empty, document)
    assert all(t.num_rows == 0 for t in empty.values())


def revised_evidence(source, root, family, mutate):
    from ingesta_delta_lake.pipeline_rows import business_key, review_hash

    tables = {
        r["name"]: source.table(r["name"], max_rows=100000)
        for r in source.document["tables"]
        if r["name"] != "__lineage"
    }
    rows = tables[family].to_pylist()
    mutate(rows)
    tables[family] = pa.Table.from_pylist(rows, schema=tables[family].schema)
    proofs = source.proofs(max_rows=100000)
    proofs[family] = {
        business_key(family, row): [
            {
                "source_table": "owner-" + family,
                "source_version": 3,
                "row_hash": review_hash(family, row),
            }
        ]
        for row in rows
    }
    return save(root, {**source.document, "lineages": proofs}, tables)


def test_cross_store_contract_conflicts_are_not_hidden(tmp_path, native):
    from app.gold.evidence import combine

    history = industrial_evidence(tmp_path / "history", "history", recent=True, native=native)
    live = revised_evidence(
        history, tmp_path / "live", "SIP_MODELO", lambda rows: rows[0].update(id_modelo_fenix=20)
    )
    with pytest.raises(IntegrityError, match="CROSS_LANE_CONTRACT_CONFLICT"):
        combine(live, history, max_rows=100000)


def test_mia_rekey_requires_verified_exclusion_of_the_old_group(tmp_path, native):
    from ingesta_delta_lake.pipeline_rows import review_hash

    from app.gold.evidence import combine

    history = industrial_evidence(tmp_path / "history", "history", recent=True, native=native)
    live = revised_evidence(
        history, tmp_path / "live", "LISTA_RECH", lambda rows: rows[0].update(INSPECC=500)
    )
    with pytest.raises(IntegrityError, match="CROSS_LANE_CONTRACT_CONFLICT"):
        combine(live, history, max_rows=100000)
    before = history.table("LISTA_RECH", max_rows=100000).to_pylist()[0]
    live.document["rejections"] = {"LISTA_RECH": [review_hash("LISTA_RECH", before)]}
    accepted = combine(live, history, max_rows=100000)
    assert len(accepted.rows("LISTA_RECH")) == 4


def test_coverage_merges_adjacent_periods_without_inventing_gap_coverage():
    from app.gold.evidence import combined_coverage

    def interval(start, end):
        return {
            "source": "LISTA_RECH",
            "origin": "AV23",
            "estado": "READY",
            "covered_from": start,
            "covered_until": end,
        }

    first = interval("2026-11-17T10:00:00", "2026-11-17T11:00:00")
    second = interval("2026-11-17T11:00:00", "2026-11-17T12:00:00")
    values = combined_coverage([first, second])
    assert len(values) == 1 and values[0]["covered_until"] == second["covered_until"]
    assert values[0]["covered_from"] == first["covered_from"]
    second["covered_from"] = "2026-11-17T11:10:00"
    assert len(combined_coverage([first, second])) == 2
    blocked = {
        "source": "LISTA_RECH",
        "origin": "AV23",
        "estado": "WAITING_DEPENDENCY",
        "reason_code": "MANUAL_REVIEW",
    }
    assert blocked in combined_coverage([first, blocked])


def test_independent_gold_worker_has_a_private_identity_and_durable_failure_status(
    independent, monkeypatch
):
    from app.gold.common import read_json
    from app.gold.independent_runtime import Worker

    plan, cfg = independent
    # This fixture already created bridge inputs. Use the still-empty historical Gold store.
    worker = Worker(plan, "history", cfg, score={}, catalogs={})
    identity = worker.prepare()
    assert worker.prepare() == identity
    monkeypatch.setattr(worker, "cycle", lambda: (_ for _ in ()).throw(ValueError("input pending")))
    with pytest.raises(IntegrityError, match="input pending"):
        worker.run(once=True)
    health = read_json(plan.history.gold / "checkpoint/health.json")
    assert health["status"] == "FAILED" and health["lane"] == "history"
    assert worker.historical_reference() is None


def test_gold_health_observes_its_owner_lock_without_waiting_on_history(independent):
    import portalocker

    from app.gold.independent_runtime import Worker

    plan, cfg = independent
    worker = Worker(plan, "live", cfg, score={}, catalogs={})
    worker.prepare()
    with pytest.raises(IntegrityError, match="not running"):
        worker.health()
    with portalocker.Lock(worker.root / "checkpoint/worker.lock", timeout=0):
        assert worker.health() == {"status": "STARTING", "lane": "live"}


def test_retrying_failed_gold_keeps_its_heartbeat_unhealthy(independent, tmp_path, monkeypatch):
    from app.gold.common import read_json
    from app.gold.independent_runtime import Worker

    plan, cfg = independent
    worker = Worker(plan, "history", cfg, score={}, catalogs={})
    marker = tmp_path / "heartbeat"
    monkeypatch.setenv("FENIX_GOLD_HEARTBEAT", str(marker))
    monkeypatch.setattr(worker.stop, "wait", lambda _: None)
    states = []

    def cycle():
        _, stamp, state = marker.read_text(encoding="ascii").split()
        states.append(state)
        if len(states) == 2:
            assert int(stamp) > 0
            raise IndexError("list index out of range")
        if len(states) == 3:
            failed = read_json(worker.root / "checkpoint" / "health.json")
            assert "Traceback (most recent call last):" in failed["traceback"]
            assert "IndexError: list index out of range" in failed["traceback"]
            assert int(stamp) == 0
            worker.stop.set()
        return {"status": "PUBLISHED", "publication_id": "test-publication"}

    monkeypatch.setattr(worker, "cycle", cycle)
    worker.run()
    assert states == ["STARTING", "WORKING", "FAILED"]
    assert marker.read_text(encoding="ascii").split()[-1] == "READY"


def test_worker_spill_is_on_its_own_volume_and_recovers_only_abandoned_work(
    independent, monkeypatch
):
    from app.gold.independent_runtime import Worker

    plan, cfg = independent
    worker = Worker(plan, "live", cfg, score={}, catalogs={})
    worker.prepare()
    abandoned = worker.spill_root / "gold-facts-abandoned"
    abandoned.mkdir(parents=True)
    (abandoned / "facts.sqlite").touch()
    kept = worker.spill_root / "other"
    kept.mkdir()
    history = plan.history.gold / "checkpoint" / "facts-work" / "gold-facts-history"
    history.mkdir(parents=True)

    def check_paths():
        assert not abandoned.exists()
        assert kept.exists() and history.exists()
        return {"status": "UNCHANGED"}

    monkeypatch.setattr(worker, "cycle", check_paths)
    worker.run(once=True)


@pytest.mark.parametrize("phase", ["commit:processing_state", "promoted", "legacy"])
def test_worker_recovers_original_input_before_exporting_new_silver(
    tmp_path, native, monkeypatch, phase
):
    from datetime import timedelta
    from time import monotonic
    from types import SimpleNamespace

    from app.gold import independent_runtime as runtime
    from app.gold.common import atomic_json, read_json
    from app.gold.independent_inputs import cutoff
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    from .test_pipeline import CUTOFF, bundle

    latest = CUTOFF - timedelta(hours=1)
    root = tmp_path / "gold"
    output = root / "published"
    old = industrial_evidence(root / "inputs", "live", recent=False, native=native)
    new = industrial_evidence(root / "inputs", "live", recent=True, native=native, horizon=latest)
    config = read_json(Path(__file__).parents[3] / "config/customer_score.json")
    catalogs = bundle()

    def interrupt(point):
        if point == ("commit:processing_state" if phase == "legacy" else phase):
            raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        run(
            old.root,
            output,
            confirmed_input=old,
            bundle=catalogs,
            config=config,
            cutoff=cutoff(old),
            environment="test",
            plant="AV",
            failpoint=interrupt,
        )
    journal = next((output / "operations").glob("*.json"))
    pending = read_json(journal)["operation_id"]
    if phase == "legacy":
        path = next((output / "runs").glob("*.json"))
        state = read_json(path)
        for key in ("operation_id", "cutoff", "base_publication_id", "reference_publication_id"):
            del state[key]
        atomic_json(path, state)

    plan = SimpleNamespace(
        lane=lambda _: SimpleNamespace(gold=root),
        policy=SimpleNamespace(read_max_rows=100000, window_seconds=600, timezone="Europe/Madrid"),
    )
    source = SimpleNamespace(environment="test", plant="AV")
    worker = runtime.Worker(plan, "live", source, score=config, catalogs=catalogs)
    monkeypatch.setattr(worker, "historical_reference", lambda: None)

    def next_input(*args, **kwargs):
        assert read_json(journal)["state"] == "ACKNOWLEDGED"
        original = Snapshot.open(output)
        assert original.publication_id == pending
        assert original.table("processing_state").version() == 0
        return new

    monkeypatch.setattr(runtime, "export", next_input)
    started = monotonic()
    result = worker.cycle()
    assert monotonic() - started < 600
    assert result["recovered_publication_id"] == pending
    current = Snapshot.open(output)
    assert current.manifest["input_publication_id"] == new.publication_id
    assert result["incremental"]["chunk_productions"] == ["production-3"]
    assert any(row["id_produccion"] == "production-3" for row in current.rows("quality_scores"))
    assert not {"mia_inspections", "mia_rejections", "zc_observations"} & {
        row["name"] for row in current.manifest["tables"]
    }
    for family in ("LISTA_RECH", "LISTA_DEFECTOS"):
        assert any(row["FECHA"] == latest for row in new.rows(family))
    assert any(row["FECHA"] == latest for row in new.rows("CONT_ZC"))


def test_gold_live_publishes_first_mia_reference_and_score_in_delta(tmp_path, native, monkeypatch):
    from datetime import timedelta

    from app.gold.common import read_json
    from app.gold.mia_statistics import LIVE_SAMPLE
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    from .test_pipeline import CUTOFF, bundle

    monkeypatch.setattr("app.gold.pipeline.utc_now", lambda: "2026-11-20T12:00:00+00:00")
    target = CUTOFF - timedelta(hours=1)
    evidence = industrial_evidence(
        tmp_path / "inputs", "live", recent=True, native=native, horizon=target, window_seconds=600
    )
    output = tmp_path / "published"
    options = dict(
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        cutoff=target,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    result = run(evidence.root, output, confirmed_input=evidence, **options)
    assert result["status"] == "PUBLISHED"
    assert result["write_telemetry"]["validation_ms"] >= 0
    timings = result["incremental"]["score_timing"]
    assert result["incremental"]["stage_seconds"]["reference_samples"] >= 0
    assert timings["productions"] > 0
    assert timings["worker_calls"]["sqlite_load"] == timings["productions"]
    for stage in ("mia_bases", "ar_bases", "zc_bases", "calculate"):
        assert timings["worker_calls"][stage] > 0
        assert timings["worker_seconds"][stage] >= 0
    assert timings["slow_productions"][0]["windows"][0]["cutoff"] == target.isoformat()
    published = Snapshot.open(output, require_gold_contract=True)
    samples = {
        r["reference_id"]
        for r in published.rows("mia_reference_sets")
        if r["reference_rule_id"] == LIVE_SAMPLE
    }
    values = [r for r in published.rows("mia_reference_values") if r["reference_id"] in samples]
    assert values and all(r["muestras"] == 1 and r["sigma_percent"] == 0 for r in values)
    scores = [r for r in published.rows("quality_scores") if r["corte"] == target]
    assert scores
    parts = published.rows("quality_score_components")
    assert {
        r["score"]
        for r in parts
        if r["componente"] == "MIA" and r["id_resultado"] in {s["id_resultado"] for s in scores}
    } == {0.0}

    batches = Evidence.batches

    def baseline_batches(self, name, *, window=None, **kwargs):
        return batches(self, name, **kwargs)

    monkeypatch.setattr(Evidence, "batches", baseline_batches)
    baseline_root = tmp_path / "baseline"
    baseline = run(
        evidence.root, baseline_root, confirmed_input=Evidence.open(evidence.root), **options
    )
    assert baseline["status"] == "PUBLISHED"
    reference = Snapshot.open(baseline_root, require_gold_contract=True)
    from app.gold.common import canonical

    def values(snapshot, name):
        return sorted(
            canonical({k: v for k, v in row.items() if k != "fecha_calculo"})
            for row in snapshot.rows(name)
        )

    for name in ("quality_scores", "quality_score_components", "publication_scope_status"):
        assert values(published, name) == values(reference, name)


def test_live_publishes_zc_even_when_production_has_no_common_silver_cut(tmp_path, native):
    from datetime import timedelta

    from app.gold.common import read_json
    from app.gold.mia_statistics import LIVE_SAMPLE
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    from .test_pipeline import CUTOFF, bundle

    target = CUTOFF - timedelta(hours=1)
    evidence = industrial_evidence(
        tmp_path / "inputs", "live", recent=True, native=native, horizon=target, window_seconds=600
    )
    coverage = [
        dict(row, estado="WAITING_INPUT", reason_code="PENDING_SILVER_DELIVERY")
        for row in evidence.manifest["coverage"]
    ]
    evidence = save(
        evidence.root,
        dict(evidence.document, coverage=coverage),
        {
            ref["name"]: evidence.table(ref["name"], max_rows=100000)
            for ref in evidence.manifest["tables"]
        },
        window_seconds=600,
        reuse=evidence,
    )
    output = tmp_path / "published"
    result = run(
        evidence.root,
        output,
        confirmed_input=evidence,
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        cutoff=target,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    assert result["status"] == "PUBLISHED"
    published = Snapshot.open(output)
    scores = {
        row["id_resultado"]
        for row in published.rows("quality_scores")
        if row["corte"] == target and row["estado_interpretacion"] == "partial"
    }
    assert scores
    assert any(
        row["id_resultado"] in scores and row["componente"] == "ZC"
        for row in published.rows("quality_score_components")
    )
    assert all(
        row["reference_rule_id"] != LIVE_SAMPLE for row in published.rows("mia_reference_sets")
    )


def test_historical_gold_publishes_model_and_segment_statistics(tmp_path, native):
    from app.gold.common import read_json
    from app.gold.mia_statistics import HISTORICAL
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    from .test_pipeline import CUTOFF, bundle

    evidence = industrial_evidence(tmp_path / "inputs", "history", recent=True, native=native)
    output = tmp_path / "published"
    result = run(
        evidence.root,
        output,
        confirmed_input=evidence,
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
        mia_reference_mode="history",
    )
    assert result["status"] == "PUBLISHED"
    published = Snapshot.open(output, require_gold_contract=True)
    groups = [
        r for r in published.rows("mia_reference_sets") if r["reference_rule_id"] == HISTORICAL
    ]
    assert {r["nivel"] for r in groups} == {"MODEL", "SEGMENT"}
    refs = {r["reference_id"] for r in groups}
    values = [r for r in published.rows("mia_reference_values") if r["reference_id"] in refs]
    assert values and all(r["muestras"] == 4 and r["estado"] == "READY" for r in values)

    from datetime import timedelta

    target = CUTOFF - timedelta(hours=1)
    live_evidence = industrial_evidence(
        tmp_path / "live-inputs",
        "live",
        recent=True,
        native=native,
        horizon=target,
    )
    live_root = tmp_path / "live-gold"
    live_result = run(
        live_evidence.root,
        live_root,
        confirmed_input=live_evidence,
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        cutoff=target,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
        reference_snapshot=published,
    )
    assert live_result["status"] == "PUBLISHED"
    details = Snapshot.open(live_root).rows("mia_score_details")
    assert details and {r["muestras"] for r in details} == {4}


def test_live_shared_history_matches_previous_route_with_same_pinned_cut(
    tmp_path, native, monkeypatch
):
    from copy import deepcopy
    from datetime import timedelta
    from shutil import copytree

    from app.gold import pipeline
    from app.gold.common import canonical, read_json
    from app.gold.publications import Snapshot

    from .test_pipeline import CUTOFF, bundle

    monkeypatch.setattr(pipeline, "utc_now", lambda: "2026-11-20T12:00:00+00:00")
    target = CUTOFF - timedelta(hours=1)
    evidence = industrial_evidence(
        tmp_path / "inputs", "live", recent=True, native=native, horizon=target, window_seconds=600
    )
    config = read_json(Path(__file__).parents[3] / "config/customer_score.json")
    options = dict(
        confirmed_input=evidence,
        bundle=bundle(),
        cutoff=target,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    baseline = tmp_path / "baseline"
    alternate = tmp_path / "candidate"
    initial = pipeline.run(evidence.root, baseline, config=config, **options)
    assert initial["status"] == "PUBLISHED"
    copytree(baseline, alternate)
    scoring = deepcopy(config)
    scoring["weights"]["zc"] += 1

    def force_budget_fallback(*args, **kwargs):
        raise pipeline._SharedHistoryBudget

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_shared_history", force_budget_fallback)
        old = pipeline.run(evidence.root, baseline, config=scoring, **options)
    new = pipeline.run(evidence.root, alternate, config=scoring, **options)
    assert old["status"] == new["status"] == "PUBLISHED"
    before = old["incremental"]["score_timing"]
    after = new["incremental"]["score_timing"]
    assert before["history_shared_budget_fallback"]
    assert not after["history_shared_budget_fallback"]
    assert "quality_scores" in before["history_table_calls"]
    assert "quality_scores" not in after["history_table_calls"]
    assert after["history_table_calls"]["mia_window_exposures"] == 1

    left, right = Snapshot.open(baseline), Snapshot.open(alternate)
    assert left.rows("quality_scores")
    assert left.publication_id == right.publication_id
    for ref in left.manifest["tables"]:
        name = ref["name"]
        assert sorted(map(canonical, left.rows(name))) == sorted(map(canonical, right.rows(name)))
    assert (
        pipeline.run(evidence.root, alternate, config=scoring, **options)["status"] == "UNCHANGED"
    )


def test_fragment_cdf_gold_matches_reference_for_same_silver_cut(tmp_path, native, monkeypatch):
    from datetime import timedelta
    from time import perf_counter

    from deltalake import DeltaTable, write_deltalake
    from ingesta_delta_lake.contracts import CONTRACTS
    from ingesta_delta_lake.pipeline_rows import business_key, review_hash

    from app.gold import fragment_delta
    from app.gold.common import canonical, read_json
    from app.gold.evidence import attribution
    from app.gold.lanes import hour_holding
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot
    from app.gold.silver_incremental import materialize

    from .test_pipeline import CUTOFF, bundle

    monkeypatch.setattr("app.gold.pipeline.utc_now", lambda: "2026-11-20T12:00:00+00:00")
    family = "LISTA_RECH"
    target = CUTOFF - timedelta(hours=1)
    schema = CONTRACTS[family].schema
    initial = industrial_evidence(
        tmp_path / "initial", "live", recent=True, native=native, horizon=target, window_seconds=600
    )
    tables = {
        r["name"]: initial.table(r["name"], max_rows=100000)
        for r in initial.document["tables"]
        if r["name"] != "__lineage"
    }
    rech = tables[family].to_pylist()
    earlier = [
        {**rech[0], "FECHA": target - timedelta(days=2, minutes=n * 10), "CAVIDAD": f"old-{n}"}
        for n in range(240)
    ]
    tables[family] = pa.Table.from_pylist([*rech, *earlier], schema=schema)
    silver_root = tmp_path / "silver-delta"
    write_deltalake(
        silver_root, tables[family], configuration={"delta.enableChangeDataFeed": "true"}
    )
    delta = DeltaTable(str(silver_root))
    table_id = delta.metadata().id

    def ref(version):
        return {"table_id": table_id, "version": version, "rejected_hashes": []}

    original_proofs = initial.proofs(max_rows=100000)
    original_proofs[family] = {
        business_key(family, row): [
            {"source_table": table_id, "source_version": 0, "row_hash": review_hash(family, row)}
        ]
        for row in [*rech, *earlier]
    }
    input_root = tmp_path / "input"
    doc = {
        **initial.document,
        "fragment_lineage": 600,
        "silver_refs": {family: ref(0)},
        "lineages": original_proofs,
    }
    save(input_root, doc, tables, window_seconds=600)
    delta.update(
        predicate=f"CAVIDAD = '{rech[0]['CAVIDAD']}'",
        updates={"RECH": "RECH + 1"},
    )
    previous = Evidence.open(input_root)
    native_snapshot = type("Source", (), {"table": lambda self, _: delta})()
    native_snapshot.manifest = {"publication_id": "scope-proof", "tables": {family: ref(1)}}
    started = perf_counter()
    reference_rows, proofs, n = materialize(
        native_snapshot, previous, original_proofs, family, ref(1), schema.names, budget=1000
    )
    baseline_s = perf_counter() - started
    baseline_reads = dict(previous.read_stats)
    previous = Evidence.open(input_root)
    budget = 64
    assert len(reference_rows) > budget
    with pytest.raises(IntegrityError, match="row budget"):
        previous.rows(family, max_rows=budget)
    started = perf_counter()
    fact, lineage, n2 = fragment_delta.update(
        native_snapshot, previous, family, ref(1), schema, budget=budget, seconds=600
    )
    assert fact["rows"] > budget
    assert sum(c["rows_decoded"] for c in previous.read_stats.values()) + n2 < budget
    candidate_s = perf_counter() - started
    print("EXPORT_AB", baseline_s, candidate_s, baseline_reads, dict(previous.read_stats))
    assert n == n2 > 0
    window = (hour_holding(target)[0], target)
    patched = Evidence(input_root, previous.publication_id, {"tables": [fact]})
    candidate_tables = {
        **tables,
        family: pa.Table.from_batches(
            patched.batches(family, max_rows=1000, window=window), schema=schema
        ),
    }
    reference_tables = {**tables, family: pa.Table.from_pylist(reference_rows, schema=schema)}
    decisions = attribution(doc, candidate_tables, window=window)
    baseline_decisions = attribution(doc, reference_tables, window=window)
    assert {k: t.to_pylist() for k, t in decisions.items()} == {
        k: t.to_pylist() for k, t in baseline_decisions.items()
    }
    candidate_tables.update(decisions)
    reference_tables.update(baseline_decisions)
    del candidate_tables[family]
    published_doc = {**doc, "silver_refs": {family: ref(1)}}
    current = save(
        input_root,
        {**published_doc, "lineages": {k: p for k, p in original_proofs.items() if k != family}},
        candidate_tables,
        window_seconds=600,
        fact_refs=[fact],
        lineage_refs=lineage,
    )
    baseline = save(
        input_root,
        {**published_doc, "lineages": {**original_proofs, family: proofs}},
        reference_tables,
        window_seconds=600,
    )
    assert current.proofs(max_rows=100000) == baseline.proofs(max_rows=100000)
    assert current.rows(family, max_rows=1000) == baseline.rows(family, max_rows=1000)
    assert current.publication_id == baseline.publication_id
    wire = next(r for r in current.wire_document["tables"] if r["name"] == family)
    assert "parts" not in wire and "parts_pages" not in wire
    assert wire["parts_root"]["rows"] == wire["rows"]
    options = dict(
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        cutoff=target,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )

    def output(evidence, root):
        result = run(evidence.root, root, confirmed_input=evidence, **options)
        assert result["status"] == "PUBLISHED"
        return Snapshot.open(root, require_gold_contract=True)

    left = output(baseline, tmp_path / "baseline")
    right = output(current, tmp_path / "candidate")
    assert len(left.manifest["tables"]) == len(right.manifest["tables"]) == 6
    assert left.rows("quality_scores")
    for ref_row in left.manifest["tables"]:
        name = ref_row["name"]
        assert sorted(map(canonical, left.rows(name))) == sorted(map(canonical, right.rows(name)))

    from app.gold import scoped_reconciliation

    rebuilt, rebuilt_lineage, metrics = scoped_reconciliation.run(
        tmp_path / "reconcile",
        previous,
        native_snapshot,
        family,
        schema,
        origins=tuple({r["origen_fenix"] for r in reference_rows}),
        seconds=600,
        budget=64,
        batch_size=8,
    )
    recovered = save(
        input_root,
        {**published_doc, "lineages": {k: p for k, p in original_proofs.items() if k != family}},
        candidate_tables,
        window_seconds=600,
        fact_refs=[rebuilt],
        lineage_refs=rebuilt_lineage,
    )
    assert metrics["peak_rows"] <= 64 < rebuilt["rows"]
    assert recovered.proofs(max_rows=100000) == baseline.proofs(max_rows=100000)
    reconciled = output(recovered, tmp_path / "reconciled")
    assert len(reconciled.manifest["tables"]) == 6
    for ref_row in left.manifest["tables"]:
        name = ref_row["name"]
        expected, observed = left.rows(name), reconciled.rows(name)
        if name == "quality_scores":
            for row in (*expected, *observed):
                row.pop("basis_publication_id", None)
        assert sorted(map(canonical, expected)) == sorted(map(canonical, observed))


def test_live_export_can_carry_more_logical_rows_than_its_work_budget(
    independent, native, monkeypatch
):
    from dataclasses import replace
    from datetime import datetime, timedelta
    from time import perf_counter

    from ingesta_delta_lake.pipeline_publications import publish_family
    from ingesta_delta_lake.pipeline_runtime import PipelineWorker
    from ingesta_delta_lake.service import run

    from app.gold.independent_inputs import export

    plan, cfg = independent
    worker = PipelineWorker(plan, "live", cfg)
    source = cfg.sources[0][1] / "CONT_ZC.csv"
    owner = replace(worker.source, family="CONT_ZC", intake_path=None)

    def inputs(stamps):
        return "".join(
            f"21;{stamp:%d/%m/%Y %H:%M:%S};100;100;100;100;0;180;0;100;100;0;0;80.00;80.00;0;1;\n"
            for stamp in stamps
        )

    def publish():
        result = run(owner)
        assert result["status"] == "APPLIED"
        publish_family(
            owner, worker.storage, lane="live", identity=worker.identity, family=owner.family
        )

    start = datetime(2026, 11, 14, 8)
    source.write_text(inputs(start + timedelta(minutes=10 * i) for i in range(300)))
    publish()
    previous = export(plan, "live", cfg)
    assert previous.document["silver_read"]["full_read_families"]
    # Exercise actual legacy on-disk evidence, including source-version lineage partitions.
    from app.gold.evidence import save

    tables = {
        r["name"]: previous.table(r["name"], max_rows=1000)
        for r in previous.document["tables"]
        if r["name"] != "__lineage"
    }
    metadata = {
        k: v for k, v in previous.document.items() if k not in ("tables", "fragment_lineage")
    }
    metadata["lineages"] = previous.proofs(max_rows=1000)
    legacy = save(previous.root, metadata, tables, window_seconds=600)

    source.write_text(inputs([start + timedelta(minutes=3000)]))
    publish()
    small = replace(plan, policy=replace(plan.policy, read_max_rows=128))
    began = perf_counter()
    updated = export(small, "live", cfg)
    print("LEGACY_BUDGET_EXPORT_SECONDS", perf_counter() - began, updated.document["silver_read"])
    probe = updated.document["silver_read"]
    assert probe["logical_rows"] > small.policy.read_max_rows
    assert probe["materialized_rows"] < small.policy.read_max_rows
    assert probe["lineage_bootstrap"] and "CONT_ZC" in probe["fragment_incremental_families"]
    assert updated.table("CONT_ZC", max_rows=1000).num_rows == 301
    assert len(updated.proofs(max_rows=1000)["CONT_ZC"]) == 301
    assert (
        Evidence.open(legacy.root, legacy.publication_id).table("CONT_ZC", max_rows=1000).num_rows
        == 300
    )
    assert export(small, "live", cfg).publication_id == updated.publication_id

    from app.gold import fragment_delta
    from app.gold.silver_incremental import FullReadRequired

    actual_update = fragment_delta.update

    def missing_cdf(snapshot, previous, family, *args, **kwargs):
        if family == "CONT_ZC":
            raise FullReadRequired
        return actual_update(snapshot, previous, family, *args, **kwargs)

    source.write_text(inputs([start + timedelta(minutes=3010)]))
    publish()
    monkeypatch.setattr(fragment_delta, "update", missing_cdf)
    recovered = export(small, "live", cfg)
    assert recovered.table("CONT_ZC", max_rows=1000).num_rows == 302
    stats = recovered.document["silver_read"]
    assert stats["reconciliation"]["CONT_ZC"]["peak_rows"] <= small.policy.read_max_rows
    assert stats["full_read_families"] == []
    assert len(recovered.proofs(max_rows=1000)["CONT_ZC"]) == 302
    assert export(small, "live", cfg).publication_id == recovered.publication_id


@pytest.mark.parametrize(
    ("delay_hours", "gap_family"), [(0, "CONT_ZC"), (9, "CONT_ZC"), (9, "LISTA_DEFECTOS")]
)
def test_late_coverage_publishes_previous_closed_hour_in_real_delta(
    tmp_path, native, monkeypatch, delay_hours, gap_family
):
    from datetime import UTC, timedelta
    from types import SimpleNamespace

    from app.gold.common import read_json
    from app.gold.live_hours import recover_closures, retry_closures
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot
    from app.gold.scoring import has_official_total

    from .test_pipeline import CUTOFF, bundle

    closing = CUTOFF - timedelta(hours=1)
    later = closing + timedelta(hours=delay_hours, minutes=10)
    source = industrial_evidence(
        tmp_path / "source",
        "live",
        recent=True,
        native=native,
        horizon=later,
        window_seconds=600,
    )
    metadata = {k: v for k, v in source.document.items() if k not in {"tables", "schema_id"}}
    tables = {
        r["name"]: source.table(r["name"], max_rows=100000) for r in source.document["tables"]
    }
    coverage = metadata["coverage"]
    late = [
        {**r, "covered_until": (closing - timedelta(minutes=10)).isoformat()}
        if r["source"] == gap_family
        else r
        for r in coverage
    ]
    initial = save(source.root, {**metadata, "coverage": late}, tables, window_seconds=600)
    published = tmp_path / "output"
    options = dict(
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    assert (
        run(initial.root, published, confirmed_input=initial, cutoff=closing, **options)["status"]
        == "PUBLISHED"
    )
    before = Snapshot.open(published)
    prior = [r for r in before.rows("quality_scores") if r["corte"] == closing]
    prior_ids = {r["id_resultado"] for r in prior}
    missing = "ZC" if gap_family == "CONT_ZC" else "MIA"
    assert prior_ids
    measured = any(
        r["id_resultado"] in prior_ids and r["componente"] == missing
        for r in before.rows("quality_score_components")
    )
    # ZC already has a valid positive denominator. MIA has no earlier reference at this cut.
    assert measured == (gap_family == "CONT_ZC")
    # Every term present closes the hour. A missing term keeps it pending.
    assert all(has_official_total(row["formula_version"]) is measured for row in prior)
    older = (closing - timedelta(hours=1), closing) if delay_hours else None
    if older:
        assert not retry_closures(before, coverage, later, 100000)
    retry = recover_closures(
        before,
        coverage,
        (closing - timedelta(hours=1), closing),
        100000,
        prepare=lambda *args, **kwargs: None,
        dependency_changed=lambda *_: True,
    )
    assert bool(retry) is not measured
    assert all(item[3] == closing.isoformat() for item in retry)
    after = save(source.root, {**metadata, "retry_closures": retry}, tables, window_seconds=600)
    assert (
        run(after.root, published, confirmed_input=after, cutoff=later, **options)["status"]
        == "PUBLISHED"
    )
    visible = Snapshot.open(published)
    assert [r for r in visible.rows("quality_scores") if r["corte"] == closing]
    if prior_ids:
        assert prior_ids & {
            r["id_resultado"]
            for r in visible.rows("quality_score_components")
            if r["componente"] == missing
        }
        assert (
            run(after.root, published, confirmed_input=after, cutoff=later, **options)["status"]
            == "UNCHANGED"
        )
        assert Snapshot.open(published).manifest["tables"] == visible.manifest["tables"]
    assert not retry_closures(visible, coverage, later, 100000, older=older)
    if older:
        from app.gold.live_archive import archive
        from app.infrastructure.cache import LruCache

        t0 = closing - timedelta(hours=2)
        monkeypatch.setattr("app.gold.live_archive.live_epoch", lambda: t0)
        monkeypatch.setattr("app.gold.live_view.live_epoch", lambda: t0)
        settings = SimpleNamespace(
            resolved_gold_root=published,
            gold_live_timezone="UTC",
            gold_query_max_rows=100000,
            gold_query_total_rows=300000,
        )
        moment = later.replace(tzinfo=UTC)
        cache = LruCache(4)
        prior = archive(settings, cache, publication_id=before.publication_id, moment=moment)
        recovered = archive(settings, cache, moment=moment)

        def scores(page):
            return {
                row["result_id"]
                for shift in page["shifts"]
                for hour in shift["hours"]
                for row in hour["results"]
                if row["result_id"]
            }

        if prior_ids:
            assert prior_ids <= scores(recovered) & scores(prior)
        else:
            assert scores(recovered) - scores(prior)
        monkeypatch.undo()
    settled = {
        row["id_resultado"]: row
        for row in visible.rows("quality_scores")
        if row["corte"] == closing
    }
    next_cut = later + timedelta(minutes=10)
    # A closed hour leaves no retries, so the next input needs its own identity.
    advanced = save(
        source.root,
        {**metadata, "retry_closures": [], "test_cut": next_cut.isoformat()},
        tables,
        window_seconds=600,
    )
    assert (
        run(advanced.root, published, confirmed_input=advanced, cutoff=next_cut, **options)[
            "status"
        ]
        == "PUBLISHED"
    )
    final = Snapshot.open(published)
    assert {
        row["id_resultado"]: row
        for row in final.rows("quality_scores")
        if row["id_resultado"] in settled
    } == settled


def test_ar_category_revision_recovers_pinned_hour_in_real_delta(tmp_path, native):
    from datetime import timedelta

    from app.gold.common import read_json
    from app.gold.live_hours import ar_revisions, retry_closures
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    from .test_pipeline import CUTOFF, bundle

    closing = CUTOFF - timedelta(hours=1)
    later = closing + timedelta(minutes=10)
    source = industrial_evidence(
        tmp_path / "inputs", "live", recent=True, native=native, horizon=later, window_seconds=600
    )
    metadata = {k: v for k, v in source.document.items() if k not in {"tables", "schema_id"}}
    metadata["coverage"] = [
        dict(source="LISTA_AR", origin=row["origin"], estado="READY", ar_event_source=True)
        if row["source"] == "LISTA_AR"
        else row
        for row in metadata["coverage"]
    ]
    tables = {
        r["name"]: source.table(r["name"], max_rows=100000) for r in source.document["tables"]
    }
    before_cats = {**bundle(), "defect_categories": {"53": None}}
    initial = save(
        source.root,
        {**metadata, "ar_categories": before_cats["defect_categories"], "ar_pin": "v1"},
        tables,
        window_seconds=600,
    )
    published = tmp_path / "published"
    options = dict(
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    run(
        initial.root,
        published,
        confirmed_input=initial,
        cutoff=closing,
        bundle=before_cats,
        **options,
    )
    before = Snapshot.open(published)
    assert any(
        "AR_CATEGORY_UNRESOLVED" in (scope["reason_code"] or "")
        for scope in before.rows("publication_scope_status")
        if scope["source"] == "quality_scores"
    )
    next_doc = {**metadata, "ar_categories": bundle()["defect_categories"], "ar_pin": "v1"}
    changes = ar_revisions(
        tmp_path,
        before,
        next_doc,
        lambda bounds: (
            source.rows("LISTA_AR", window=bounds),
            tables["observation_assignments"].to_pylist(),
        ),
        later,
        100000,
    )
    next_doc["retry_closures"] = retry_closures(
        before,
        metadata["coverage"],
        later,
        100000,
        closed=[],
        ar_changed=changes,
    )
    assert len(next_doc["retry_closures"]) == 1
    revised = save(source.root, next_doc, tables, window_seconds=600)
    run(revised.root, published, confirmed_input=revised, cutoff=later, bundle=bundle(), **options)
    current = Snapshot.open(published)
    assert any(r["corte"] == closing for r in current.rows("quality_scores"))
    score = next(r for r in current.rows("quality_scores") if r["corte"] == closing)
    assert {
        r["componente"]
        for r in current.rows("quality_score_components")
        if r["id_resultado"] == score["id_resultado"]
    } >= {"Grave", "DAR"}
    assert any(
        r["reference_id"] == score["reference_id"] for r in current.rows("mia_reference_sets")
    )
    assert any(
        r["evidence_reference"] == revised.publication_id and r["estado"] == "READY"
        for r in current.rows("publication_scope_status")
        if r["source"] == "quality_scores"
    )


def test_force_official_score_recomputes_all_components_from_silver(tmp_path, native, monkeypatch):
    from datetime import timedelta

    from app.gold import pipeline
    from app.gold.common import read_json
    from app.gold.publications import Snapshot

    from .test_pipeline import CUTOFF, bundle

    closing = CUTOFF - timedelta(hours=1)
    source = industrial_evidence(
        tmp_path / "inputs", "live", recent=True, native=native, horizon=closing, window_seconds=600
    )
    metadata = {k: v for k, v in source.document.items() if k not in {"tables", "schema_id"}}
    metadata["coverage"] = [
        dict(source="LISTA_AR", origin=r["origin"], estado="READY", ar_event_source=True)
        if r["source"] == "LISTA_AR"
        else r
        for r in metadata["coverage"]
    ]
    tables = {
        r["name"]: source.table(r["name"], max_rows=100000) for r in source.document["tables"]
    }
    first = save(source.root, metadata, tables, window_seconds=600)
    published = tmp_path / "published"
    options = dict(
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        bundle=bundle(),
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    monkeypatch.setenv("GOLD_SCORE_WORKERS", "1")
    pipeline.run(first.root, published, confirmed_input=first, cutoff=closing, **options)
    before = Snapshot.open(published)
    score = next(row for row in before.rows("quality_scores") if row["corte"] == closing)
    assert score["estado_interpretacion"] != "partial"
    target = [
        score["id_produccion"],
        score["inicio"].isoformat(),
        score["fin"].isoformat(),
        closing.isoformat(),
    ]
    metadata.update(
        recovery_scan=True,
        retry_closures=[target],
        force_score_recalc={"targets": [target], "hours": [target[1]]},
    )
    forced = save(source.root, metadata, tables, window_seconds=600)
    original = pipeline.calculate
    checked = []

    def calculate(w, **kwargs):
        if w.identity == score["id_resultado"]:
            assert kwargs["previous_score"] is None
            assert not kwargs["previous_components"] and kwargs["retry_inputs"] is None
            checked.append(w.identity)
        return original(w, **kwargs)

    monkeypatch.setattr(pipeline, "calculate", calculate)
    result = pipeline.run(forced.root, published, confirmed_input=forced, cutoff=closing, **options)
    assert checked == [score["id_resultado"]]
    assert result["incremental"]["forced_ready"] == [target]
    assert result["incremental"]["mia_windows_reused"] == 0
    after = Snapshot.open(published)
    actual = next(
        row for row in after.rows("quality_scores") if row["id_resultado"] == score["id_resultado"]
    )
    assert actual["total_penalty"] == score["total_penalty"]
    assert after.rows("quality_score_components") == before.rows("quality_score_components")

    def invalid_capacity(*args, **kwargs):
        raise IntegrityError("Accepted capacity intervals overlap in the requested window")

    monkeypatch.setattr(pipeline, "ar_bases", invalid_capacity)
    metadata["force_score_recalc"] = dict(metadata["force_score_recalc"], request_id="retry")
    retry = save(source.root, metadata, tables, window_seconds=600)
    outcome = pipeline.run(retry.root, published, confirmed_input=retry, cutoff=closing, **options)
    assert outcome["incremental"]["forced_ready"] == []
    incomplete = Snapshot.open(published)
    components = {
        r["componente"]
        for r in incomplete.rows("quality_score_components")
        if r["id_resultado"] == score["id_resultado"]
    }
    assert components == {"MIA", "ZC"}
    assert any(
        r["id_resultado"] == score["id_resultado"] and r["estado_interpretacion"] == "partial"
        for r in incomplete.rows("quality_scores")
    )


def test_empty_historical_page_resumes_on_the_existing_pin_after_restart(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.gold import common
    from app.gold.independent_inputs import (
        _overlay_progress,
        _progress_file,
        _record_empty_older_page,
    )

    storage = SimpleNamespace(gold=tmp_path)
    identity = "a" * 64
    pin = _progress_file(storage, identity)
    common.atomic_json(
        pin,
        {
            "priority_retry_scan": True,
            "older_retry_before": "2026-12-18T05:00:00",
            "older_retry_after": ["2026-12-18T04:00:00", "previous"],
        },
    )
    progress = {
        "older_retry_before": "2026-12-18T01:00:00",
        "older_retry_attribution_rule": "ar-reference-scope-v2",
        "older_retry_vector": "same-inputs",
        "older_retry_scan": True,
    }
    _record_empty_older_page(storage, identity, progress)
    restarted = SimpleNamespace(
        publication_id=identity, document={"ar_attribution_rule": "ar-reference-scope-v1"}
    )
    _overlay_progress(storage, restarted)
    assert restarted.document == {
        "ar_attribution_rule": "ar-reference-scope-v1",
        "priority_retry_scan": True,
        **progress,
    }
    assert list(pin.parent.iterdir()) == [pin]

    def unwanted_write(*args):
        raise AssertionError("an identical checkpoint should not be written again")

    monkeypatch.setattr(common, "atomic_json", unwanted_write)
    _record_empty_older_page(storage, identity, progress)


def test_ar_attribution_repair_uses_published_ledger_and_recovers_same_silver_pin(
    tmp_path, native, monkeypatch
):
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from fastapi.testclient import TestClient
    from ingesta_delta_lake import ar_storage, associations
    from ingesta_delta_lake.config import Config
    from ingesta_delta_lake.pipeline_publications import SilverSnapshot, publish_family
    from ingesta_delta_lake.service import run as transform

    from app.config import Settings
    from app.factory import create_app
    from app.gold.common import atomic_json, digest, read_json
    from app.gold.evidence import attribution
    from app.gold.live_archive import archived_result
    from app.gold.live_hours import ar_revisions, retry_closures
    from app.gold.pipeline import run
    from app.gold.publications import Snapshot

    from .test_pipeline import CUTOFF, bundle

    close = CUTOFF - timedelta(hours=1)
    later = close + timedelta(minutes=10)
    source = industrial_evidence(
        tmp_path / "inputs", "live", recent=True, native=native, horizon=later, window_seconds=600
    )
    doc = {k: v for k, v in source.document.items() if k not in {"tables", "schema_id"}}
    tables = {
        r["name"]: source.table(r["name"], max_rows=100000) for r in source.document["tables"]
    }
    input_folder = tmp_path / "fenix" / "AV23"
    input_folder.mkdir(parents=True)
    stores = SimpleNamespace(silver=tmp_path / "silver", exchange=tmp_path / "exchange")
    native_config = Config(
        plant="AV",
        input_root=input_folder.parent,
        sources=(("AV23", input_folder),),
        line_by_origin=(("AV23", "AV23"),),
        bronze_root=tmp_path / "bronze",
        silver_root=stores.silver,
        control_root=tmp_path / "control",
        timestamp_policy="local_naive_test_v1",
        stable_wait_seconds=0.01,
    )

    def ar_line(row):
        values = dict(row)
        for field in ("FECHA_ON", "FECHA_OFF"):
            value = values[field]
            values[field] = value.strftime("%d/%m/%Y %H:%M:%S") if value else ""
        return (
            ";".join(
                str(values[key]) if values[key] is not None else ""
                for key in associations.lista_ar.FIELDS
            )
            + ";\n"
        )

    exports = {
        "SIP_DEFECTO": "9;53;Oval mouth;Oval;0;\n",
        "SIP_DEFECTO_STATUS": "1;1;Alert;1;A;2;1;\n",
        "SIP_DEFECTO_AR": "1;1;INSPECTION ZF;1;\n",
        "LISTA_AR": "".join(ar_line(row) for row in tables["LISTA_AR"].to_pylist()),
    }
    for family, text in exports.items():
        (input_folder / f"{family}.csv").write_text(text, encoding="utf-8")
        cfg = replace(native_config, family=family)
        explanation = transform(cfg)
        assert explanation["status"] == "APPLIED", explanation
        publish_family(cfg, stores, lane="live", identity="fixture", family=family)
    silver = SilverSnapshot.open(stores)
    tables["LISTA_AR"] = pa.Table.from_batches(list(silver.batches("LISTA_AR", batch_size=32)))
    ar_ref = silver.manifest["tables"]["LISTA_AR"]
    ready_manifest = silver.manifest
    document_pin = getattr(ar_storage, "ar_document_pin", ar_storage.ar_silver_pin)
    intake = {
        "identity": ready_manifest["identity"],
        "pin": document_pin(ready_manifest),
        "discovered_at": datetime.now(UTC).isoformat(),
        "blocked_origins": [],
    }
    if hasattr(ar_storage, "ar_document_pin"):
        intake["semantic_pin"] = ar_storage.ar_silver_pin(ready_manifest)
        publish_family(
            replace(native_config, processing_window=(close.isoformat(), later.isoformat())),
            stores,
            lane="live",
            identity="fixture",
            family="SIP_DEFECTO_STATUS",
        )
        silver = SilverSnapshot.open(stores)
        assert document_pin(silver.manifest) != intake["pin"]
        assert ar_storage.ar_silver_pin(silver.manifest) == intake["semantic_pin"]
    atomic_json(stores.exchange / "ar-intake.json", intake)
    cases = [
        {
            "issue_id": str(identifier),
            "reason": "ASSOCIATION_CONFLICT",
            "payload": {
                "codigo_aviso_rechazo": candidate,
                "accepted": [{"codigo_aviso_rechazo": confirmed}],
                "values_for_id": [[confirmed], [candidate]],
            },
        }
        for identifier, confirmed, candidate in ((50, 510, 9510), (172, 500, 510))
    ]
    doc["bundle"]["cases"]["SIP_DEFECTO"] = cases
    config = read_json(Path(__file__).parents[3] / "config/customer_score.json")
    catalog = bundle()
    doc.update(
        score_config_id=digest([config, catalog]),
        ar_categories=catalog["defect_categories"],
        ar_pin="original",
        silver_refs={"LISTA_AR": {"table_id": ar_ref["table_id"], "version": ar_ref["version"]}},
    )
    good = attribution(doc, tables)["observation_assignments"]
    stale = pa.Table.from_pylist(
        [
            dict(row, status="SOURCE_REVIEW", productions=[])
            if row["source_family"] == "LISTA_AR"
            else row
            for row in good.to_pylist()
        ],
        schema=good.schema,
    )
    old_horizon = close + timedelta(hours=9, minutes=10)
    historical_cursor = close - timedelta(hours=4)
    outage = (close - timedelta(hours=1)).isoformat()
    previous = save(
        source.root,
        dict(
            doc,
            coverage=[dict(row, live_until=old_horizon.isoformat()) for row in doc["coverage"]],
            priority_recovery={"start": outage, "end": close.isoformat()},
            older_retry_before=historical_cursor.isoformat(),
            older_retry_scan=True,
        ),
        dict(tables, observation_assignments=stale),
        window_seconds=600,
    )
    output = tmp_path / "published"
    options = dict(
        config=config,
        bundle=catalog,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    run(previous.root, output, confirmed_input=previous, cutoff=close, **options)
    before = Snapshot.open(output)
    assert not before.rows("ar_intervals")
    # Exercise the production scheduler at an unchanged Silver pin beyond Live.
    # Only the fixture's context and operational clock are supplied by adapters.
    from ingesta_delta_lake.pipeline_view import SilverView, ViewResult

    from app.gold import independent_inputs as exporter

    class PinnedSilver:
        def __init__(self):
            self.manifest = dict(silver.manifest, controls=dict(silver.manifest["controls"]))
            self.manifest["controls"].update(
                ASIGNACION_PRODUCCION_RAMAL={"hash": "fixture-registry"},
                CATALOGO_PRODUCCIONES={"hash": "fixture-catalog"},
            )

        batches = staticmethod(silver.batches)

        def control(self, family):
            if family == "ASIGNACION_PRODUCCION_RAMAL":
                registry = doc["registry"]
                extra = {"association": {"registry": registry, "registry_hash": digest(registry)}}
            elif family == "CATALOGO_PRODUCCIONES":
                extra = {"composition": doc["bundle"]["catalog_composition"]}
            else:
                return silver.control(family)
            return {"extra": extra, "cases": [], "meta": {}, "control_id": family, "version": 0}

    view_rows = SilverView.rows

    def confirmed_rows(view, family, **kwargs):
        if family == "LISTA_AR":
            return view_rows(view, family, **kwargs)
        return ViewResult(tables[family].to_pylist(), [], doc.get("lineage", {}).get(family, {}))

    vector = [silver.manifest["publication_id"], None, [[], 0, 0], [], None]
    old_export = {k: v for k, v in doc.items() if k != "silver_refs"}
    old_export.update(
        source_vector=vector,
        sources=vector[:1],
        ar_attribution_rule="old-fixture",
        coverage_rule="ar-events-v1",
    )
    save(source.root, old_export, dict(tables, observation_assignments=stale), window_seconds=600)
    plan = SimpleNamespace(
        live=SimpleNamespace(gold=tmp_path, exchange=stores.exchange),
        history=SimpleNamespace(gold=tmp_path / "disabled-history"),
        policy=SimpleNamespace(
            latency_seconds=600,
            window_seconds=600,
            read_max_rows=100000,
            read_batch_rows=1000,
            live_batch_files=32,
        ),
    )
    with monkeypatch.context() as patch:
        patch.setenv("FENIX_LIVE_T0", (close - timedelta(hours=9)).isoformat())
        patch.setattr(SilverSnapshot, "open", lambda *args, **kwargs: PinnedSilver())
        patch.setattr(SilverView, "rows", confirmed_rows)
        patch.setattr(exporter, "_source_horizon", lambda _: old_horizon)
        patch.setattr(exporter, "recent_relations", lambda *args: None)
        patch.setattr(exporter, "auxiliary_turn", lambda *args, **kwargs: ({}, 0, ([], 0, 0)))
        automatic = exporter.export(
            plan,
            "live",
            native_config,
            ar_categories=doc["ar_categories"],
            score_config_id=doc["score_config_id"],
        )
        assert automatic.document["source_vector"] == vector
        assert automatic.document["coverage_rule"] == exporter.COVERAGE_RULE
        assert automatic.document["ar_blocked_origins"] == []
        assert automatic.document["ar_semantic_pin"] == ar_storage.ar_silver_pin(silver.manifest)
        assert automatic.document["silver_refs"]["LISTA_AR"]["version"] == ar_ref["version"]
        assert automatic.document["ar_reference_controls"] == {
            family: silver.manifest["controls"][family]["hash"] for family in exports
        }
        scheduled = list(map(tuple, automatic.document["retry_closures"]))
        assert any(item[-1] == close.isoformat() for item in scheduled)
        assert len(scheduled) == len(set(scheduled))
        recovery_stats = automatic.document["silver_read"]["hour_recovery"]
        assert recovery_stats["priority"]["selected"] > 0
        historical = recovery_stats["historical"]
        lower = historical_cursor - timedelta(hours=4)
        assert historical["cursor"] == historical_cursor.isoformat()
        assert historical["selected"] > 0
        assert any(
            lower.isoformat() <= item[1] < historical_cursor.isoformat() for item in scheduled
        )
        assert automatic.document["older_retry_before"] == lower.isoformat()
        assert automatic.document["older_retry_scan"]
        advanced = exporter.export(
            plan,
            "live",
            native_config,
            ar_categories=doc["ar_categories"],
            score_config_id=doc["score_config_id"],
        )
        # A restart after saving inputs but before publishing must not consume the cursor.
        assert advanced.document["older_retry_before"] == automatic.document["older_retry_before"]
        assert advanced.document["priority_recovery"] == automatic.document["priority_recovery"]
        assert any(item[-1] == close.isoformat() for item in advanced.document["retry_closures"])

    revised = {
        **doc,
        "ar_pin": "corrected",
        "recovery_scan": True,
        "ar_attribution_rule": getattr(associations, "AR_ATTRIBUTION_RULE", "test"),
    }
    changes = ar_revisions(
        tmp_path,
        before,
        revised,
        lambda window: (source.rows("LISTA_AR", window=window), good.to_pylist()),
        later,
        100000,
    )
    revised["retry_closures"] = retry_closures(
        before, doc["coverage"], later, 100000, closed=[], ar_changed=changes
    )
    assert any(item[-1] == close.isoformat() for item in revised["retry_closures"])
    new = save(source.root, revised, dict(tables, observation_assignments=good), window_seconds=600)
    assert new.document["silver_refs"] == previous.document["silver_refs"]
    run(new.root, output, confirmed_input=new, cutoff=later, **options)
    after = Snapshot.open(output)
    assert "ar_intervals" not in {row["name"] for row in after.manifest["tables"]}
    from ingesta_delta_lake.pipeline_rows import portable

    from app.gold.attribution import source_id

    accepted_events = {source_id("LISTA_AR", portable(row)) for row in new.rows("LISTA_AR")}
    source_reviews = {
        row["scope_id"]
        for row in before.rows("publication_scope_status")
        if row["source"] == "LISTA_AR"
        and row["reason_code"] == "SOURCE_REVIEW"
        and row["evidence_reference"] in accepted_events
    }
    assert source_reviews
    assert source_reviews <= {
        row["scope_id"]
        for row in after.rows("publication_scope_status")
        if row["source"] == "LISTA_AR" and row["estado"] == "READY"
    }
    assert any(row["tiempo_afectado_us"] > 0 for row in after.rows("ar_window_bases"))
    score = next(row for row in after.rows("quality_scores") if row["corte"] == close)
    components = after.rows("quality_score_components")
    assert {
        row["componente"] for row in components if row["id_resultado"] == score["id_resultado"]
    } >= {
        "Grave",
        "DAR",
        "MIA",
        "ZC",
    }
    settings = SimpleNamespace(
        resolved_gold_root=output,
        gold_query_max_rows=100000,
        gold_query_total_rows=300000,
        gold_live_timezone="Europe/Madrid",
    )
    monkeypatch.setattr("app.gold.live_archive.live_epoch", lambda: close - timedelta(hours=2))
    details = archived_result(
        settings,
        after.publication_id,
        score["id_resultado"],
        moment=(close + timedelta(hours=9)).replace(tzinfo=UTC),
    )["details"]
    assert any(row["affected_cavity_minutes"] > 0 for row in details["aql_score_details"])
    key = score["id_resultado"]
    invalidation = save(
        source.root,
        {
            **revised,
            "retry_closures": [],
            "closed_hours": [key],
            "ar_invalidations": [
                [
                    key,
                    score["id_produccion"],
                    "AV23",
                    score["inicio"].isoformat(),
                    score["corte"].isoformat(),
                ]
            ],
        },
        dict(tables, observation_assignments=good),
        window_seconds=600,
    )
    run(invalidation.root, output, confirmed_input=invalidation, cutoff=later, **options)
    withdrawn = Snapshot.open(output)
    current = next(row for row in withdrawn.rows("quality_scores") if row["id_resultado"] == key)
    assert current["formula_version"].endswith(":MIA,ZC")
    kept = [row for row in withdrawn.rows("quality_score_components") if row["id_resultado"] == key]
    assert sorted(kept, key=lambda row: row["componente"]) == sorted(
        (
            row
            for row in components
            if row["id_resultado"] == key and row["componente"] in {"MIA", "ZC"}
        ),
        key=lambda row: row["componente"],
    )
    api = create_app(
        Settings(
            data_root=output,
            data_backend="gold",
            gold_root=output,
            gold_live_timezone="Europe/Madrid",
        )
    )
    with TestClient(api) as client:
        response = client.get(f"/api/live/archive/{withdrawn.publication_id}/{key}")
    assert response.status_code == 200, response.text
    partial = response.json()
    assert partial["score"]["total_penalty"] is None
    assert partial["score"]["normalized_score"] is None
    assert partial["score"]["reference_id"] == score["reference_id"]
    assert sorted(
        partial["details"]["quality_score_components"], key=lambda row: row["componente"]
    ) == sorted(kept, key=lambda row: row["componente"])


def test_incremental_batches_repair_from_pinned_silver_and_defer_only_bad_history(independent):
    from dataclasses import replace
    from datetime import datetime, timedelta

    from ingesta_delta_lake.pipeline_publications import SilverSnapshot, publish_family
    from ingesta_delta_lake.pipeline_runtime import PipelineWorker
    from ingesta_delta_lake.pipeline_view import SilverView
    from ingesta_delta_lake.service import run

    from app.gold.evidence import EvidenceBytesMismatch, EvidenceFragmentMissing, checked_file
    from app.gold.evidence_storage import publish_reference
    from app.gold.fragment_delta import silver_repair
    from app.gold.independent_inputs import _materialize, export

    plan, cfg = independent
    worker = PipelineWorker(plan, "live", cfg)
    name = "CONT_ZC"
    owner = replace(worker.source, family=name, intake_path=None)
    start = datetime(2026, 12, 18, 1)
    hour = timedelta(hours=1)
    times = [start + hour * i for i in (0, 1, 10)]
    (cfg.sources[0][1] / "CONT_ZC.csv").write_text(
        "".join(
            f"21;{stamp:%d/%m/%Y %H:%M:%S};100;100;100;100;0;180;0;100;100;0;0;80.00;80.00;0;1;\n"
            for stamp in times
        )
    )
    assert run(owner)["status"] == "APPLIED"
    publish_family(owner, worker.storage, lane="live", identity=worker.identity, family=name)
    original = export(plan, "live", cfg)
    ref = next(r for r in original.document["tables"] if r["name"] == name)
    parts = sorted(original.parts(ref), key=lambda r: r["partition"])
    assert len(parts) == 3
    target = original.root.parent / "published" / "evidence"
    part = parts[0]
    publish_reference(original.root, target, part)
    path = original.root / part["uri"]
    data = path.read_bytes()
    window = (times[-1] - hour, times[-1])
    retries = [("p", (t - hour).isoformat(), t.isoformat(), t.isoformat()) for t in times[:2]]

    def materialize(view):
        previous = Evidence.open(original.root)
        previous.repair_fragment = silver_repair(previous, view, plan.policy)
        doc, stats, tables = {"retry_closures": list(retries)}, {}, {}
        _materialize(previous, {name: (ref, [], 0)}, plan.policy, window, doc, stats, tables, 100)
        return doc["retry_closures"], stats, sorted(tables[name]["FECHA"].to_pylist())

    silver = SilverView(live=SilverSnapshot.open(worker.storage))
    path.unlink()
    assert not path.exists()
    assert materialize(silver) == (retries, {}, times)
    assert path.read_bytes() == data

    from app.gold.fragment_index import FragmentIndex

    assert "time_bounds" in part
    tree = FragmentIndex(original.root).updated(
        None, {tuple(item["partition"]): item for item in parts}
    )
    indexed = {"name": name, "parts_root": tree, "rows": ref["rows"]}

    def materialize_index():
        previous = Evidence.open(original.root)
        previous.repair_fragment = silver_repair(previous, silver, plan.policy)
        doc, stats, tables = {"retry_closures": list(retries)}, {}, {}
        _materialize(
            previous, {name: (indexed, [], 0)}, plan.policy, window, doc, stats, tables, 100
        )
        return doc["retry_closures"], stats, sorted(tables[name]["FECHA"].to_pylist())

    leaf = next(
        candidate
        for candidate in (original.root / "index" / "tree").glob("*.json")
        if part["uri"] in candidate.read_text(encoding="utf-8")
    )
    leaf_bytes = leaf.read_bytes()
    leaf.unlink()
    closed, stats, stamps = materialize_index()
    assert closed == retries[1:]
    assert stats["deferred_missing"] == 1
    assert stamps == times[1:]
    leaf.write_bytes(leaf_bytes)
    current_leaf = next(
        candidate
        for candidate in (original.root / "index" / "tree").glob("*.json")
        if parts[-1]["uri"] in candidate.read_text(encoding="utf-8")
    )
    current_bytes = current_leaf.read_bytes()
    current_leaf.unlink()
    with pytest.raises(EvidenceFragmentMissing):
        materialize_index()
    current_leaf.write_bytes(current_bytes)

    path.write_bytes(b"corrupt")
    with pytest.raises(EvidenceBytesMismatch):
        Evidence.open(original.root).rows(
            name, window=[window, (start - hour, start)], max_rows=100
        )
    assert materialize(silver) == (retries, {}, times)
    assert path.read_bytes() == data
    assert checked_file(target, part).read_bytes() == data
    path.write_bytes(b"corrupt again")

    class Different:
        def rows(self, *args, **kwargs):
            result = silver.rows(*args, **kwargs)
            assert len(result.rows) == 1
            result.rows[0]["CONT_ZC_1"] += 1
            return result

    assert materialize(Different()) == (retries[1:], {"deferred_corrupt": 1}, times[1:])
    assert path.read_bytes() == b"corrupt again"
    (original.root / parts[-1]["uri"]).write_bytes(b"bad live")
    with pytest.raises(EvidenceBytesMismatch):
        materialize(Different())
