import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.gold.boundaries import derive
from app.gold.common import IntegrityError
from app.gold.metrics import Window, ar_bases, live_windows, mia_bases, zc_bases
from app.gold.references import population
from app.gold.schemas import make_table
from app.gold.scoring import calculate, paired_mia

START = datetime(2026, 10, 14, 10)
END = START + timedelta(hours=1)


def window():
    return Window("p", "HOUR", START, END, END)


def inspection(machine, value, minute=10, branch=1):
    return {
        "id_produccion": "p",
        "linea": "AV22",
        "ramal": branch,
        "codigo_maquina_inspeccion": machine,
        "periodo_inicio": START + timedelta(minutes=minute - 10),
        "periodo_fin": START + timedelta(minutes=minute),
        "inspeccionadas": value,
    }


def test_maximum_is_before_sum_and_after_machine_filter():
    rows = [inspection(1, 96), inspection(2, 89), inspection(1, 96, 20), inspection(1, 15, 10, 2)]
    assert mia_bases([], rows, window())["exposure"]["inspeccionadas"] == 207
    assert (
        mia_bases([], rows, window(), selection={"machine_codes": [2]})["exposure"][
            "inspeccionadas"
        ]
        == 89
    )


def test_unpaired_branch_is_excluded_even_when_the_same_defect_has_another_pair():
    paired = {
        **inspection(1, 1000),
        "rechazos": 20,
        "espacio_defecto": "fenix_mia",
        "codigo_defecto": "7",
    }
    loose = {**paired, "ramal": 2, "rechazos": 50}
    value = mia_bases([paired, loose], [inspection(1, 1000)], window())
    assert value["exposure"]["inspeccionadas"] == 1000
    assert value["rates"] == [
        {
            "espacio_defecto": "fenix_mia",
            "codigo_defecto": "7",
            "rechazos": 20,
            "inspeccionadas": 1000,
            "percent": 2.0,
        }
    ]
    both = mia_bases(
        [paired, loose],
        [inspection(1, 1000), inspection(1, 500, branch=2)],
        window(),
    )
    assert both["rates"][0]["rechazos"] == 70
    assert both["rates"][0]["inspeccionadas"] == 1500
    assert both["rates"][0]["percent"] == 70 / 1500 * 100


def test_defect_filter_never_filters_the_inspection_source():
    row = {
        **inspection(1, 96),
        "rechazos": 4,
        "espacio_defecto": "fenix_mia",
        "codigo_defecto": "1",
    }
    value = mia_bases([row], [inspection(1, 96)], window(), defect_codes={"other"})
    assert value["rates"] == []
    assert value["exposure"]["inspeccionadas"] == 96


def capacity():
    return [
        {
            "id_produccion": "p",
            "estado_capacidad": "CONFIRMED",
            "vigente_desde": START,
            "vigente_hasta": None,
            "cavidades_asignadas": 24,
        }
    ]


def event(start, end):
    return {
        "id_produccion": "p",
        "fecha_on": start,
        "fecha_off": end,
        "cavidad": "1A",
        "categoria": "Grave",
        "grupo_dar": "ovalizacion",
    }


def test_open_ar_contributes_45_minutes_without_fabricating_a_close():
    row = event(START + timedelta(minutes=15), None)
    value = ar_bases([row], capacity(), window())
    assert row["fecha_off"] is None
    assert value["exposure"]["tiempo_disponible_us"] == 1440 * 60_000_000
    assert (
        next(r for r in value["amounts"] if r["ambito"] == "CATEGORY")["tiempo_afectado_us"]
        == 45 * 60_000_000
    )


def test_event_source_scores_three_hours_from_one_open_close_without_periodic_files():
    from types import SimpleNamespace

    from app.gold.pipeline import _coverage_ready

    source = dict(source="LISTA_AR", origin="AV21", estado="READY", ar_event_source=True)
    snapshot = SimpleNamespace(manifest={"coverage": [source]})
    production = dict(id_produccion="p", origen_fenix="AV21")
    row = event(START + timedelta(minutes=30), START + timedelta(hours=2, minutes=30))
    exposure = []
    for hour in range(4):
        left = START + timedelta(hours=hour)
        right = left + timedelta(hours=1)
        score_window = Window("p", "HOUR", left, right, right)
        assert _coverage_ready(snapshot, production, score_window, [], {"LISTA_AR"})
        amounts = ar_bases([row], capacity(), score_window)["amounts"]
        exposure.append({r["ambito"]: r["tiempo_afectado_us"] // 60_000_000 for r in amounts})
    assert exposure == [
        {"CATEGORY": minutes, "DAR_GROUP": minutes, "DAR_TOTAL": minutes}
        for minutes in (30, 60, 30)
    ] + [{}]
    source["estado"] = "WAITING_INPUT"
    assert not _coverage_ready(snapshot, production, score_window, [], {"LISTA_AR"})


def test_ar_withdrawal_retains_mia_zc_values_and_original_mia_reference():
    from app.gold.scoring import has_official_total, without_ar

    old = dict(id_resultado="r", reference_id="pin-mia", total_penalty=46.1)
    components = [
        dict(componente="MIA", contribucion=2.1, peso=2.0),
        dict(componente="Grave", contribucion=40.0, peso=1.0),
        dict(componente="ZC", contribucion=4.0, peso=1.0),
    ]
    partial, retained = without_ar(old, components)
    assert retained == [components[0], components[2]]
    assert partial["reference_id"] == "pin-mia"
    assert partial["id_resultado"] == "r"
    assert partial["total_penalty"] == 6.1
    assert not has_official_total(partial["formula_version"])
    assert old["total_penalty"] == 46.1


def test_an_unresolved_non_dar_event_only_blocks_its_aql_category():
    row = {**event(START, None), "cavidad": "99Z", "grupo_dar": None}
    result = ar_bases([row], capacity(), window(), independent=True)
    assert result["pending_by_component"] == {"Grave": "AR_MOULD_IDENTITY_PENDING"}
    assert not result["amounts"]


def test_ar_on_the_outgoing_hot_zone_stops_at_the_accredited_zone_end():
    hot_end = START + timedelta(minutes=3)
    old = {"fecha_inicio_zf": START - timedelta(days=1), "fecha_fin_zc": hot_end}
    row = {**event(START, None), "zona": "ZC"}
    result = ar_bases([row], capacity(), window(), production=old)
    assert result["amounts"][0]["tiempo_afectado_us"] == 3 * 60_000_000


def test_overlap_is_union_and_closure_recalculates_without_extra_event():
    rows = [
        event(START, START + timedelta(minutes=30)),
        event(START + timedelta(minutes=20), START + timedelta(minutes=50)),
    ]
    value = ar_bases(rows, capacity(), window())
    assert (
        next(r for r in value["amounts"] if r["ambito"] == "CATEGORY")["tiempo_afectado_us"]
        == 50 * 60_000_000
    )
    assert len(rows) == 2


@pytest.mark.parametrize("origin", ["AV31", "AV32"])
def test_detached_moulds_count_by_episode_and_keep_the_capacity(origin):
    production = {"planta": "AIALA", "origen_fenix": origin, "codigo_modelo_botella": "2939/577"}
    detached = {
        **event(START, None),
        "origen_fenix": origin,
        "zona": "ZF",
        "codigo_defecto": "331",
        "cavidad": "99Z",
    }
    rows = [{**detached, "molde": m} for m in (3, 11, 20)]
    rows[-1] = {**rows[-1], "codigo_defecto": "255", "grupo_dar": None}
    rows.append({**rows[0], "fecha_on": START + timedelta(minutes=15), "grupo_dar": "other"})
    result = ar_bases(rows, capacity(), window(), production=production)
    minutes = {
        (r["ambito"], r["codigo_ambito"]): r["tiempo_afectado_us"] / 60_000_000
        for r in result["amounts"]
    }
    assert result["exposure"]["tiempo_disponible_us"] == 1440 * 60_000_000
    assert minutes == {
        ("CATEGORY", "Grave"): 180,
        ("DAR_GROUP", "ovalizacion"): 120,
        ("DAR_GROUP", "other"): 45,
        ("DAR_TOTAL", "DAR"): 120,
    }
    assert (
        ar_bases(rows[:2], capacity(), window(), production=production)["amounts"][0][
            "tiempo_afectado_us"
        ]
        == 120 * 60_000_000
    )


@pytest.mark.parametrize(
    ("cavity", "reason"),
    [
        (None, "AR_CAVITY_UNRESOLVED"),
        ("", "AR_CAVITY_UNRESOLVED"),
        ("-", "AR_CAVITY_UNRESOLVED"),
        ("99Z", "AR_MOULD_IDENTITY_PENDING"),
    ],
)
def test_missing_ar_identity_remains_pending(cavity, reason):
    with pytest.raises(IntegrityError) as error:
        ar_bases([{**event(START, None), "cavidad": cavity}], capacity(), window())
    assert error.value.code == reason


def test_accredited_cavity_change_and_conflicting_tandem_assignment():
    from app.gold.ar_units import conflicts, record_episode

    production = {"planta": "AIALA", "origen_fenix": "AV31", "codigo_modelo_botella": "2939/577"}
    detached = {
        **event(START, START + timedelta(minutes=30)),
        "origen_fenix": "AV31",
        "zona": "ZF",
        "codigo_defecto": "331",
        "cavidad": "99Z",
        "molde": 3,
    }
    physical = {**detached, "cavidad": "1A", "fecha_off": START + timedelta(minutes=45)}
    result = ar_bases([detached, physical], capacity(), window(), production=production)
    assert result["amounts"][0]["tiempo_afectado_us"] == 45 * 60_000_000
    other = {**detached, "id_produccion": "q"}
    episodes = {}
    record_episode(episodes, detached, production)
    record_episode(episodes, other, {**production, "codigo_modelo_botella": "1358/242"})
    assert not conflicts(episodes)
    record_episode(episodes, other, production)
    with pytest.raises(IntegrityError) as error:
        ar_bases(
            [detached], capacity(), window(), production=production, conflicts=conflicts(episodes)
        )
    assert error.value.code == "AR_MOULD_ATTRIBUTION_PENDING"


def test_capacity_gap_is_pending_not_inferred_from_mia():
    rows = capacity()
    rows[0]["vigente_desde"] = START + timedelta(minutes=1)
    with pytest.raises(IntegrityError, match="gap"):
        ar_bases([], rows, window())


def test_shared_wheel_counts_once_even_if_join_repeats_the_measurement():
    row = {
        "id_observacion": "physical",
        "origen_fenix": "AV32",
        "id_maquina_contador": 32,
        "periodo_inicio": START,
        "periodo_fin": START + timedelta(minutes=10),
        "rueda": 90,
        "teorico_total": 100,
    }
    result = zc_bases([row, row], window(), {"physical"})
    assert result[0]["rueda"] == 90
    assert result[0]["teoricos"] == 100
    assert result[0]["muestras"] == 1


def test_same_model_history_wins_even_if_it_has_fewer_than_three_samples():
    target = {"id_produccion": "p", "codigo_modelo_botella": "1000/100"}
    candidates = [
        {
            "id_produccion": "q",
            "codigo_modelo_botella": "1000/100",
            "estado_produccion": "CLOSED",
            "estado_dato": "VALID",
        },
        {
            "id_produccion": "r",
            "codigo_modelo_botella": "2000/200",
            "estado_produccion": "CLOSED",
            "estado_dato": "VALID",
        },
    ]
    result = population(target, candidates, {})
    assert result[0] == "MODEL"
    assert [p["id_produccion"] for p in result[2]] == ["q"]


def test_live_point_is_partial_and_summary_identity_does_not_change_with_cutoff():
    values = live_windows("p", datetime(2026, 10, 14, 12, 35))
    assert len(values) == 8
    assert values[-1].start == datetime(2026, 10, 14, 11)
    assert values[-1].cutoff == datetime(2026, 10, 14, 11, 35)
    a = Window("p", "PRODUCTION", START, END, END)
    b = Window("p", "PRODUCTION", START, END + timedelta(hours=1), END + timedelta(hours=1))
    assert a.identity == b.identity


def test_all_components_publish_together_and_missing_profile_publishes_nothing():
    config = json.loads(
        (Path(__file__).resolve().parents[3] / "config/customer_score.json").read_text()
    )
    m = mia_bases([], [inspection(1, 100)], window())
    a = ar_bases([], capacity(), window())
    z = [{"rueda": 90, "teoricos": 100, "muestras": 1, "id_base_zc": "wheel"}]
    ref = {"values": [], "sets": [{"reference_id": "reference"}]}
    args = dict(
        mia=m,
        ar=a,
        zc=z,
        reference=ref,
        config=config,
        config_id="c",
        coverage_ready=True,
        calculation_time=END,
    )
    result = calculate(window(), profile_confirmed=True, **args)
    assert result.pending == ()
    assert result.tables["quality_scores"][0]["total_penalty"] == 5.0
    for name, rows in result.tables.items():
        make_table(name, rows)
    waiting = calculate(window(), profile_confirmed=False, **args)
    assert waiting.tables == {}
    assert "MODEL_SEGMENT_DAR_PROFILE_PENDING" in waiting.pending


@pytest.mark.parametrize(
    ("blocked", "expected"),
    [
        ({"AR": "AR_SOURCE_COVERAGE_PENDING"}, {"MIA", "ZC"}),
        (
            {"MIA": "MIA_SOURCE_COVERAGE_PENDING"},
            {"Critico", "Grave", "Mayor", "Menor", "Leve", "DAR", "ZC"},
        ),
        ({"ZC": "ZC_NOT_APPLICABLE"}, {"MIA", "Critico", "Grave", "Mayor", "Menor", "Leve", "DAR"}),
        ({"AR": "AR_SOURCE_COVERAGE_PENDING", "ZC": "ZC_SOURCE_COVERAGE_PENDING"}, {"MIA", "ZC"}),
    ],
)
def test_independent_components_have_an_unclassified_partial_result(blocked, expected):
    from app.gold.contracts import validate

    config = json.loads(
        (Path(__file__).resolve().parents[3] / "config/customer_score.json").read_text()
    )
    m = mia_bases([], [inspection(1, 100)], window())
    a = ar_bases([], capacity(), window())
    result = calculate(
        window(),
        mia=m,
        ar=a,
        zc=[{"rueda": 90, "teoricos": 100, "muestras": 1, "id_base_zc": "wheel"}],
        reference={"values": [], "sets": []},
        config=config,
        config_id="c",
        profile_confirmed=True,
        coverage_ready=True,
        calculation_time=END,
        component_coverage=blocked,
    )
    if "ZC_NOT_APPLICABLE" in blocked.values():
        assert result.pending == ()
        assert result.not_applicable == ("ZC_NOT_APPLICABLE",)
        assert result.tables["quality_scores"][0]["estado_interpretacion"] == "good"
    else:
        assert set(blocked.values()) <= set(result.pending)
        assert result.tables["quality_scores"][0]["estado_interpretacion"] == "partial"
    assert {r["componente"] for r in result.tables["quality_score_components"]} == expected
    validate(result.tables)


def test_pending_delivery_publishes_only_observed_ar_and_zc_with_a_basis():
    config = json.loads(
        (Path(__file__).resolve().parents[3] / "config/customer_score.json").read_text()
    )
    args = dict(
        mia=mia_bases([], [], window()),
        ar=ar_bases([event(START, END)], capacity(), window()),
        reference={"values": [], "sets": []},
        config=config,
        config_id="c",
        profile_confirmed=True,
        coverage_ready=True,
        calculation_time=END,
        component_coverage={"AR": "AR_SOURCE_COVERAGE_PENDING", "ZC": "ZC_SOURCE_COVERAGE_PENDING"},
    )
    zc = [{"rueda": 100, "teoricos": 100, "muestras": 1, "id_base_zc": "wheel"}]
    measured = calculate(window(), zc=zc, **args)
    assert {row["componente"] for row in measured.tables["quality_score_components"]} == {
        "Grave",
        "DAR",
        "ZC",
    }
    assert measured.tables["quality_scores"][0]["estado_interpretacion"] == "partial"
    missing = calculate(window(), zc=[], **args)
    assert {row["componente"] for row in missing.tables["quality_score_components"]} == {
        "Grave",
        "DAR",
    }
    assert "ZC_THEORETICAL_BASE_MISSING" in missing.pending


def test_late_lista_rech_needs_the_denominator_of_the_same_physical_sample():
    inspection_row = inspection(1, 96)
    row = {**inspection_row, "rechazos": 4, "espacio_defecto": "fenix_mia", "codigo_defecto": "1"}
    wrong_slot = mia_bases([row], [inspection(1, 96, 20)], window())
    matched = mia_bases([row], [inspection_row], window())
    assert not paired_mia(wrong_slot, [row], window())
    assert paired_mia(matched, [row], window())
    assert not paired_mia(mia_bases([], [inspection_row], window()), [], window())


def test_physical_override_requires_independent_evidence_and_rejects_overlap():
    old = {
        "id_produccion": "old",
        "origen_fenix": "AV32",
        "ID_MAQUINA": 11,
        "fecha_inicio_zc": datetime(2026, 10, 1, 6),
        "fecha_fin_zf": None,
    }
    new = {**old, "id_produccion": "new", "fecha_inicio_zc": datetime(2026, 10, 14, 6, 23)}
    hot = [
        {
            "origen_fenix": "AV32",
            "id": 1,
            "id_maquina_fenix": 11,
            "fecha": datetime(2026, 10, 14, 6, 50),
            "seccion": 12,
            "cavidad": "F",
            "molde": 35,
        }
    ]
    link = {
        "origen_fenix": "AV32",
        "id_maquina_fenix": 11,
        "molde": 35,
        "cavidad": "12F",
        "id_produccion": "old",
        "vigente_desde": datetime(2026, 10, 1),
        "vigente_hasta": None,
    }
    values, pending = derive([old, new], hot, [link])
    assert not pending
    assert next(r for r in values if r["id_produccion"] == "new")["start"] == datetime(
        2026, 10, 14, 6, 50
    )
    approximate, _ = derive([old, new], hot, [])
    assert (
        next(r for r in approximate if r["id_produccion"] == "new")["physical_result"]
        == "INCONCLUSIVE"
    )
    _, pending = derive([old, new], hot, [link, {**link, "id_produccion": "new"}])
    assert pending


def test_capacity_late_close_updates_revision_but_not_identity():
    from app.gold.context import capacity_revisions

    old = {"id_capacidad": "same", "vigente_hasta": None, "revision": 1}
    closed = {"id_capacidad": "same", "vigente_hasta": END, "revision": 1}
    result = capacity_revisions([closed], [old])[0]
    assert result["id_capacidad"] == old["id_capacidad"]
    assert result["revision"] == 2
    assert capacity_revisions([{**result, "revision": 1}], [result])[0]["revision"] == 2


def test_ar_missing_category_is_explained_and_top_code_is_preserved():
    from app.gold.common import PendingBasis

    row = {**event(START, END), "codigo_defecto": "53"}
    assert ar_bases([row], capacity(), window())["top_defects"]["Grave"] == "53"
    row["categoria"] = None
    with pytest.raises(PendingBasis) as error:
        ar_bases([row], capacity(), window())
    assert error.value.code == "AR_CATEGORY_UNRESOLVED"


def test_live_mia_without_denominator_publishes_other_evaluated_components():
    from app.gold.contracts import validate
    from app.gold.scoring import LIVE_PARTIAL_MIA_FORMULA

    config = json.loads(
        (Path(__file__).resolve().parents[3] / "config/customer_score.json").read_text()
    )
    result = calculate(
        window(),
        mia=mia_bases([], [], window()),
        ar=ar_bases([], capacity(), window()),
        zc=[{"rueda": 90, "teoricos": 100, "muestras": 1, "id_base_zc": "wheel"}],
        reference={"values": [], "sets": []},
        config=config,
        config_id="c",
        profile_confirmed=True,
        coverage_ready=True,
        calculation_time=END,
        live_mia=True,
    )

    score = result.tables["quality_scores"][0]
    components = result.tables["quality_score_components"]
    assert result.pending == ("LISTA_RECH_BASE_MISSING",)
    assert score["formula_version"] == LIVE_PARTIAL_MIA_FORMULA
    assert score["reference_id"] is None
    assert score["evaluated_weight"] == sum(row["peso"] for row in components)
    assert len(components) == 7 and all(row["componente"] != "MIA" for row in components)
    validate(result.tables)


def test_one_missing_mia_reference_keeps_the_calculable_defect():
    from app.gold.contracts import validate

    config = json.loads(
        (Path(__file__).resolve().parents[3] / "config/customer_score.json").read_text()
    )
    base = inspection(1, 1000)
    known = {**base, "rechazos": 20, "espacio_defecto": "fenix_mia", "codigo_defecto": "7"}
    unknown = {**known, "codigo_defecto": "9", "rechazos": 50}
    reference = {
        "sets": [{"reference_id": "reference"}],
        "values": [
            {
                "espacio_defecto": "fenix_mia",
                "codigo_defecto": "1:7",
                "estado": "READY",
                "media_percent": 1.0,
                "sigma_percent": 1.0,
                "muestras": 4,
            },
            {
                "espacio_defecto": "fenix_mia",
                "codigo_defecto": "9",
                "estado": "WAITING_INPUT",
                "media_percent": None,
                "sigma_percent": None,
                "muestras": 0,
            },
        ],
    }
    result = calculate(
        window(),
        mia=mia_bases([known, unknown], [base], window()),
        ar=ar_bases([], capacity(), window()),
        zc=[{"rueda": 90, "teoricos": 100, "muestras": 1, "id_base_zc": "wheel"}],
        reference=reference,
        config=config,
        config_id="c",
        profile_confirmed=True,
        coverage_ready=True,
        calculation_time=END,
        component_coverage={},
    )
    details = result.tables["mia_score_details"]
    mia = next(
        row for row in result.tables["quality_score_components"] if row["componente"] == "MIA"
    )
    assert [row["codigo_defecto"] for row in details] == ["7"]
    assert details[0]["current_percent"] == 2.0
    assert details[0]["historical_mean_percent"] == 1.0
    assert details[0]["z_score"] == 1.0
    assert details[0]["score"] == 0.8
    assert details[0]["contribucion"] == 0.8
    assert mia["score"] == 0.8
    assert mia["contribucion"] == 0.8
    assert "MIA_REFERENCE_PENDING:9" in result.pending
    assert "MIA_REFERENCE_PENDING:7" not in result.pending
    assert result.tables["quality_scores"][0]["formula_version"].startswith(
        "shared-score-partial-v2:"
    )
    assert "MIA" in result.tables["quality_scores"][0]["formula_version"]
    validate(result.tables)


def test_capacity_uses_both_accredited_machine_validities():
    from app.gold.context import capacity as capacity_timeline

    middle = START + timedelta(minutes=30)
    production = {
        "id_produccion": "p",
        "origen_fenix": "AV23",
        "id_zc_raiz": 1633,
        "id_maquina_fenix": 6,
        "fecha_inicio_operativo_zc": START,
        "fecha_fin_zf": END,
    }
    parameters = [
        {
            "id": "MP9",
            "origen_fenix": "AV23",
            "id_cambio_modelo": 1633,
            "fecha_on": START,
            "fecha_off": None,
            "num_secciones": 12,
        }
    ]
    machines = [
        {"id_maquina_fenix": 6, "vigente_desde": START, "vigente_hasta": middle, "id_gotas": 2},
        {"id_maquina_fenix": 6, "vigente_desde": middle, "vigente_hasta": None, "id_gotas": 3},
    ]
    drops = [{"id_gotas": i, "valor": i} for i in (2, 3)]
    capacities, pending = capacity_timeline([production], parameters, machines, drops)
    assert pending == []
    assert (
        ar_bases([], capacities, window(), production=production)["exposure"][
            "tiempo_disponible_us"
        ]
        == (24 * 30 + 36 * 30) * 60_000_000
    )
    with pytest.raises(IntegrityError, match="does not cover"):
        ar_bases([], capacities[:1], window(), production=production)
    # The ZF boundary can be independently accredited before the operative
    # ZC check. The parameters and physical machine are valid throughout.
    production.update(fecha_inicio_operativo_zc=middle, fecha_inicio_zf=START)
    recovered, pending = capacity_timeline([production], parameters, machines, drops)
    assert not pending
    assert recovered == capacities


def test_day_of_live_cuts_keeps_numeric_subtotals_when_late_evidence_closes_the_hour():
    from app.gold.scoring import has_official_total

    config = json.loads(
        (Path(__file__).resolve().parents[3] / "config/customer_score.json").read_text()
    )
    expected = {
        "MIA": 0.0,
        "Critico": 0.0,
        "Grave": 0.0,
        "Mayor": 0.0,
        "Menor": 0.0,
        "Leve": 0.0,
        "DAR": 0.0,
        "ZC": 5.0,
    }
    for hour in range(24):
        start = START + timedelta(hours=hour)
        end = start + timedelta(hours=1)
        for step in range(1, 7):
            cut = start + timedelta(minutes=10 * step)
            for position in range(7):
                production = str(position)
                w = Window(production, "HOUR", start, end, cut)
                inspected = dict(
                    inspection(1, 1_000),
                    id_produccion=production,
                    periodo_inicio=start,
                    periodo_fin=cut,
                )
                assigned = dict(capacity()[0], id_produccion=production, vigente_desde=start)
                arguments = dict(
                    mia=mia_bases([], [inspected], w),
                    ar=ar_bases([], [assigned], w),
                    zc=[dict(rueda=90, teoricos=100, muestras=1, id_base_zc="wheel")],
                    reference={"values": [], "sets": []},
                    config=config,
                    config_id="c",
                    profile_confirmed=True,
                    coverage_ready=True,
                    calculation_time=cut,
                )
                for missing in (True, False) if step == 6 else (False,):
                    result = calculate(
                        w,
                        component_coverage=(
                            {"ZC": "ZC_SOURCE_COVERAGE_PENDING"} if missing else {}
                        ),
                        **arguments,
                    )
                    score = result.tables["quality_scores"][0]
                    assert {
                        row["componente"]: row["contribucion"]
                        for row in result.tables["quality_score_components"]
                    } == expected
                    assert score["total_penalty"] == 5.0
                    assert has_official_total(score["formula_version"])


def test_local_certificates_override_only_the_global_veto():
    config = json.loads(
        (Path(__file__).resolve().parents[3] / "config/customer_score.json").read_text()
    )
    args = dict(
        mia=mia_bases([], [inspection(1, 100)], window()),
        ar=ar_bases([], capacity(), window()),
        zc=[dict(rueda=90, teoricos=100, muestras=1, id_base_zc="wheel")],
        reference={"values": [], "sets": [{"reference_id": "reference"}]},
        config=config,
        config_id="c",
        profile_confirmed=True,
        calculation_time=END,
    )
    original = calculate(window(), coverage_ready=True, **args)
    local = calculate(window(), coverage_ready=False, component_coverage={}, **args)
    assert not local.pending and local.tables == original.tables
    assert len(local.tables["quality_score_components"]) == 8
    assert local.tables["quality_scores"][0]["total_penalty"] == 5.0
    assert calculate(window(), coverage_ready=False, **args).tables == {}
    partial = calculate(
        window(),
        coverage_ready=False,
        component_coverage={"ZC": "ZC_SOURCE_COVERAGE_PENDING"},
        **args,
    )
    assert len(partial.tables["quality_score_components"]) == 8
    assert partial.pending == ()
    assert partial.tables["quality_scores"][0]["estado_interpretacion"] != "partial"
    assert partial.tables["quality_scores"][0]["formula_version"] == "shared-score-math-v1"
