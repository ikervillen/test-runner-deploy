import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.domain.errors import ApplicationError
from app.factory import create_app
from app.gold.common import read_json
from app.gold.metrics import Window
from app.gold.publications import Snapshot
from app.gold.score_control import configuration_commands, send_proposal
from app.gold.score_policy import (
    Proposal,
    ScorePolicy,
    amend,
    configuration,
    effective_version,
    policy_head,
    store_configuration,
    window_configuration,
)
from app.gold.score_simulation import SimulationRange, simulate, simulate_range

from .test_api import gold_api as gold_api
from .test_independent import industrial_evidence
from .test_independent import native as native
from .test_pipeline import CUTOFF, bundle
from .test_pipeline import calculation as calculation

NOW = datetime(2026, 11, 1, 13, tzinfo=UTC)
CUT = CUTOFF + timedelta(minutes=10)


def base_score(root):
    snap = Snapshot.open(root, scoped=True)
    scores = [row for row in snap.rows("quality_scores") if row["tipo_ventana"] == "HOUR"]
    score = next(row for row in scores if row["formula_version"] == "shared-score-math-v1")
    return snap, score, configuration(root, score["config_id"])


def proposal(base, *, head=None, when=CUT, changes=None, restore=None):
    return Proposal(
        base=base,
        head=head,
        effective_from=when,
        reason="Control de calidad",
        changes=changes or {},
        restore=restore,
    )


def test_schedule_uses_accredited_cut_and_restores_as_another_audited_version(gold_api):
    _, root = gold_api
    snap, score, config = base_score(root)
    base = score["config_id"]
    policy = ScorePolicy(root, timezone="Europe/Madrid", interval=600)
    policy.effective(CUTOFF, base, publication=snap.publication_id)
    active = proposal(base, changes={"weights.mia_defect": 2})
    with pytest.raises(ApplicationError, match="futuro"):
        policy.schedule(active.model_copy(update={"effective_from": CUTOFF}), "operador", now=NOW)
    with pytest.raises(ApplicationError, match="autorizados"):
        amend(config["score"], {"aql.category_limits_percent.Critico": 3.0})
    policy.start_cut(CUTOFF)
    event = policy.schedule(active, "operador", now=NOW)
    assert event["actor"] == "operador"
    assert event["id"] == policy_head(root)
    with pytest.raises(ApplicationError, match="pendiente"):
        policy.schedule(active.model_copy(update={"head": event["id"]}), "operador", now=NOW)
    assert effective_version(root)["config_id"] == base
    revised = event["config_id"]
    assert revised != base

    restarted = ScorePolicy(root, timezone="Europe/Madrid", interval=600)
    bl = base, config["score"]
    before = Window("id", "HOUR", CUTOFF - timedelta(hours=1), CUTOFF, CUTOFF)
    after = Window("id", "HOUR", CUTOFF, CUTOFF + timedelta(hours=1), CUT)
    timeline = restarted.timeline()
    assert window_configuration(before, None, CUT, bl, timeline, root, {})[0] == base
    assert window_configuration(after, None, CUT, bl, timeline, root, {})[0] == revised
    original = {"config_id": base, "corte": CUT, "fin": after.end}
    assert window_configuration(after, original, after.end, bl, timeline, root, {})[0] == base
    intrahour = {"config_id": base, "corte": CUTOFF + timedelta(minutes=1), "fin": after.end}
    assert window_configuration(after, intrahour, CUT, bl, timeline, root, {})[0] == revised

    restarted.effective(CUT, base, publication=snap.publication_id)
    assert effective_version(root)["config_id"] == revised
    restore = restarted.schedule(
        proposal(revised, head=event["id"], when=CUT + timedelta(minutes=10), restore=base),
        "gestor",
        now=NOW,
    )
    assert restore["config_id"] == base
    assert restore["previous"] == event["id"]
    assert configuration(root, revised)["score"]["weights"]["mia_defect"] == 2


def test_effective_configuration_and_manager_gateway_are_independently_accredited(
    gold_api, monkeypatch
):
    client, root = gold_api
    snap, score, config = base_score(root)
    base = score["config_id"]
    policy = ScorePolicy(root, timezone="Europe/Madrid", interval=600)
    policy.effective(CUTOFF, base, publication=snap.publication_id)
    response = client.get("/api/live/configuration")
    assert response.status_code == 200
    assert response.json()["score"] == config["score"]
    assert response.json()["effective"]["config_id"] == base
    assert not response.json()["can_activate"]
    payload = proposal(base, changes={"weights.zc": 2.5}).model_dump(mode="json")
    assert client.post("/api/live/configuration/activate", json=payload).status_code == 403

    secret = "local-unit-test-authority-not-production"
    settings = client.app.state.settings.model_copy(update={"auth_mode": "trusted_proxy"})
    from pydantic import SecretStr

    from app.gold import score_policy_api

    settings.gold_score_authority = SecretStr(secret)
    secured = TestClient(create_app(settings))
    headers = {"X-Forwarded-User": "gestor", "X-Forwarded-Roles": "quality_viewer,quality_manager"}
    assert (
        secured.post("/api/live/configuration/activate", json=payload, headers=headers).status_code
        == 403
    )

    def send(path, validated, actor):
        assert path == root
        return policy.schedule(validated, actor, now=NOW)

    monkeypatch.setattr(score_policy_api, "send_proposal", send)
    headers["X-Fenix-Score-Authority"] = secret
    result = secured.post("/api/live/configuration/activate", json=payload, headers=headers)
    assert result.status_code == 201, result.text
    assert result.json()["event"]["actor"] == "gestor"
    audit = secured.get("/api/live/configuration", headers=headers).json()["events"][0]
    assert audit["reason"] == "Control de calidad"
    viewer = secured.get(
        "/api/live/configuration",
        headers={"X-Forwarded-User": "viewer", "X-Forwarded-Roles": "quality_viewer"},
    ).json()
    assert "actor" not in viewer["events"][0]


def test_simulation_uses_original_references_and_exact_delta_bases(gold_api, monkeypatch):
    client, root = gold_api
    monkeypatch.setenv("FENIX_LIVE_T0", "2026-11-01T00:00:00")
    snap, score, config = base_score(root)
    moment = CUTOFF.replace(tzinfo=UTC) + timedelta(hours=10)
    outputs = {path.relative_to(root) for path in root.rglob("*")}
    same = simulate(
        client.app.state.settings, snap.publication_id, score["id_resultado"], {}, moment=moment
    )
    assert same["official"] == same["simulated"]
    assert same["reference_id"] == score["reference_id"]
    assert same["original_config_id"] == score["config_id"]
    changed = simulate(
        client.app.state.settings,
        snap.publication_id,
        score["id_resultado"],
        {"weights.categories.Critico": config["score"]["weights"]["categories"]["Critico"] + 1},
        moment=moment,
    )
    assert changed["official"] == same["official"]
    assert changed["simulated"]["evaluated_weight"] == same["official"]["evaluated_weight"] + 1
    assert outputs == {path.relative_to(root) for path in root.rglob("*")}
    assert read_json(root / "current.json")["publication_id"] == snap.publication_id


def test_interval_simulation_filters_canonical_delta_results_and_preserves_gold(
    gold_api, monkeypatch
):
    client, root = gold_api
    settings = client.app.state.settings
    snap, score, _ = base_score(root)
    production = next(
        row for row in snap.rows("productions") if row["id_produccion"] == score["id_produccion"]
    )
    monkeypatch.setenv("FENIX_LIVE_T0", "2026-11-01T00:00:00")
    moment = CUTOFF.replace(tzinfo=UTC) + timedelta(hours=10)
    request = SimulationRange(
        start=score["inicio"],
        end=score["fin"],
        changes={},
        line=production["linea"],
        machine=production["id_maquina_fenix"],
        model=production["codigo_modelo_botella"],
        production=production["id_produccion"],
    )
    before = {path.relative_to(root) for path in root.rglob("*")}
    comparison = simulate_range(settings, request, moment=moment)
    assert comparison["publication"] == snap.publication_id
    assert comparison["complete"] == 1
    assert comparison["incomplete"] == comparison["unavailable"] == 0
    (row,) = comparison["results"]
    assert row["result_id"] == score["id_resultado"]
    assert row["official"] == row["simulated"]
    assert row["official"]["total_penalty"] == score["total_penalty"]
    assert row["machine"] == production["id_maquina_fenix"]
    other = request.model_copy(update={"machine": 999})
    assert simulate_range(settings, other, moment=moment)["results"] == []
    with pytest.raises(ApplicationError, match="actualizado"):
        simulate_range(
            settings, request.model_copy(update={"publication": "0" * 64}), moment=moment
        )
    invalid = {
        **request.model_dump(mode="json"),
        "end": (request.start + timedelta(minutes=10)).isoformat(),
    }
    assert client.post("/api/live/configuration/simulate", json=invalid).status_code == 422
    assert (
        client.post(
            "/api/live/configuration/simulate", json=request.model_dump(mode="json")
        ).status_code
        == 200
    )
    assert before == {path.relative_to(root) for path in root.rglob("*")}


def test_comparator_catalog_and_component_totals_use_the_same_gold_publication(
    gold_api, monkeypatch
):
    client, root = gold_api
    snapshot, score, _ = base_score(root)
    monkeypatch.setenv("FENIX_LIVE_T0", score["inicio"].isoformat())
    catalog = client.get(
        "/api/live/configuration/productions",
        params={"field": "production", "text": score["id_produccion"]},
    )
    assert catalog.status_code == 200, catalog.text
    assert catalog.json()["publication"] == snapshot.publication_id
    production = next(
        row for row in catalog.json()["rows"] if row["production"] == score["id_produccion"]
    )
    assert production["production"] == score["id_produccion"]
    comparison = client.post(
        "/api/live/configuration/simulate",
        json={
            "start": score["inicio"].isoformat(),
            "end": score["fin"].isoformat(),
            "changes": {},
            "mode": "production",
            "production": production["production"],
            "publication": catalog.json()["publication"],
        },
    )
    assert comparison.status_code == 200, comparison.text
    page = comparison.json()
    (result,) = page["results"]
    assert page["publication"] == snapshot.publication_id
    assert page["slots"][0]["state"] == "complete"
    assert result["official"] == result["simulated"]
    assert result["components"]["official"] == result["components"]["simulated"]
    assert round(sum(result["components"]["official"].values()), 4) == score["total_penalty"]


def test_confirmed_handover_carries_production_and_model_on_both_sides():
    from app.gold.live_view import _production_changes

    at = datetime(2026, 12, 1, 7, 30)
    first, last = at - timedelta(hours=1), at + timedelta(hours=1)
    evidence = {("AV31", 7, "ZF"): {("old", first, at), ("new", at, None)}}
    productions = {
        "old": {"codigo_modelo_botella": "2042/477"},
        "new": {"codigo_modelo_botella": "4637/411"},
    }
    (change,) = _production_changes(evidence, productions, first, last)
    assert (change.at, change.machine, change.kind) == (at, 7, "model")
    assert (change.before_production, change.before_model) == ("old", "2042/477")
    assert (change.after_production, change.after_model) == ("new", "4637/411")
    evidence["AV31", 7, "ZF"].add(("ambiguous", first, None))
    assert _production_changes(evidence, productions, first, last) == []


def test_long_simulation_uses_bounded_slices_and_retains_the_original_pin(gold_api, monkeypatch):
    from dataclasses import replace

    from app.gold import score_simulation

    client, root = gold_api
    settings = client.app.state.settings
    snap, score, _ = base_score(root)
    start = score["inicio"]
    monkeypatch.setenv("FENIX_LIVE_T0", start.isoformat())
    request = SimulationRange(start=start, end=start + timedelta(days=14), changes={})
    moment = request.end.replace(tzinfo=UTC) + timedelta(hours=10)
    original_project = score_simulation._project
    reads = []

    def bounded(q, stop, now, *, archive_start, **kwargs):
        reads.append((archive_start, stop))
        assert stop - archive_start <= timedelta(hours=4)
        return original_project(q, stop, now, archive_start=archive_start, **kwargs)

    monkeypatch.setattr(score_simulation, "_project", bounded)
    first = simulate_range(settings, request, moment=moment)
    assert first["next_start"] == (start + timedelta(hours=4)).isoformat()
    assert first["publication"] == snap.publication_id

    original_query = score_simulation.query_live
    changed_refs = False

    def newer_pin(settings, publication=None, **kwargs):
        result = original_query(settings, publication, **kwargs)
        if publication is None:
            result.snapshot = replace(
                result.snapshot,
                manifest={
                    **result.snapshot.manifest,
                    "publication_id": "b" * 64,
                    "tables": [
                        ref | {"operation_id": "c" * 64}
                        if changed_refs and ref["name"] == "publication_scope_status"
                        else ref
                        for ref in result.snapshot.manifest["tables"]
                    ],
                },
            )
        return result

    monkeypatch.setattr(score_simulation, "query_live", newer_pin)
    resume = request.model_copy(
        update={
            "publication": first["publication"],
            "cursor": datetime.fromisoformat(first["next_start"]),
            "offset": first["next_offset"],
        }
    )
    second = simulate_range(settings, resume, moment=moment)
    assert second["publication"] == first["publication"]
    assert second["through"] == (start + timedelta(hours=8)).isoformat()
    assert {row["result_id"] for row in first["results"]}.isdisjoint(
        row["result_id"] for row in second["results"]
    )
    assert len(reads) == 2

    changed_refs = True
    original_slice = score_simulation._slice

    def revised(q, *args):
        hours = original_slice(q, *args)
        return hours[:-1] if q.snapshot.publication_id == "b" * 64 else hours

    monkeypatch.setattr(score_simulation, "_slice", revised)
    with pytest.raises(ApplicationError, match="actualizado"):
        simulate_range(settings, resume, moment=moment)


def test_range_reweight_matches_a_full_delta_replay(gold_api, monkeypatch):
    from app.gold import score_simulation

    client, root = gold_api
    settings = client.app.state.settings
    snap, score, _ = base_score(root)
    monkeypatch.setenv("FENIX_LIVE_T0", score["inicio"].isoformat())
    moment = CUTOFF.replace(tzinfo=UTC) + timedelta(hours=10)
    actual_rows = score_simulation._window_rows
    scanned = []

    def trace(*args):
        scanned.append(args[1])
        return actual_rows(*args)

    monkeypatch.setattr(score_simulation, "_window_rows", trace)
    for changes, expected in (
        ({"score.interpretation.good_max": 1.0}, set()),
        ({"weights.zc": 2.71}, {"zc_window_bases"}),
        ({"weights.mia_defect": 2.71}, {"mia_window_bases", "mia_window_exposures"}),
        ({"weights.categories.Grave": 2.71}, {"ar_window_bases", "ar_window_exposures"}),
    ):
        full = simulate(
            settings, snap.publication_id, score["id_resultado"], changes, moment=moment
        )
        scanned.clear()
        selected = SimulationRange(
            start=score["inicio"],
            end=score["fin"],
            changes=changes,
            production=score["id_produccion"],
        )
        (result,) = simulate_range(settings, selected, moment=moment)["results"]
        assert result["official"] == full["official"]
        assert result["simulated"] == full["simulated"]
        assert set(scanned) == expected


@pytest.mark.parametrize("hours", [8, 24, 168, 720])
def test_simulation_budget_splits_projection_and_components_without_losing_positions(
    hours, monkeypatch
):
    from types import SimpleNamespace

    from app.gold import score_simulation as module

    start = datetime(2026, 11, 24, 11)
    end = start + timedelta(hours=hours)
    pin = "a" * 64
    revisions = 0
    telemetry = []

    def query(settings, publication=None, **_):
        nonlocal revisions
        if publication is None:
            revisions += 1
        latest = pin if revisions == 1 else f"{revisions:064x}"
        return SimpleNamespace(
            snapshot=SimpleNamespace(
                publication_id=publication or latest,
                ref=lambda name: {"table_id": name, "delta_version": 1, "operation_id": pin},
            ),
            total_rows=500_000,
        )

    def project(q, request, first, stop, now):
        if stop - first > timedelta(hours=2):
            q.physical_budget(files=4097, table="publications")
        return [
            (
                hour,
                [
                    (
                        SimpleNamespace(
                            line=f"AV{machine}",
                            machine=machine,
                            production=str(machine),
                            model=None,
                            state="complete",
                            reason=None,
                            cutoff=None,
                            result_id=f"{hour.isoformat()}-{machine}",
                        ),
                        ({}, {}, []),
                    )
                    for machine in range(1, 8)
                ],
            )
            for hour in (
                first + timedelta(hours=i) for i in range((stop - first) // timedelta(hours=1))
            )
        ]

    def components(q, ids):
        if len(ids) > 8:
            q.physical_budget(rows=200_001, table="quality_score_components")
        return {}

    monkeypatch.setattr(module, "simulation_floor", lambda: start)
    monkeypatch.setattr(module, "eligible_cutoff", lambda *_: end)
    monkeypatch.setattr(module, "query_live", query)
    monkeypatch.setattr(module, "_slice", project)
    monkeypatch.setattr(module, "_components", components)
    monkeypatch.setattr(
        module,
        "_simulate",
        lambda q, identity, *_a, **_k: {
            "result_id": identity,
            "official": {},
            "simulated": {},
        },
    )
    monkeypatch.setattr(
        module,
        "get_logger",
        lambda: SimpleNamespace(warning=lambda event, **values: telemetry.append((event, values))),
    )
    settings = SimpleNamespace(score_query_timeout_seconds=180)
    request = SimulationRange(start=start, end=end, changes={})
    seen = set()
    while True:
        page = simulate_range(settings, request)
        assert page["publication"] == pin
        for result in page["results"]:
            assert result["result_id"] not in seen
            seen.add(result["result_id"])
        if page["next_start"] is None:
            assert page["through"] == end.isoformat()
            break
        request = request.model_copy(
            update={
                "publication": pin,
                "cursor": datetime.fromisoformat(page["next_start"]),
                "offset": page["next_offset"],
                "batch_hours": page["batch_hours"],
                "batch_size": page["batch_size"],
            }
        )
    assert len(seen) == hours * 7
    assert revisions > 1
    assert [(row["phase"], row["exhausted"]) for _, row in telemetry] == [
        ("projection", ["files"]),
        ("components", ["rows"]),
    ]


def test_simulation_budget_reports_time_separately_and_does_not_skip_hour(monkeypatch):
    from types import SimpleNamespace

    from app.gold import score_simulation as module

    start = datetime(2026, 11, 24, 11)
    end = start + timedelta(hours=8)
    samples = iter((0, 13, 13))
    monkeypatch.setattr(module, "monotonic", lambda: next(samples))
    monkeypatch.setattr(module, "simulation_floor", lambda: start)
    monkeypatch.setattr(module, "eligible_cutoff", lambda *_: end)
    monkeypatch.setattr(
        module,
        "query_live",
        lambda *_a, **_k: SimpleNamespace(
            snapshot=SimpleNamespace(publication_id="a" * 64),
            total_rows=500_000,
        ),
    )
    monkeypatch.setattr(module, "_slice", lambda *_: [])
    entries = []
    monkeypatch.setattr(
        module,
        "get_logger",
        lambda: SimpleNamespace(warning=lambda event, **info: entries.append(info)),
    )
    page = simulate_range(
        SimpleNamespace(score_query_timeout_seconds=180),
        SimulationRange(start=start, end=end, changes={}),
    )
    assert page["next_start"] == start.isoformat()
    assert page["batch_hours"] == 2 and page["results"] == []
    assert entries[0]["exhausted"] == ["time"]
    assert entries[0]["decoded_rows"] == entries[0]["candidate_files"] == 0


@pytest.mark.skipif(os.name != "posix", reason="production control uses a POSIX Unix socket")
def test_owner_command_socket(tmp_path, monkeypatch):
    root = tmp_path / "published"
    config_path = Path("config/customer_score.json")
    config = read_json(config_path)
    base = store_configuration(root, config, {})
    policy = ScorePolicy(root, timezone="Europe/Madrid", interval=600)
    now = datetime.now(UTC)
    plant = now.astimezone(policy.zone).replace(tzinfo=None)
    next_cut = plant.replace(minute=0, second=0, microsecond=0) + timedelta(hours=2)
    policy.effective(plant, base, publication="a" * 64)
    (tmp_path / "checkpoint").mkdir()
    # pytest temporary directory names can exceed the AF_UNIX pathname budget.
    monkeypatch.chdir(tmp_path)
    from app.gold import score_control

    monkeypatch.setattr(
        score_control,
        "command_path",
        lambda _: Path("checkpoint/policy.sock"),
    )
    with configuration_commands(policy):
        event = send_proposal(
            root, proposal(base, when=next_cut, changes={"weights.dar": 2}), "manager"
        )
        assert event["actor"] == "manager"
    assert not (tmp_path / "checkpoint/policy.sock").exists()


def test_live_publisher_commits_new_weights_only_at_the_scheduled_cut(
    tmp_path, native, monkeypatch
):
    from app.gold.pipeline import run

    target = CUTOFF - timedelta(hours=1)
    original = read_json(Path("config/customer_score.json"))
    catalogs = bundle()
    output = tmp_path / "published"
    base = store_configuration(output, original, catalogs)
    candidate = amend(original, {"weights.zc": 2.75})
    version = store_configuration(output, candidate, catalogs)
    event = {"config_id": version, "effective_from": target.isoformat(), "id": "test-version"}
    evidence = industrial_evidence(
        tmp_path / "inputs",
        "live",
        recent=True,
        native=native,
        horizon=target,
        window_seconds=600,
    )
    monkeypatch.setattr("app.gold.pipeline.utc_now", lambda: "2026-11-20T12:00:00+00:00")
    params = dict(
        bundle=catalogs,
        config=original,
        cutoff=target,
        environment="test",
        plant="AV",
        lane="live",
        current_slot_seconds=600,
        mia_reference_mode="live",
    )
    assert (
        run(evidence.root, output, confirmed_input=evidence, score_policy=[event], **params)[
            "status"
        ]
        == "PUBLISHED"
    )
    snap = Snapshot.open(output, require_gold_contract=True, scoped=True)
    scores = [row for row in snap.rows("quality_scores") if row["corte"] == target]
    assert scores and {row["config_id"] for row in scores} == {version}
    zc = [row for row in snap.rows("quality_score_components") if row["componente"] == "ZC"]
    assert zc and {row["peso"] for row in zc} == {2.75}
    assert configuration(output, base)["score"] == original


def test_effective_policy_remains_certified_between_gold_promotion_and_receipt(
    gold_api, calculation
):
    from app.gold.pipeline import run

    client, root = gold_api
    previous, score, original = base_score(root)
    policy = ScorePolicy(root, timezone="Europe/Madrid", interval=600)
    policy.effective(CUTOFF, score["config_id"], publication=previous.publication_id)
    source, config = calculation
    advanced = run(
        source.root,
        root,
        bundle=bundle(),
        config=config,
        cutoff=CUTOFF + timedelta(minutes=10),
        environment="test",
        plant="AV",
    )["publication_id"]
    assert advanced != previous.publication_id
    pending = client.get("/api/live/configuration")
    assert pending.status_code == 200
    assert pending.json()["publication_pending"]
    assert pending.json()["effective"]["publication_id"] == previous.publication_id
    assert pending.json()["score"] == original["score"]
    assert not pending.json()["can_activate"]
    policy.effective(CUTOFF + timedelta(minutes=10), score["config_id"], publication=advanced)
    ready = client.get("/api/live/configuration").json()
    assert not ready["publication_pending"]
    assert ready["effective"]["publication_id"] == advanced


def test_catalogue_prioritizes_an_exact_old_production_and_reuses_the_projection(
    gold_api, monkeypatch
):
    from app.gold import simulation_catalog

    client, _ = gold_api
    monkeypatch.setenv("FENIX_LIVE_T0", (CUTOFF - timedelta(days=1)).isoformat())
    calls = []

    def catalogue(*args):
        calls.append(args[2])
        return [
            {
                "production": f"plant:AV21:{1000 + i}",
                "line": "AV21",
                "machine": 4,
                "state": "closed",
                "model": "same",
                "segment": "segment",
                "started": str(i),
            }
            for i in reversed(range(45))
        ]

    monkeypatch.setattr(simulation_catalog, "_dimensions", catalogue)
    first = client.get(
        "/api/live/configuration/productions", params={"field": "production", "text": "1000"}
    )
    assert first.status_code == 200, first.text
    data = first.json()
    assert data["rows"][0]["production"] == "plant:AV21:1000"
    second = client.get(
        "/api/live/configuration/productions",
        params={
            "field": "production",
            "text": "1000",
            "offset": data["next_offset"],
            "publication": data["publication"],
        },
    )
    assert second.status_code == 200
    assert len(second.json()["rows"]) == 20
    assert len(calls) == 1
