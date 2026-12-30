"""The live cut uses Silver data that is already stored, then the API returns it."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.factory import create_app
from app.gold.independent_inputs import cutoff
from app.gold.pipeline import run
from app.gold.publications import Snapshot
from app.gold.scoring import has_official_total

from .test_independent import industrial_evidence, save
from .test_pipeline import CUTOFF, START, bundle


@pytest.mark.parametrize("confirm_event_silence", [False, True])
def test_live_scores_the_stored_slot_and_the_api_returns_every_component(
    tmp_path, monkeypatch, confirm_event_silence
):
    from app.gold.common import read_json

    native = pytest.importorskip("ingesta_delta_lake")
    target = CUTOFF - timedelta(hours=1)
    stale = target - timedelta(hours=27)
    evidence = industrial_evidence(
        tmp_path / "inputs",
        "live",
        recent=True,
        native=native,
        horizon=target,
        window_seconds=600,
    )
    coverage = [
        dict(row, live_until=stale.isoformat(), covered_until=target.isoformat())
        for row in evidence.manifest["coverage"]
    ]
    for row in coverage:
        if confirm_event_silence and row["source"] == "LISTA_AR":
            row.update(
                ar_event_source=True,
                ar_absence_pending=True,
                ar_discovered_through=(target - timedelta(minutes=10)).isoformat(),
            )
    old_end = START + timedelta(hours=1)
    retries = (
        []
        if confirm_event_silence
        else [["production-0", START.isoformat(), old_end.isoformat(), old_end.isoformat()]]
    )
    evidence = save(
        evidence.root,
        dict(
            evidence.document,
            coverage=coverage,
            retry_closures=retries,
        ),
        {
            ref["name"]: evidence.table(ref["name"], max_rows=100000)
            for ref in evidence.manifest["tables"]
        },
        window_seconds=600,
        reuse=evidence,
    )
    assert cutoff(evidence) == target
    config = read_json(Path(__file__).parents[3] / "config/customer_score.json")
    options = dict(
        bundle=bundle(),
        config=config,
        cutoff=target,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    output = tmp_path / "published"
    result = run(evidence.root, output, confirmed_input=evidence, **options)
    assert result["status"] == "PUBLISHED"
    published = Snapshot.open(output, require_gold_contract=True)
    scores = [row for row in published.rows("quality_scores") if row["corte"] == target]
    assert scores
    current = scores[0]
    if confirm_event_silence:
        provisional = current
        assert not has_official_total(provisional["formula_version"])
        for row in coverage:
            if row["source"] == "LISTA_AR":
                row["ar_discovered_through"] = target.isoformat()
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
        updated = run(evidence.root, output, confirmed_input=evidence, **options)
        assert updated["status"] == "PUBLISHED"
        published = Snapshot.open(output, require_gold_contract=True)
        current = next(
            row
            for row in published.rows("quality_scores")
            if row["id_resultado"] == provisional["id_resultado"]
        )
        assert has_official_total(current["formula_version"])
        assert current["total_penalty"] == provisional["total_penalty"] == 130.0
    rows = [
        row
        for row in published.rows("quality_score_components")
        if row["id_resultado"] == current["id_resultado"]
    ]
    components = {row["componente"]: row["contribucion"] for row in rows}
    assert {row["componente"]: row["score"] for row in rows} == {
        "MIA": 0.0,
        "Critico": 0.0,
        "Grave": 10.0,
        "Mayor": 0.0,
        "Menor": 0.0,
        "Leve": 0.0,
        "DAR": 10.0,
        "ZC": 0.0,
    }
    assert set(components) == {
        "MIA",
        "Critico",
        "Grave",
        "Mayor",
        "Menor",
        "Leve",
        "DAR",
        "ZC",
    }
    assert components == {
        "MIA": 0.0,
        "Critico": 0.0,
        "Grave": 50.0,
        "Mayor": 0.0,
        "Menor": 0.0,
        "Leve": 0.0,
        "DAR": 80.0,
        "ZC": 0.0,
    }
    zc = next(
        row
        for row in published.rows("zc_score_details")
        if row["id_resultado"] == current["id_resultado"]
    )
    assert zc["actual_percent"] == 95.0
    assert zc["score"] == 0.0
    if not confirm_event_silence:
        assert any(row["corte"] == old_end for row in published.rows("quality_scores"))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 1, 13, 30, tzinfo=UTC)

    monkeypatch.setattr("app.gold.live_view.datetime", Clock)
    settings = Settings(
        data_root=tmp_path / "no-legacy-files",
        data_backend="gold",
        gold_root=output,
        customer_score_config_path=tmp_path / "nonexistent.json",
    )
    body = TestClient(create_app(settings)).get("/api/live/scores").json()
    delivered = [
        row
        for hour in body["hours"]
        for row in hour["results"]
        if row["result_id"] == current["id_resultado"]
    ]
    assert len(delivered) == 1
    assert delivered[0]["contributions"] == components
    assert set(delivered[0]["component_states"]) >= set(components)
    assert all(delivered[0]["component_states"][name] == "READY" for name in components)
    assert delivered[0]["total_penalty"] == 130.0
    assert delivered[0]["partial_subtotal"] is None
    repeated = run(evidence.root, output, confirmed_input=evidence, **options)
    assert repeated["status"] == "UNCHANGED"
    assert Snapshot.open(output).publication_id == published.publication_id


def _stamp(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def test_late_bronze_denominator_certifies_a_final_gold_score(tmp_path, monkeypatch):
    import json
    from contextlib import closing

    import pyarrow.compute as pc
    from ingesta_delta_lake import lista_rech
    from ingesta_delta_lake.config import Config
    from ingesta_delta_lake.pipeline_coverage import Coverage
    from ingesta_delta_lake.pipeline_intake import Intake
    from ingesta_delta_lake.pipeline_policy import STORES, IndependentPipelines
    from ingesta_delta_lake.pipeline_publications import SilverSnapshot
    from ingesta_delta_lake.pipeline_runtime import PipelineWorker
    from ingesta_delta_lake.service import run as ingest

    from app.gold.common import read_json
    from app.gold.evidence import attribution
    from app.gold.silver_coverage import SlotCoverage, required_slots

    native = pytest.importorskip("ingesta_delta_lake")
    close = CUTOFF - timedelta(hours=1)
    start = close - timedelta(hours=1)
    monkeypatch.setenv("FENIX_LIVE_T0", start.isoformat())
    base = industrial_evidence(
        tmp_path / "inputs", "live", recent=True, native=native, horizon=close, window_seconds=600
    )
    tables = {
        ref["name"]: base.table(ref["name"], max_rows=100000) for ref in base.manifest["tables"]
    }
    original = tables["LISTA_RECH"]
    is_owner_sample = pc.equal(original["FECHA"], pa.scalar(close))
    owner_sample = original.filter(is_owner_sample)
    tables["LISTA_RECH"] = original.filter(pc.invert(is_owner_sample))
    row = next(
        r
        for r in base.document["coverage"]
        if r["source"] == "LISTA_RECH" and r["origin"] == "AV23"
    )
    row.update(
        slot_seconds=600,
        confirmed_slots=list(required_slots(start, close, 600))[:-1],
    )
    output = tmp_path / "published"
    options = dict(
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        cutoff=close,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    document = {**base.document, "retry_closures": []}
    tables.update(attribution(document, tables))
    missing = save(base.root, document, tables, window_seconds=600, reuse=base)
    run(missing.root, output, confirmed_input=missing, **options)
    first = Snapshot.open(output)
    partial = next(r for r in first.rows("quality_scores") if r["corte"] == close)
    assert not has_official_total(partial["formula_version"])
    assert [
        r["estado"]
        for r in first.rows("publication_scope_status")
        if r["scope_id"] == partial["id_resultado"]
    ] == ["WAITING_DEPENDENCY"]

    template = json.loads(
        (Path(native.__file__).parents[2] / "deployment/pipelines.example.json").read_text()
    )
    for lane in ("live", "history"):
        template[lane] = {name: str(tmp_path / lane / name) for name in STORES}
    plan_path = tmp_path / "pipelines.json"
    plan_path.write_text(json.dumps(template), encoding="utf-8")
    plan = IndependentPipelines.load(plan_path)
    folder = tmp_path / "incoming" / "AV23"
    folder.mkdir(parents=True)
    cfg = Config(
        plant="AIALA",
        input_root=folder.parent,
        sources=(("AV23", folder),),
        bronze_root=plan.live.bronze,
        silver_root=plan.live.silver,
        control_root=plan.live.control,
        timestamp_policy="local_naive_test_v1",
    )

    def csv_value(value):
        return (
            value.strftime("%d/%m/%Y %H:%M:%S")
            if isinstance(value, datetime)
            else str(value)
            if value is not None
            else ""
        )

    path = folder / close.strftime("%d%m%Y_%H%M%S_LISTA_RECH.csv")
    path.write_text(
        "".join(
            ";".join(csv_value(row[k]) for k in lista_rech.FIELDS) + ";\n"
            for row in owner_sample.to_pylist()
        ),
        encoding="utf-8",
    )
    worker = PipelineWorker(plan, "live", cfg)
    worker.prepare()

    def execute(_base, _families, _stop, _stop_path, on_result, *, lane, configs, **_):
        on_result("LISTA_RECH", ingest(configs["LISTA_RECH"], runtime_owner=True, lane=lane), 0)

    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        result = worker.cycle(intake, phases=(("LISTA_RECH",),), executor=execute)["LISTA_RECH"]
        assert result["status"] == "APPLIED"
    silver = SilverSnapshot.open(plan.live)
    owner = Coverage(plan.live.exchange / "silver", silver.manifest["coverage_root"])
    assert owner.lookup("LISTA_RECH", "AV23", close)[2] == "data"
    SlotCoverage(
        [row], seconds=600, indexed={}, tables={}, index=None, receipts=None, owner=owner
    ).prepare(start, close)
    tables["LISTA_RECH"] = pa.concat_tables(
        [tables["LISTA_RECH"], silver.table("LISTA_RECH").to_pyarrow_table()]
    )
    tables.update(attribution(document, tables))
    corrected = save(base.root, document, tables, window_seconds=600, reuse=missing)
    run(corrected.root, output, confirmed_input=corrected, **options)
    final = Snapshot.open(output)
    score = next(
        r for r in final.rows("quality_scores") if r["id_resultado"] == partial["id_resultado"]
    )
    assert has_official_total(score["formula_version"]) and score["total_penalty"] == 130.0
    assert [
        r["estado"]
        for r in final.rows("publication_scope_status")
        if r["scope_id"] == score["id_resultado"]
    ] == ["READY"]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (close - timedelta(minutes=59)).replace(tzinfo=UTC)

    monkeypatch.setattr("app.gold.live_view.datetime", Clock)
    query = Settings(data_root=tmp_path, data_backend="gold", gold_root=output)
    response = TestClient(create_app(query)).get("/api/live/scores")
    assert response.status_code == 200
    delivered = next(
        r
        for h in response.json()["hours"]
        for r in h["results"]
        if r["result_id"] == score["id_resultado"]
    )
    assert delivered["state"] == "complete" and delivered["total_penalty"] == 130.0


def _seven_positions(evidence, source, extra_defects=()):
    """One accredited position per machine. Each origin keeps a single production."""
    from ingesta_delta_lake.pipeline_rows import portable

    tables = {
        ref["name"]: evidence.table(ref["name"], max_rows=100000)
        for ref in evidence.manifest["tables"]
    }
    rows = {name: table.to_pylist() for name, table in tables.items()}
    catalog = next(row for row in rows["CATALOGO_PRODUCCIONES"] if row["id_produccion"] == source)
    start, end = catalog["fecha_inicio_zc"], catalog["fecha_fin_zf"]
    root = next(row for row in rows["MP9_CAMBIO_MODELO"] if row["ID"] == catalog["id_zc_raiz"])
    child = next(
        row
        for row in rows["MP9_CAMBIO_MODELO"]
        if row["STATUS"] == 2 and row["ID_ST1_REL"] == catalog["id_zc_raiz"]
    )
    parameter = next(
        row
        for row in rows["production_parameters"]
        if row["id_cambio_modelo"] == catalog["id_zc_raiz"]
    )
    machine_row = next(row for row in rows["SIP_MAQUINA_MOLDEO"] if row["id_maquina_fenix"] == 1)
    gobs = next(row for row in rows["machine_gobs"] if row["id_maquina_fenix"] == 1)
    document = evidence.document
    composition = dict(document["bundle"]["catalog_composition"])
    registry = dict(document["registry"])
    lines = dict(document["lines"])
    origins = []
    sample = start + timedelta(minutes=10)
    for family in ("LISTA_DEFECTOS", "LISTA_RECH", "CONT_ZC"):
        for row in rows[family]:
            if row.get("origen_fenix") != catalog["origen_fenix"]:
                continue
            if _stamp(row.get("FECHA")) != _stamp(end):
                continue
            row["FECHA"] = sample
            if row.get("FECHA_R") is not None:
                row["FECHA_R"] = sample
    for machine in range(2, 8):
        origin = f"AV{22 + machine}"
        identity = f"{source}-m{machine}"
        root_id = 100 + machine * 2
        origins.append(origin)
        rows["CATALOGO_PRODUCCIONES"].append(
            {
                **catalog,
                "id_produccion": identity,
                "origen_fenix": origin,
                "linea": origin,
                "ID_MAQUINA": machine,
                "id_zc_raiz": root_id,
            }
        )
        cloned_root = {
            **root,
            "ID": root_id,
            "origen_fenix": origin,
            "ID_MAQUINA": machine,
            "ID_ST1_REL": None,
        }
        cloned_child = {
            **child,
            "ID": root_id + 1,
            "origen_fenix": origin,
            "ID_MAQUINA": machine,
            "ID_ST1_REL": root_id,
        }
        rows["MP9_CAMBIO_MODELO"].extend((cloned_root, cloned_child))
        rows["production_parameters"].append(
            {**parameter, "id": 100 + machine, "origen_fenix": origin, "id_cambio_modelo": root_id}
        )
        rows["SIP_MAQUINA_MOLDEO"].append(
            {**machine_row, "id_maquina_fenix": machine, "nombre_maquina": f"Machine {machine}"}
        )
        rows["machine_gobs"].append({**gobs, "id_maquina_fenix": machine})
        composition[identity] = {
            "coverage": "VALID",
            "root": portable(cloned_root),
            "zf": [portable(cloned_child)],
        }
        lines[origin] = origin
        for decision in document["registry"].values():
            if decision.get("production") != source:
                continue
            cloned = dict(
                decision,
                id=f"{decision['id']}-m{machine}",
                origin=origin,
                production=identity,
            )
            registry[cloned["id"]] = cloned
        for family in ("LISTA_AR", "LISTA_DEFECTOS", "LISTA_RECH", "CONT_ZC"):
            for row in list(rows[family]):
                if row.get("origen_fenix") != catalog["origen_fenix"]:
                    continue
                if _stamp(row.get("FECHA_ON")) != _stamp(start) and _stamp(row.get("FECHA")) != (
                    _stamp(sample)
                ):
                    continue
                rows[family].append({**row, "origen_fenix": origin})
    for code, minute in extra_defects:
        additions = []
        for row in rows["LISTA_DEFECTOS"]:
            if row.get("COD_DEF") != 1 or _stamp(row.get("FECHA")) != _stamp(sample):
                continue
            additions.append(
                {
                    **row,
                    "COD_DEF": code,
                    "FECHA": start + timedelta(minutes=minute),
                    "RECH": 4,
                }
            )
        rows["LISTA_DEFECTOS"].extend(additions)
    stored = {
        name: pa.Table.from_pylist(rows[name], schema=table.schema)
        for name, table in tables.items()
    }
    from app.gold.evidence import attribution

    planted_document = {
        **evidence.document,
        "registry": registry,
        "lines": lines,
        "bundle": {**evidence.document["bundle"], "catalog_composition": composition},
    }
    stored.update(attribution(planted_document, stored))
    return stored, {
        "origins": origins,
        "composition": composition,
        "registry": registry,
        "lines": lines,
    }


def test_blocked_ar_publishes_known_notices_and_seven_positions_across_three_slots(
    tmp_path, monkeypatch
):
    from deltalake import DeltaTable

    from app.gold.common import read_json
    from app.gold.evidence import attribution
    from app.gold.live_hours import recover_closures
    from app.gold.silver_coverage import SLOT_FAMILIES, required_slots

    native = pytest.importorskip("ingesta_delta_lake")
    source_start = START + timedelta(hours=6)
    slots = [source_start + timedelta(minutes=10 * step) for step in (2, 3, 4)]
    evidence = industrial_evidence(
        tmp_path / "inputs",
        "live",
        recent=True,
        native=native,
        horizon=slots[-1],
        window_seconds=600,
    )
    tables, planted = _seven_positions(evidence, "production-3")
    coverage_rows = [
        *evidence.manifest["coverage"],
        *(
            dict(row, origin=origin)
            for origin in planted["origins"]
            for row in evidence.manifest["coverage"]
            if row["origin"] == "AV23"
        ),
    ]
    config = read_json(Path(__file__).parents[3] / "config/customer_score.json")
    output = tmp_path / "published"
    published = None

    class Clock(datetime):
        stamp = datetime(2026, 11, 1, 13, 30, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.stamp

    monkeypatch.setattr("app.gold.live_view.datetime", Clock)
    settings = Settings(
        data_root=tmp_path / "no-legacy-files",
        data_backend="gold",
        gold_root=output,
        customer_score_config_path=tmp_path / "nonexistent.json",
    )
    client = TestClient(create_app(settings))
    absent = {"Critico", "Mayor", "Menor", "Leve"}
    from statistics import mean, stdev

    for index, slot in enumerate(slots):
        population = [4.0] if not index else [1.0, *([4.0] * (index + 1))]
        expected_mia = round((4.0 - mean(population)) / stdev(population), 4) if index else 0.0
        Clock.stamp = (slot - timedelta(minutes=59)).replace(tzinfo=UTC)
        coverage = []
        for row in coverage_rows:
            item = dict(
                row,
                live_until=(slot - timedelta(hours=27)).isoformat(),
                covered_until=slot.isoformat(),
            )
            if row["source"] == "LISTA_AR":
                item["estado"] = "WAITING_INPUT"
                item["reason_code"] = "AR_INGESTION_PENDING"
            coverage.append(item)
        current = save(
            evidence.root,
            dict(
                evidence.document,
                coverage=coverage,
                registry=planted["registry"],
                lines=planted["lines"],
                bundle={
                    **evidence.document["bundle"],
                    "catalog_composition": planted["composition"],
                },
                retry_closures=[
                    [
                        "production-0",
                        START.isoformat(),
                        (START + timedelta(hours=1)).isoformat(),
                        (START + timedelta(hours=1)).isoformat(),
                    ]
                ],
            ),
            tables,
            window_seconds=600,
            reuse=evidence,
        )
        assert cutoff(current) == slot
        result = run(
            current.root,
            output,
            confirmed_input=current,
            bundle=bundle(),
            config=config,
            cutoff=slot,
            environment="test",
            plant="AV",
            lane="live",
            current_slot_seconds=600,
            mia_reference_mode="live",
        )
        assert result["status"] == "PUBLISHED"
        published = Snapshot.open(output, require_gold_contract=True)
        scores = [row for row in published.rows("quality_scores") if row["corte"] == slot]
        assert len(scores) == 7
        assert {row["id_produccion"] for row in scores} == {
            "production-3",
            *(f"production-3-m{machine}" for machine in range(2, 8)),
        }
        for score in scores:
            assert score["formula_version"].startswith("shared-score-partial-v2:")
            parts = [
                row
                for row in published.rows("quality_score_components")
                if row["id_resultado"] == score["id_resultado"]
            ]
            assert {row["componente"]: row["score"] for row in parts} == {
                "MIA": expected_mia,
                "Grave": 10.0,
                "DAR": 10.0,
                "ZC": 0.0,
            }
            assert absent.isdisjoint({row["componente"] for row in parts})
        assert any(
            row["corte"] == START + timedelta(hours=1) for row in published.rows("quality_scores")
        )
        body = client.get("/api/live/scores").json()
        assert body["hours"][-1]["state"] == "open"
        delivered = [
            row for row in body["hours"][-1]["results"] if row["cutoff"] == slot.isoformat()
        ]
        assert len(delivered) == 7
        assert {row["production"] for row in delivered} == {row["id_produccion"] for row in scores}
        for row in delivered:
            assert row["partial_subtotal"] == next(
                score["total_penalty"]
                for score in scores
                if score["id_resultado"] == row["result_id"]
            )
            assert row["total_penalty"] is None
            assert row["state"] == "partial"
            assert set(row["contributions"]) == {"MIA", "Grave", "DAR", "ZC"}
            assert row["contributions"]["Grave"] == 50.0
            assert row["contributions"]["DAR"] == 80.0
            assert absent.isdisjoint(row["contributions"])
            assert all(row["component_states"][name] == "WAITING_DEPENDENCY" for name in absent)
    repeated = run(
        current.root,
        output,
        confirmed_input=current,
        bundle=bundle(),
        config=config,
        cutoff=slots[-1],
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    assert repeated["status"] == "UNCHANGED"
    assert Snapshot.open(output).publication_id == published.publication_id

    close = source_start + timedelta(hours=1)
    Clock.stamp = (close - timedelta(minutes=59)).replace(tzinfo=UTC)
    uncertain = {"AV23", planted["origins"][-1]}
    closed_coverage = []
    for row in coverage_rows:
        item = dict(row, live_until=close.isoformat(), covered_until=close.isoformat())
        if row["source"] in SLOT_FAMILIES:
            item.update(
                confirmed_slots=list(required_slots(source_start, close, 600)), slot_seconds=600
            )
        if row["source"] == "LISTA_AR":
            item["ar_event_source"] = True
            if row["origin"] in uncertain:
                item.update(estado="WAITING_INPUT", reason_code="AR_INGESTION_PENDING")
        closed_coverage.append(item)
    document = dict(current.document, coverage=closed_coverage, retry_closures=[])
    tables["LISTA_AR"] = tables["LISTA_AR"].slice(0, 0)
    tables.update(attribution(document, tables))
    closure = save(evidence.root, document, tables, window_seconds=600, reuse=current)
    options = dict(
        bundle=bundle(),
        config=config,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    run(closure.root, output, confirmed_input=closure, cutoff=close, **options)
    delivered = client.get("/api/live/scores").json()["hours"][-2]["results"]
    assert len(delivered) == 7
    for row in delivered:
        if row["line"] in uncertain:
            assert set(row["contributions"]) == {"MIA", "ZC"}
            assert row["total_penalty"] is None and row["state"] == "partial"
            assert row["partial_subtotal"] == pytest.approx(
                sum(row["contributions"].values()), abs=0.0001
            )
        else:
            assert len(row["contributions"]) == 8
            assert row["contributions"]["DAR"] == row["contributions"]["Grave"] == 0
            assert row["state"] == "complete" and row["total_penalty"] is not None

    credited = [
        dict(row, estado="READY", reason_code=None)
        if row["source"] == "LISTA_AR" and row["origin"] in uncertain
        else row
        for row in closed_coverage
    ]
    retries = recover_closures(
        Snapshot.open(output),
        credited,
        (source_start, close),
        100_000,
        prepare=lambda *_args, **_kwargs: None,
        dependency_changed=lambda *_args: True,
    )
    assert len(retries) == 2
    corrected = save(
        evidence.root,
        dict(document, coverage=credited, retry_closures=retries),
        tables,
        window_seconds=600,
        reuse=closure,
    )
    run(corrected.root, output, confirmed_input=corrected, cutoff=close, **options)
    rows = client.get("/api/live/scores").json()["hours"][-2]["results"]
    assert len(rows) == 7 and all(row["state"] == "complete" for row in rows)
    promoted = {row["result_id"]: row for row in rows}
    for row in delivered:
        if row["line"] in uncertain:
            assert promoted[row["result_id"]]["total_penalty"] is not None
    before = Snapshot.open(output).publication_id
    tracked = [
        output / "tables" / name
        for name in ("quality_scores", "processing_state", "mia_references")
    ]
    versions = [DeltaTable(str(path)).version() for path in tracked]
    replay = run(corrected.root, output, confirmed_input=corrected, cutoff=close, **options)
    assert replay["status"] == "UNCHANGED"
    assert Snapshot.open(output).publication_id == before
    assert [DeltaTable(str(path)).version() for path in tracked] == versions

    # A later revision of another component must retain the already credited AR
    # closure, even when discovery of the current slot is temporarily unavailable.
    later = close + timedelta(minutes=10)
    reconsidered = next(row for row in rows if row["line"] == "AV23")
    retry = next(item for item in retries if item[0] == reconsidered["production"])
    coverage = [
        dict(row, ar_absence_pending=True)
        if row["source"] == "LISTA_AR" and row["origin"] == "AV23"
        else row
        for row in credited
    ]
    newer = save(
        evidence.root,
        dict(document, coverage=coverage, retry_closures=[retry]),
        tables,
        window_seconds=600,
        reuse=corrected,
    )
    run(newer.root, output, confirmed_input=newer, cutoff=later, **options)
    score = next(
        row
        for row in Snapshot.open(output).rows("quality_scores")
        if row["id_resultado"] == reconsidered["result_id"]
    )
    assert score["estado_interpretacion"] != "partial"
    assert score["total_penalty"] == reconsidered["total_penalty"]


def test_seven_positions_score_only_rejects_with_their_own_denominator(tmp_path, monkeypatch):
    from app.gold.common import read_json

    native = pytest.importorskip("ingesta_delta_lake")
    source_start = START + timedelta(hours=6)
    slots = [source_start + timedelta(minutes=10 * step) for step in (2, 3, 4)]
    evidence = industrial_evidence(
        tmp_path / "inputs",
        "live",
        recent=True,
        native=native,
        horizon=slots[-1],
        window_seconds=600,
    )
    tables, planted = _seven_positions(evidence, "production-3", extra_defects=((9, 15),))
    coverage_rows = [
        *evidence.manifest["coverage"],
        *(
            dict(row, origin=origin)
            for origin in planted["origins"]
            for row in evidence.manifest["coverage"]
            if row["origin"] == "AV23"
        ),
    ]
    config = read_json(Path(__file__).parents[3] / "config/customer_score.json")
    output = tmp_path / "published"

    class Clock(datetime):
        stamp = datetime(2026, 11, 1, 13, 30, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.stamp

    monkeypatch.setattr("app.gold.live_view.datetime", Clock)
    settings = Settings(
        data_root=tmp_path / "no-legacy-files",
        data_backend="gold",
        gold_root=output,
        customer_score_config_path=tmp_path / "nonexistent.json",
    )
    client = TestClient(create_app(settings))
    for slot in slots:
        coverage = []
        for row in coverage_rows:
            item = dict(
                row,
                live_until=(slot - timedelta(hours=27)).isoformat(),
                covered_until=slot.isoformat(),
            )
            coverage.append(item)
        current = save(
            evidence.root,
            dict(
                evidence.document,
                coverage=coverage,
                registry=planted["registry"],
                lines=planted["lines"],
                bundle={
                    **evidence.document["bundle"],
                    "catalog_composition": planted["composition"],
                },
                retry_closures=[
                    [
                        "production-0",
                        START.isoformat(),
                        (START + timedelta(hours=1)).isoformat(),
                        (START + timedelta(hours=1)).isoformat(),
                    ]
                ],
            ),
            tables,
            window_seconds=600,
            reuse=evidence,
        )
        result = run(
            current.root,
            output,
            confirmed_input=current,
            bundle=bundle(),
            config=config,
            cutoff=slot,
            environment="test",
            plant="AV",
            lane="live",
            current_slot_seconds=600,
            mia_reference_mode="live",
        )
        assert result["status"] == "PUBLISHED"
        published = Snapshot.open(output, require_gold_contract=True)
        scores = [row for row in published.rows("quality_scores") if row["corte"] == slot]
        assert len(scores) == 7
        assert len({(row["id_produccion"], row["inicio"]) for row in scores}) == 7
        recovered = [
            row
            for row in published.rows("quality_scores")
            if row["id_produccion"] == "production-0" and row["inicio"] == START
        ]
        assert len(recovered) == 1
        ready_values = [
            row
            for row in published.rows("mia_reference_values")
            if row["estado"] == "READY" and row["codigo_defecto"] in {"1", "9"}
        ]
        assert {row["codigo_defecto"] for row in ready_values} == {"1"}
        assert 4.0 not in {row["media_percent"] for row in ready_values}
        assert 4.4 not in {row["media_percent"] for row in ready_values}
        for score in scores:
            details = [
                row
                for row in published.rows("mia_score_details")
                if row["id_resultado"] == score["id_resultado"]
            ]
            for detail in details:
                assert detail["codigo_defecto"] == "1"
                assert detail["rechazos"] == 40
                assert detail["inspeccionadas"] == 1000
                assert detail["current_percent"] == 4.0
                assert detail["historical_mean_percent"] == 1.0
        body = client.get("/api/live/scores").json()
        delivered = [
            row
            for hour in body["hours"]
            for row in hour["results"]
            if row["cutoff"] == slot.isoformat()
        ]
        assert len(delivered) == 7
        for row in delivered:
            assert row["total_penalty"] is None
            assert "LISTA_RECH_BASE_MISSING" not in (row["reason"] or "")
            if "MIA" not in row["contributions"]:
                assert row["component_states"]["MIA"] == "WAITING_DEPENDENCY"


def test_stale_mia_conflict_recovers_after_leaving_live_without_new_measurements(
    tmp_path, monkeypatch
):
    from ingesta_delta_lake import associations

    from app.gold.common import read_json
    from app.gold.evidence import attribution
    from app.gold.live_hours import recover_closures

    close = CUTOFF - timedelta(hours=1)
    start = close - timedelta(hours=1)
    later = close + timedelta(hours=9, minutes=10)
    monkeypatch.setenv("FENIX_LIVE_T0", start.isoformat())
    base = industrial_evidence(
        tmp_path / "inputs",
        "live",
        recent=True,
        native=associations,
        horizon=later,
        window_seconds=600,
    )
    tables = {r["name"]: base.table(r["name"], max_rows=100000) for r in base.document["tables"]}
    events = tables["LISTA_AR"].to_pylist()
    events.append(
        dict(events[-1], MODELO="2007/242", FECHA_ON=close - timedelta(minutes=10), FECHA_OFF=close)
    )
    tables["LISTA_AR"] = pa.Table.from_pylist(events, schema=tables["LISTA_AR"].schema)
    doc = {k: v for k, v in base.document.items() if k not in {"tables", "schema_id"}}
    tables.update(attribution(doc, tables))
    decisions = tables["observation_assignments"]
    fixed = decisions.to_pylist()
    affected = [
        r
        for r in fixed
        if r["source_family"] in ("LISTA_DEFECTOS", "LISTA_RECH")
        and r["productions"] == ["production-3"]
    ]
    assert len(affected) == 2 and all(r["status"] == "ASSIGNED" for r in affected)
    assert any(
        r["source_family"] == "LISTA_AR" and r["status"] == "PENDING_PRODUCTION" for r in fixed
    )
    # Pin the legacy decisions only. Silver rows are identical in both publications.
    tables["observation_assignments"] = pa.Table.from_pylist(
        [
            dict(r, status="EVIDENCE_CONFLICT", productions=[], assignment_id=None)
            if r in affected
            else r
            for r in fixed
        ],
        schema=decisions.schema,
    )
    old = save(base.root, doc, tables, window_seconds=600)
    output = tmp_path / "published"
    options = dict(
        bundle=bundle(),
        config=read_json(Path(__file__).parents[3] / "config/customer_score.json"),
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    run(old.root, output, confirmed_input=old, cutoff=close, **options)
    before = Snapshot.open(output)
    partial = next(r for r in before.rows("quality_scores") if r["corte"] == close)
    assert not has_official_total(partial["formula_version"])
    conflicts = {
        r["scope_id"]
        for r in before.rows("publication_scope_status")
        if r["reason_code"] == "EVIDENCE_CONFLICT"
    }
    assert len(conflicts) == 2

    def retry(snapshot):
        return recover_closures(
            snapshot,
            doc["coverage"],
            (start, close),
            100000,
            prepare=lambda *args, **kw: None,
            dependency_changed=lambda *_: False,
            newest_first=True,
        )

    retries = retry(before)
    assert retries == [["production-3", start.isoformat(), close.isoformat(), close.isoformat()]]
    tables.update(attribution(doc, tables))
    corrected = save(
        base.root,
        dict(doc, retry_closures=retries, mia_attribution_rule=associations.MIA_ATTRIBUTION_RULE),
        tables,
        window_seconds=600,
        reuse=old,
    )
    run(corrected.root, output, confirmed_input=corrected, cutoff=later, **options)
    final = Snapshot.open(output)
    score = next(
        r for r in final.rows("quality_scores") if r["id_resultado"] == partial["id_resultado"]
    )
    assert has_official_total(score["formula_version"]) and score["total_penalty"] == 130.0
    assert [
        r["estado"]
        for r in final.rows("publication_scope_status")
        if r["scope_id"] == score["id_resultado"]
    ] == ["READY"]
    assert not retry(final)
