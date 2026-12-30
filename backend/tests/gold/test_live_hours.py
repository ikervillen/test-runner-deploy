from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.dataset as ds

from app.gold.live_hours import (
    mp9_ownership_changes,
    priority_band,
    reason_names,
    recover_closures,
    resolved_ar_reviews,
    retry_closures,
)
from app.gold.live_view import _project
from app.gold.metrics import Window

START = datetime(2026, 11, 24, 14)
END = START + timedelta(hours=1)
LATER = END + timedelta(minutes=10)


def prod(identity, finish=None):
    return dict(
        id_produccion=identity,
        origen_fenix="AV31",
        linea="AV31",
        id_maquina_fenix=31,
        fecha_inicio_zc=START - timedelta(hours=1),
        fecha_fin_zf=finish,
    )


def test_recovery_merges_ar_and_pending_newest_first_and_pages_through_shift_boundary():
    from app.gold.independent_inputs import _newest_closures, _recovery_page

    def closure(identity, hours):
        left = START - timedelta(hours=hours)
        right = left + timedelta(hours=1)
        return [identity, left.isoformat(), right.isoformat(), right.isoformat()]

    pending = [closure("b", 9), closure("a", 9), closure("c", 17)]
    revised = [closure("b", 9), closure("a", 8)]
    rows = _newest_closures([*pending, *revised])
    assert rows == [revised[1], pending[1], pending[0], pending[2]]
    page, after = _recovery_page(rows, 2)
    assert _newest_closures([*pending, *revised], after=after) == rows[2:]
    assert _newest_closures(pending, scheduled=page) == rows[2:]
    # The hour just outside the dashboard must not wait for the T0 sweep.
    old = START - timedelta(days=2)
    exhausted = dict(
        start=old.isoformat(), before=old.isoformat(), end=(START - timedelta(hours=1)).isoformat()
    )
    state, bounds = priority_band(
        exhausted,
        first_hour=old,
        current_hour=START,
        previous_cut=START,
        cutoff=START + timedelta(minutes=10),
        slot_seconds=600,
        changed=True,
    )
    assert state["end"] == START.isoformat()
    assert bounds[1] == START and "after" not in state


def test_recovery_only_page_skips_the_final_live_close_but_keeps_real_revisions():
    snapshot = FixtureSnapshot(
        {
            "productions": [prod("complete"), prod("waiting")],
            "publication_scope_status": [
                scope("complete", END),
                scope("waiting", END, "AR_SOURCE_COVERAGE_PENDING"),
            ],
        }
    )
    coverage = [dict(source="LISTA_AR", origin="AV31", estado="READY")]
    closed = []
    assert (
        retry_closures(snapshot, coverage, END, 100, closed=closed, ar_only=True, same_cut=True)
        == []
    )
    assert closed == [scope("complete", END)["scope_id"]]
    closed.clear()
    rows = retry_closures(
        snapshot,
        coverage,
        END,
        100,
        closed=closed,
        ar_only=True,
        same_cut=True,
        ar_changed=lambda row, _: row["id_produccion"] == "complete",
    )
    assert [r[0] for r in rows] == ["complete"]
    assert not closed


def scope(identity, cutoff, reason=None):
    return dict(
        scope_id=Window(identity, "HOUR", START, END, cutoff).identity,
        id_produccion=identity,
        period_start=START,
        period_end=cutoff,
        reason_code=reason,
        estado="WAITING_DEPENDENCY" if reason else "READY",
        source="quality_scores",
    )


class FixtureSnapshot:
    publication_id = "a" * 64

    def __init__(self, tables):
        self.manifest = {"created_at": "2026-11-24T14:05:00+00:00"}
        self.tables = tables

    def rows(self, name, *, expression, **options):
        return (
            ds.dataset(pa.Table.from_pylist(self.tables[name]))
            .to_table(filter=expression)
            .to_pylist()
        )


def test_retry_keeps_independent_components_when_zc_is_unavailable():
    early = START + timedelta(minutes=25)
    snapshot = FixtureSnapshot(
        {
            "productions": [prod("ready"), prod("waiting"), prod("outgoing", early)],
            "publication_scope_status": [
                scope("ready", END),
                scope("waiting", END, "SOURCE_COVERAGE_PENDING"),
                scope("outgoing", early, "SOURCE_COVERAGE_PENDING"),
            ],
        }
    )
    sources = ["LISTA_RECH", "LISTA_DEFECTOS", "LISTA_AR", "CONT_ZC"]
    coverage = [
        dict(
            source=name,
            origin="AV31",
            estado="READY",
            covered_from=START.isoformat(),
            covered_until=LATER.isoformat(),
        )
        for name in sources
    ]
    assert retry_closures(snapshot, [], LATER, 100) == []
    recovered = {item[0]: item[3] for item in retry_closures(snapshot, coverage, LATER, 100)}
    assert recovered == {"outgoing": early.isoformat(), "waiting": END.isoformat()}
    assert retry_closures(snapshot, coverage[:-1], LATER, 100) == retry_closures(
        snapshot, coverage, LATER, 100
    )


def test_older_published_partial_with_coverage_reason_is_retried_once():
    snapshot = FixtureSnapshot(
        {
            "productions": [prod("partial"), prod("other")],
            "publication_scope_status": [
                dict(scope("partial", END, "MIA_SOURCE_COVERAGE_PENDING"), estado="READY"),
                scope("other", END),
            ],
        }
    )
    later = END + timedelta(hours=9)
    bounds = (START, END)
    coverage = [
        dict(source=f, origin="AV31", estado="READY")
        for f in ("LISTA_RECH", "LISTA_DEFECTOS", "LISTA_AR", "CONT_ZC")
    ]
    assert retry_closures(snapshot, coverage, later, 100, older=bounds) == [
        ["partial", START.isoformat(), END.isoformat(), END.isoformat()]
    ]
    snapshot.tables["publication_scope_status"][0]["reason_code"] = "LISTA_RECH_BASE_MISSING"
    assert not retry_closures(snapshot, coverage, later, 100, older=bounds)


def test_older_ar_waits_for_a_changed_dependency_and_retains_the_original_cut():
    original = START + timedelta(minutes=27, seconds=42)
    snapshot = FixtureSnapshot(
        {
            "productions": [prod("outgoing", original)],
            "publication_scope_status": [scope("outgoing", original, "AR_CAVITY_UNRESOLVED")],
        }
    )
    later = END + timedelta(hours=9)
    coverage = [dict(source="LISTA_AR", origin="AV31", estado="READY")]
    options = {"older": (START, END)}
    assert not retry_closures(
        snapshot, coverage, later, 100, ar_changed=lambda *_: False, **options
    )
    assert retry_closures(
        snapshot, coverage, later, 100, ar_changed=lambda *_: True, **options
    ) == [["outgoing", START.isoformat(), END.isoformat(), original.isoformat()]]


def test_last_outage_priority_has_no_seven_hour_ceiling_and_resumes_a_fixed_slice():
    before_outage = datetime(2026, 12, 9, 8, 40)
    resumed = datetime(2026, 12, 10, 15, 20)
    end = resumed.replace(minute=0)
    args = dict(first_hour=START, current_hour=end, cutoff=resumed, slot_seconds=600, changed=True)
    state, bounds = priority_band(
        {"start": START.isoformat(), "end": START.isoformat()},
        previous_cut=before_outage,
        **args,
    )
    assert state["start"] == "2026-12-09T08:00:00"
    assert bounds == (end - timedelta(hours=4), end)
    moment = "2026-12-10T11:00:00"
    state.update(before=moment, after=["2026-12-10T08:00:00", "AV31A"], blocked=True)
    next_state, next_bounds = priority_band(state, previous_cut=resumed, **args)
    assert next_state["after"] == state["after"]
    assert next_bounds == (end - timedelta(hours=8), end - timedelta(hours=4))
    state["before"] = state["start"]
    assert priority_band(state, previous_cut=resumed, **(args | {"changed": False}))[1] is None
    reopened, retry_bounds = priority_band(state, previous_cut=resumed, **args)
    assert retry_bounds == bounds and "after" not in reopened


def test_upgrade_prioritizes_recent_holes_when_the_jump_was_already_acknowledged():
    cutoff = datetime(2026, 12, 10, 15, 20)
    end = cutoff.replace(minute=0)
    state, bounds = priority_band(
        None,
        first_hour=START,
        current_hour=end,
        previous_cut=cutoff,
        cutoff=cutoff,
        slot_seconds=600,
        changed=False,
    )
    assert state["start"] == "2026-12-08T15:00:00"
    assert bounds == (end - timedelta(hours=4), end)


def test_recovery_finds_missing_and_partial_canonical_hours_with_ar_still_blocked():
    transition = START + timedelta(minutes=27, seconds=42)
    outgoing = dict(
        prod("outgoing", transition),
        fecha_inicio_operativo_zc=START - timedelta(hours=1),
        fecha_inicio_zf=START - timedelta(hours=1),
    )
    incoming = dict(
        prod("incoming"),
        fecha_inicio_operativo_zc=transition,
        fecha_inicio_zf=transition,
    )
    start = END + timedelta(hours=1)
    end = start + timedelta(hours=1)
    partial = Window("incoming", "HOUR", END, start, start)
    complete = Window("incoming", "HOUR", start, end, end)
    provisional = Window("outgoing", "HOUR", START, END, START + timedelta(minutes=10))
    snapshot = FixtureSnapshot(
        {
            "productions": [outgoing, incoming],
            "publication_scope_status": [
                dict(
                    scope("incoming", END, "LISTA_RECH_BASE_MISSING;AR_SOURCE_COVERAGE_PENDING"),
                    scope_id=partial.identity,
                    period_start=END,
                    period_end=start,
                )
            ],
            "quality_scores": [
                dict(id_resultado=w.identity, **w.key, formula_version=version)
                for w, version in (
                    (provisional, "shared"),
                    (partial, "shared-score-partial-v2:ZC"),
                    (complete, "shared"),
                )
            ],
        }
    )
    coverage = [
        dict(source=family, origin="AV31", estado="READY")
        for family in ("LISTA_RECH", "LISTA_DEFECTOS", "CONT_ZC")
    ]
    coverage.append(dict(source="LISTA_AR", origin="AV31", estado="WAITING_INPUT"))
    options = dict(prepare=lambda *args, **kwargs: None, dependency_changed=lambda _, c: c == "MIA")
    expected = [
        ["outgoing", START.isoformat(), END.isoformat(), transition.isoformat()],
        ["incoming", END.isoformat(), start.isoformat(), start.isoformat()],
    ]
    telemetry = {}
    assert (
        recover_closures(snapshot, coverage, (START, end), 100, telemetry=telemetry, **options)
        == expected
    )
    assert telemetry["eligible"] == 2
    assert telemetry["discarded"] == {"ALREADY_CLOSED": 1}
    # Both the outgoing truncated cut and the incoming partial hour check AR.
    # A pending coverage flag is re-evaluated even when only MIA changed.
    assert telemetry["silver"] == {"LISTA_AR:WAITING_INPUT": 2}
    for bounds, closure in zip(((START, END), (END, start)), expected, strict=True):
        individual = {}
        assert recover_closures(
            snapshot, coverage, bounds, 100, telemetry=individual, **options
        ) == [closure]
        assert individual["silver"] == {"LISTA_AR:WAITING_INPUT": 1}
    closed = {}
    assert not recover_closures(snapshot, coverage, (start, end), 100, telemetry=closed, **options)
    assert closed["silver"] == {}
    forced = recover_closures(snapshot, coverage, (start, end), 100, force=True, **options)
    assert forced == [["incoming", start.isoformat(), end.isoformat(), end.isoformat()]]
    assert (
        recover_closures(
            snapshot, coverage, (START, end), 100, after=[START.isoformat(), "outgoing"], **options
        )
        == expected[1:]
    )
    options["dependency_changed"] = lambda *_: False
    assert recover_closures(snapshot, coverage, (START, end), 100, **options) == expected[:1]
    assert not recover_closures(snapshot, coverage[-1:], (START, end), 100, **options)


def test_mia_reference_pending_closures_retry_from_the_industrial_start():
    window = Window("mia", "HOUR", START, END, END)
    snapshot = FixtureSnapshot(
        {
            "productions": [
                dict(
                    prod("mia"),
                    fecha_inicio_operativo_zc=START - timedelta(hours=1),
                    fecha_inicio_zf=START - timedelta(hours=1),
                )
            ],
            "publication_scope_status": [
                scope("mia", END, "MIA_REFERENCE_PENDING:9;MIA_SOURCE_COVERAGE_PENDING")
            ],
            "quality_scores": [
                dict(
                    id_resultado=window.identity,
                    **window.key,
                    formula_version="shared-score-partial-v2:AR,ZC",
                )
            ],
        }
    )
    coverage = [
        dict(source=family, origin="AV31", estado="READY")
        for family in ("LISTA_RECH", "LISTA_DEFECTOS", "CONT_ZC", "LISTA_AR")
    ]

    def changed(scope_row, component):
        return component == "MIA" and "MIA_REFERENCE_PENDING" in (
            scope_row.get("reason_code") or ""
        )

    assert recover_closures(
        snapshot,
        coverage,
        (START, END),
        100,
        prepare=lambda *args, **kwargs: None,
        dependency_changed=changed,
    ) == [["mia", START.isoformat(), END.isoformat(), END.isoformat()]]


def test_published_hour_with_every_term_is_recalculated_despite_open_coverage():
    window = Window("full", "HOUR", START, END, END)
    every = "Critico,DAR,Grave,Leve,MIA,Mayor,Menor,ZC"
    closure = [["full", START.isoformat(), END.isoformat(), END.isoformat()]]
    coverage = [
        dict(source=family, origin="AV31", estado="WAITING_INPUT")
        for family in ("LISTA_RECH", "LISTA_DEFECTOS", "CONT_ZC", "LISTA_AR")
    ]

    def recover(formula, reason, estado="WAITING_DEPENDENCY"):
        snapshot = FixtureSnapshot(
            {
                "productions": [
                    dict(prod("full"), fecha_inicio_operativo_zc=START - timedelta(hours=1))
                ],
                "publication_scope_status": [dict(scope("full", END, reason), estado=estado)],
                "quality_scores": [
                    dict(id_resultado=window.identity, **window.key, formula_version=formula)
                ],
            }
        )
        return recover_closures(
            snapshot,
            coverage,
            (START, END),
            100,
            prepare=lambda *args, **kwargs: None,
            dependency_changed=lambda *_: True,
        )

    partial = "shared-score-partial-v2:"
    assert recover(partial + every, "MIA_SOURCE_COVERAGE_PENDING") == closure
    without_zc = every.removesuffix(",ZC")
    assert recover(partial + without_zc, "ZC_NOT_APPLICABLE;AR_SOURCE_COVERAGE_PENDING") == closure
    # A missing term or reference still waits, and an official hour is not repeated.
    assert not recover(partial + without_zc, "ZC_SOURCE_COVERAGE_PENDING")
    assert not recover(partial + every, "MIA_REFERENCE_PENDING:9;MIA_SOURCE_COVERAGE_PENDING")
    assert not recover("shared-score-math-v1", None, estado="READY")


def test_only_exact_ar_reviews_with_acknowledged_event_facts_are_resolved():
    scope_rows = [
        dict(
            evidence_reference=identity,
            scope_id=f"scope-{identity}",
            source="LISTA_AR",
            origin="AV31",
            estado="WAITING_DEPENDENCY",
            reason_code="SOURCE_REVIEW",
        )
        for identity in ("accepted", "still_pending", "not_read")
    ]
    previous = FixtureSnapshot({"publication_scope_status": scope_rows})
    coverage = dict(source="LISTA_AR", origin="AV31", estado="READY", ar_event_source=True)
    snapshot = SimpleNamespace(manifest={"coverage": [coverage]})
    facts = [
        dict(id_observacion=identity, origen_fenix="AV31", id_produccion="p", fecha_on=START)
        for identity in ("accepted", "still_pending")
    ]
    store = SimpleNamespace(iter_rows=lambda _: iter(facts))
    pending = [dict(source="LISTA_AR", source_id="still_pending", estado="WAITING_DEPENDENCY")]
    assert resolved_ar_reviews(previous, snapshot, store, pending, 100, END) == [
        dict(scope_rows[0], estado="READY", reason_code=None, last_successful_discovery=END)
    ]
    coverage["estado"] = "WAITING_INPUT"
    assert not resolved_ar_reviews(previous, snapshot, store, pending, 100, END)


def test_previously_ready_close_is_revisited_only_with_new_ar_proof():
    snapshot = FixtureSnapshot(
        {
            "productions": [prod("ready")],
            "publication_scope_status": [scope("ready", END)],
        }
    )
    options = {"older": (START, END), "ar_changed": lambda *_: True}
    coverage = dict(source="LISTA_AR", origin="AV31", estado="WAITING_INPUT", ar_event_source=True)
    later = END + timedelta(hours=9)
    invalidations = []
    assert not retry_closures(snapshot, [coverage], later, 100, invalidate=invalidations, **options)
    assert invalidations == [
        [scope("ready", END)["scope_id"], "ready", "AV31", START.isoformat(), END.isoformat()]
    ]
    coverage["estado"] = "READY"
    assert retry_closures(snapshot, [coverage], later, 100, **options) == [
        ["ready", START.isoformat(), END.isoformat(), END.isoformat()]
    ]


def test_open_hour_publishes_only_the_subtotal_of_the_accredited_cut():
    current = Window("p", "HOUR", END, END + timedelta(hours=1), LATER)
    closed = Window("p", "HOUR", START, END, END)
    scores = [
        dict(
            id_resultado=w.identity,
            **w.key,
            total_penalty=value,
            normalized_score=value,
            estado_interpretacion="GOOD",
        )
        for w, value in ((closed, 0.0), (current, 123.0))
    ]
    q = SimpleNamespace(
        snapshot=FixtureSnapshot(
            {
                "quality_scores": scores,
                "quality_score_components": [
                    {"id_resultado": closed.identity, "componente": "MIA", "contribucion": 0.0},
                    {
                        "id_resultado": current.identity,
                        "componente": "Grave",
                        "contribucion": 123.0,
                    },
                ],
                "productions": [prod("p"), prod("ended", START - timedelta(minutes=5))],
                "publication_scope_status": [
                    scope("p", END),
                    dict(
                        scope("p", END),
                        scope_id=current.identity,
                        period_start=END,
                        period_end=LATER,
                    ),
                ],
            }
        ),
        max_rows=100,
        record_scan=lambda n: None,
    )
    view = _project(q, END, LATER.replace(tzinfo=UTC))
    assert len(view.hours) == 8 and view.hours[-1].state == "open"
    assert len(view.hours[-1].results) == 1
    opened = view.hours[-1].results[0]
    assert opened.cutoff == LATER
    assert opened.state == "complete" and opened.partial_subtotal is None
    assert opened.total_penalty == 123.0
    assert opened.contributions == {"Grave": 123.0}
    closed = view.hours[-2].results[0]
    assert closed.total_penalty == 0.0 and closed.state == "complete"
    assert closed.contributions == {"MIA": 0.0}
    assert [r.total_penalty for hour in view.hours for r in hour.results].count(123.0) == 1


def test_live_model_uses_pin_presences_for_tandem_and_model_change():
    def produce(identity, machine, model, began=START):
        return {
            **prod(identity),
            "id_maquina_fenix": machine,
            "fecha_inicio_zc": began,
            "codigo_modelo_botella": model,
        }

    def presence(identity, machine, begins, ends=None):
        return dict(
            id_asignacion=f"fenix-zc-presence:{identity}",
            id_produccion=identity,
            id_maquina_fenix=machine,
            linea="AV31",
            zona="ZC",
            estado_asignacion="CONFIRMED",
            vigente_desde=begins,
            vigente_hasta=ends,
        )

    transition = START + timedelta(minutes=5)
    snapshot = FixtureSnapshot(
        {
            "productions": [
                dict(
                    produce("old", 7, "AAA"),
                    fecha_inicio_zf=START,
                    estado_dato="VALID",
                    fecha_fin_zf=END + timedelta(minutes=5),
                ),
                dict(
                    produce("new", 7, "BBB", transition),
                    estado_dato="VALID",
                    fecha_inicio_zf=END + timedelta(minutes=5),
                ),
                produce("other", 8, "CCC"),
                produce("inactive", 4, "DDD"),
            ],
            "production_assignments": [
                presence("old", 7, START, transition),
                presence("new", 7, transition),
                presence("other", 8, START),
            ],
            "quality_scores": [
                dict(
                    id_resultado=w.identity,
                    **w.key,
                    total_penalty=1.0,
                    normalized_score=1.0,
                    estado_interpretacion="GOOD",
                )
                for w in [Window("old", "HOUR", START, END, END)]
            ],
            "publication_scope_status": [scope("old", END)],
        }
    )
    q = SimpleNamespace(snapshot=snapshot, max_rows=100, record_scan=lambda n: None)
    view = _project(
        q, END, LATER.replace(tzinfo=UTC), include_contributions=False, timezone=ZoneInfo("UTC")
    )
    assert [(p.machine, p.production, p.model) for p in view.active_productions] == [
        (7, "new", "BBB"),
        (8, "other", "CCC"),
    ]
    assert {r.production: r.model for r in view.hours[-2].results}["old"] == "AAA"
    assert view.active_productions[0].zf_model == "AAA"
    snapshot.tables["production_assignments"].append(presence("conflict", 8, START))
    snapshot.manifest["created_at"] = "2026-11-24T14:06:00+00:00"
    revised = _project(
        q, END, LATER.replace(tzinfo=UTC), include_contributions=False, timezone=ZoneInfo("UTC")
    )
    assert revised.active_productions[1].state == "ambiguous"
    assert revised.active_productions[1].model is None


def test_provisional_reference_retries_once_and_an_official_hour_stays_closed():
    official = Window("mia", "HOUR", START, END, END)
    later = END + timedelta(hours=1)
    provisional = Window("mia", "HOUR", END, later, later)
    production = dict(
        prod("mia", later),
        fecha_inicio_operativo_zc=START,
        fecha_inicio_zf=START,
        fecha_inicio_zc=START,
    )
    snapshot = FixtureSnapshot(
        {
            "productions": [production],
            "publication_scope_status": [
                dict(
                    scope_id=official.identity,
                    id_produccion="mia",
                    period_start=START,
                    period_end=END,
                    reason_code="ZC_NOT_APPLICABLE",
                    estado="READY",
                    source="quality_scores",
                ),
                dict(
                    scope_id=provisional.identity,
                    id_produccion="mia",
                    period_start=END,
                    period_end=later,
                    reason_code="MIA_REFERENCE_PENDING:9",
                    estado="WAITING_DEPENDENCY",
                    source="quality_scores",
                ),
            ],
            "quality_scores": [
                dict(id_resultado=official.identity, **official.key, formula_version="shared"),
                dict(
                    id_resultado=provisional.identity,
                    **provisional.key,
                    formula_version="shared-score-partial-v2:AR,ZC",
                ),
            ],
        }
    )
    coverage = [
        dict(
            source=family,
            origin="AV31",
            estado="READY",
            covered_from=START.isoformat(),
            covered_until=later.isoformat(),
        )
        for family in ("LISTA_RECH", "LISTA_DEFECTOS", "LISTA_AR", "CONT_ZC")
    ]

    def changed(_scope, component):
        return component == "MIA"

    options = dict(prepare=lambda *_args, **_kwargs: None, dependency_changed=changed)
    found = recover_closures(snapshot, coverage, (START, later), 100, **options)
    assert found == [["mia", END.isoformat(), later.isoformat(), later.isoformat()]]
    assert not recover_closures(
        snapshot,
        coverage,
        (START, later),
        100,
        after=[END.isoformat(), "mia"],
        **options,
    )


def test_coded_reference_and_an_unmapped_blocker_stay_retryable():
    assert reason_names("MIA_REFERENCE_PENDING:9;ZC_NOT_APPLICABLE") == {
        "MIA_REFERENCE_PENDING",
        "ZC_NOT_APPLICABLE",
    }
    window = Window("blocked", "HOUR", START, END, END)
    snapshot = FixtureSnapshot(
        {
            "productions": [
                dict(
                    prod("blocked"),
                    fecha_inicio_operativo_zc=START - timedelta(hours=1),
                    fecha_inicio_zf=START - timedelta(hours=1),
                )
            ],
            "publication_scope_status": [scope("blocked", END, "CUSTOM_BLOCK")],
            "quality_scores": [
                dict(
                    id_resultado=window.identity,
                    **window.key,
                    formula_version="shared-score-partial-v2:MIA",
                )
            ],
        }
    )
    coverage = [
        dict(source=family, origin="AV31", estado="READY")
        for family in ("LISTA_RECH", "LISTA_DEFECTOS", "CONT_ZC", "LISTA_AR")
    ]
    telemetry = {}
    found = recover_closures(
        snapshot,
        coverage,
        (START, END),
        100,
        prepare=lambda *_args, **_kwargs: None,
        dependency_changed=lambda *_args: True,
        telemetry=telemetry,
    )
    assert found == [["blocked", START.isoformat(), END.isoformat(), END.isoformat()]]
    assert "NO_RETRYABLE_DEPENDENCY" not in telemetry["discarded"]


def test_newest_pending_first_with_same_pin_and_no_duplicate_on_resume():
    production = dict(prod("line"), fecha_inicio_operativo_zc=START, fecha_inicio_zf=START)
    windows = [
        Window(
            "line",
            "HOUR",
            START + timedelta(hours=i),
            END + timedelta(hours=i),
            END + timedelta(hours=i),
        )
        for i in range(3)
    ]
    snapshot = FixtureSnapshot(
        {
            "productions": [production],
            "quality_scores": [
                dict(
                    id_resultado=w.identity,
                    **w.key,
                    formula_version="shared-score-partial-v2:MIA,ZC",
                )
                for w in windows
            ],
            "publication_scope_status": [
                dict(
                    scope("line", END, "SOURCE_COVERAGE_PENDING"),
                    period_end=w.cutoff,
                    scope_id=w.identity,
                    period_start=w.start,
                )
                for w in windows
            ],
        }
    )
    coverage = [
        dict(source=name, origin="AV31", estado="READY")
        for name in ("LISTA_RECH", "LISTA_DEFECTOS", "CONT_ZC", "LISTA_AR")
    ]
    options = dict(
        prepare=lambda *args, **kwargs: None, dependency_changed=lambda *_: False, newest_first=True
    )
    bounds = START, windows[-1].end
    found = recover_closures(snapshot, coverage, bounds, 100, **options)
    assert [row[1] for row in found] == [w.start.isoformat() for w in reversed(windows)]
    assert (
        recover_closures(snapshot, coverage, bounds, 100, after=[found[0][1], "line"], **options)
        == found[1:]
    )


def test_mp9_correction_only_revises_the_intersecting_owner():
    from app.gold.live_hours import mp9_interval

    hour = Window("owner", "HOUR", START, END, END)
    row = dict(ID=1, ID_MODELO=2, ID_MAQUINA=3, FECHA_ON=START, FECHA_OFF=None)
    original = mp9_interval({"root": row}, hour)
    assert original == mp9_interval({"root": dict(row, FECHA_OFF=END)}, hour)
    assert original != mp9_interval({"root": dict(row, ID_MAQUINA=4)}, hour)
    assert original != mp9_interval(
        {"root": dict(row, FECHA_OFF=START + timedelta(minutes=10))}, hour
    )


def test_mp9_owner_change_withdraws_the_previous_score_without_old_evidence():
    previous = dict(
        prod("previous"),
        fecha_inicio_operativo_zc=START - timedelta(hours=1),
        fecha_inicio_zf=START - timedelta(hours=1),
        fecha_fin_zf=START,
    )
    current = dict(
        prod("current"),
        fecha_inicio_operativo_zc=START,
        fecha_inicio_zf=START,
    )
    window = Window("previous", "HOUR", START, END, END)
    snapshot = FixtureSnapshot(
        {
            "productions": [previous, current],
            "quality_scores": [
                dict(
                    id_resultado=window.identity,
                    id_produccion="previous",
                    tipo_ventana="HOUR",
                    inicio=START,
                    fin=END,
                    corte=END,
                    vigente=True,
                )
            ],
        }
    )
    previous_composition = {
        "previous": {"root": dict(ID=1, ID_MODELO=2, ID_MAQUINA=31, FECHA_ON=START, FECHA_OFF=END)}
    }
    composition = {
        "current": {"root": dict(ID=1, ID_MODELO=2, ID_MAQUINA=31, FECHA_ON=START, FECHA_OFF=None)}
    }
    withdrawn, retries, _ = mp9_ownership_changes(
        snapshot,
        [current],
        previous_composition,
        composition,
        100,
    )
    assert withdrawn == [window.identity]
    assert retries == [["current", START.isoformat(), END.isoformat(), END.isoformat()]]
