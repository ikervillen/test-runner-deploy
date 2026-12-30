import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.factory import create_app
from app.gold.pipeline import run

from .test_pipeline import CUTOFF, bundle
from .test_pipeline import calculation as calculation


@pytest.fixture
def gold_api(calculation, tmp_path):
    snap, config = calculation
    root = tmp_path / "gold"
    run(
        snap.root,
        root,
        bundle=bundle(),
        config=config,
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
    )
    settings = Settings(
        data_root=tmp_path / "no-legacy-files",
        data_backend="gold",
        gold_root=root,
        customer_score_config_path=tmp_path / "nonexistent.json",
    )
    return TestClient(create_app(settings)), root


def payload():
    return {
        "selection": {
            "production_ids": ["production-3"],
            "branches": ["AV23-1"],
            "metric": "rejected_count",
            "window": "1h",
            "filters": {},
        }
    }


def test_catalog_and_complete_score_use_only_pinned_gold(gold_api):
    client, _ = gold_api
    assert client.get("/api/ready").status_code == 200
    catalog = client.get("/api/catalog").json()
    assert catalog["source"] == "gold"
    assert len(catalog["productions"]) == 4
    response = client.post("/api/customer-score/query", json=payload())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "completed"
    assert body["meta"]["publication_id"] == catalog["publication_id"]
    assert body["productions"][0]["shift_scores"]
    assert len(body["productions"][0]["components"]) == 8
    assert client.post("/api/customer-score/query", json=payload()).json()["meta"]["cache_hit"]
    unknown = client.post(
        "/api/customer-quality/query", json={"selection": payload()["selection"]}
    ).json()
    assert unknown["rows"][0]["label"] == "unknown"
    status = client.get("/api/gold/status")
    assert status.status_code == 200
    coverage = status.json()["coverage"]
    assert [c["id_produccion"] for c in coverage] == [f"production-{n}" for n in range(4)]
    assert {c["estado"] for c in coverage} == {"READY"}
    assert coverage[3]["calculated_until"] == "2026-11-01T13:00:00"
    assert coverage[3]["missing"] == []


def test_current_snapshot_retries_only_when_a_publication_passes_it(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.domain.errors import ApplicationError
    from app.gold.common import atomic_json
    from app.gold.live_view import LiveReadCache
    from app.gold.publications import POINTER_SCHEMA, Snapshot

    old, new = "a" * 64, "b" * 64
    manifests = tmp_path / "publications"
    manifests.mkdir()
    for identity in (old, new):
        (manifests / f"{identity}.json").touch()

    def set_pointer(identity):
        atomic_json(
            tmp_path / "current.json",
            {
                "publication_id": identity,
                "schema_id": POINTER_SCHEMA,
                "manifest_uri": f"publications/{identity}.json",
                "manifest_hash": identity,
            },
        )

    def open_snapshot(root, *, publication_id, **_):
        if publication_id == old:
            set_pointer(new)
            raise FileNotFoundError(publication_id)
        return SimpleNamespace(publication_id=new, manifest={"manifest_hash": new})

    monkeypatch.setattr(Snapshot, "open", open_snapshot)
    reads = LiveReadCache()
    set_pointer(old)
    assert reads.snapshot(tmp_path, None).publication_id == new
    with pytest.raises(ApplicationError):
        reads.snapshot(tmp_path, old)


def test_hourly_endpoint_keeps_history_unavailable_without_affecting_live(gold_api):
    client, _ = gold_api
    unavailable = client.get("/api/history/catalog")
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "HISTORY_UNAVAILABLE"
    live = client.get("/api/live/scores")
    assert live.status_code == 200, live.text
    assert len(live.json()["hours"]) == 8
    assert live.json()["hours"][-1]["state"] == "open"
    assert live.json()["hours"][-1]["results"] == []


def test_custom_configuration_and_machine_filter_recalculate_without_writes(gold_api):
    client, root = gold_api
    before = (root / "current.json").read_bytes()
    custom = {**payload(), "score_config_override": {"weights": {"dar": 12}}}
    response = client.post("/api/customer-score/query", json=custom)
    assert response.status_code == 200, response.text
    row = response.json()["productions"][0]
    assert row["dar"]["weight"] == 12
    custom["selection"]["filters"] = {"machine_codes": [12]}
    response = client.post("/api/customer-score/query", json=custom)
    assert response.status_code == 200, response.text
    assert response.json()["productions"]
    assert (root / "current.json").read_bytes() == before


def test_selection_validation_and_unavailable_publication(gold_api):
    client, root = gold_api
    invalid = payload()
    invalid["selection"]["branches"] = ["OTHER-1"]
    assert client.post("/api/customer-score/query", json=invalid).status_code == 400
    (root / "current.json").rename(root / "saved-pointer.json")
    assert client.get("/api/ready").status_code == 503
    assert client.post("/api/customer-score/query", json=payload()).status_code == 503


def test_pending_sources_and_provisional_dar_are_explicit(calculation, tmp_path):
    snap, config = calculation
    provisional = bundle()
    provisional["model_segments"][0]["estado_dar"] = "PROVISIONAL"
    root = tmp_path / "provisional"
    run(
        snap.root,
        root,
        bundle=provisional,
        config=config,
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
    )
    client = TestClient(create_app(Settings(data_root=root, data_backend="gold")))
    response = client.post("/api/customer-score/query", json=payload()).json()
    assert "DAR provisional" in response["productions"][0]["warnings"][0]
    missing = bundle()
    missing["model_segments"][0].update(estado_dar="PENDING", profile_id=None)
    run(
        snap.root,
        root,
        bundle=missing,
        config=config,
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
        recalculate_closed_ids={"production-3"},
        recalculation_reason="DAR awaiting approval",
    )
    pending = client.post("/api/customer-score/query", json=payload()).json()
    assert pending["status"] == "pending"
    assert pending["productions"] == []
    assert pending["pending_productions"][0]["production_id"] == "production-3"
    assert pending["meta"]["publication_id"] != response["meta"]["publication_id"]


def test_parameters_budgets_and_positive_weight_are_validated(gold_api):
    client, _ = gold_api
    invalid = {**payload(), "score_config_override": {"weights": {"dar": -1}}}
    assert client.post("/api/customer-score/query", json=invalid).status_code == 400
    invalid["score_config_override"] = {
        "weights": {
            "mia_defect": 0,
            "dar": 0,
            "zc": 0,
            "categories": {name: 0 for name in ("Critico", "Grave", "Mayor", "Menor", "Leve")},
        }
    }
    response = client.post("/api/customer-score/query", json=invalid)
    assert response.status_code == 200
    assert response.json()["productions"] == []
    assert "NO_EVALUABLE_WEIGHT" in response.json()["pending_productions"][0]["reasons"]
    client.app.state.settings.gold_query_max_rows = 1
    assert client.post("/api/customer-score/query", json=payload()).status_code == 413


def test_gold_roles_protect_scenarios_and_metrics(gold_api):
    client, _ = gold_api
    client.app.state.settings.auth_mode = "trusted_proxy"
    assert client.get("/api/ready").status_code == 200
    assert client.post("/api/customer-score/query", json=payload()).status_code == 401
    viewer = {"X-Forwarded-User": "quality-user", "X-Forwarded-Roles": "quality_viewer"}
    assert (
        client.post("/api/customer-score/query", json=payload(), headers=viewer).status_code == 200
    )
    scenario = {**payload(), "score_config_override": {"weights": {"dar": 12}}}
    assert (
        client.post("/api/customer-score/query", json=scenario, headers=viewer).status_code == 403
    )
    manager = {**viewer, "X-Forwarded-Roles": "quality_viewer,quality_manager"}
    assert (
        client.post("/api/customer-score/query", json=scenario, headers=manager).status_code == 200
    )
    assert client.get("/api/metrics", headers=viewer).status_code == 403
    admin = {**viewer, "X-Forwarded-Roles": "quality_viewer,quality_admin"}
    metrics = client.get("/api/metrics", headers=admin)
    assert metrics.status_code == 200
    assert "calidad_gold_last_success_timestamp_seconds" in metrics.text


def test_closed_details_keep_their_original_catalog_in_baseline_and_scenario(gold_api, calculation):
    client, root = gold_api
    snap, config = calculation
    original = client.post("/api/customer-score/query", json=payload()).json()["productions"][0]
    revised = bundle()
    revised["profiles"][0]["groups"][0].update(id="new-group", label="New definition")
    run(
        snap.root,
        root,
        bundle=revised,
        config=config,
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
    )
    response = client.post("/api/customer-score/query", json=payload())
    assert response.status_code == 200, response.text
    row = response.json()["productions"][0]
    assert row["dar"]["breakdown"] == original["dar"]["breakdown"]
    scenario = {**payload(), "score_config_override": {"weights": {"dar": 12}}}
    response = client.post("/api/customer-score/query", json=scenario)
    assert response.status_code == 200, response.text
    assert response.json()["productions"][0]["dar"]["breakdown"][0]["codes"] == [53]


def test_live_bulk_reads_weighted_contributions_from_the_pinned_delta(gold_api, monkeypatch):
    from datetime import UTC, timedelta
    from math import isclose
    from types import SimpleNamespace

    from app.gold.live_view import _project
    from app.gold.publications import Snapshot

    _, root = gold_api
    snapshot = Snapshot.open(root, require_gold_contract=True)
    horizon = snapshot.rows("quality_scores")
    score = next(r for r in horizon if r["tipo_ventana"] == "HOUR" and r["fin"] <= CUTOFF)
    target = max(CUTOFF, score["fin"])
    calls = []
    original = snapshot.rows

    def record(name, **kwargs):
        calls.append((name, kwargs))
        return original(name, **kwargs)

    monkeypatch.delenv("FENIX_LIVE_T0", raising=False)
    now = (target + timedelta(minutes=5)).replace(tzinfo=UTC)
    result = _project(
        SimpleNamespace(
            snapshot=SimpleNamespace(
                rows=record, manifest=snapshot.manifest, publication_id=snapshot.publication_id
            ),
            max_rows=10000,
            record_scan=lambda *_: None,
        ),
        target,
        now,
    )
    results = [r for hour in result.hours[:-1] for r in hour.results if r.result_id]
    assert results and result.hours[-1].results == []
    queries = [kwargs for name, kwargs in calls if name == "quality_score_components"]
    assert len(queries) == 1
    ids = sorted(r.result_id for r in results)
    assert queries[0]["file_pruning_predicate"] == [("id_resultado", "in", ids)]
    components = original("quality_score_components")
    for row in results:
        source = [c for c in components if c["id_resultado"] == row.result_id]
        assert row.contributions == {c["componente"]: c["contribucion"] for c in source}
        assert any(c["contribucion"] != c["score"] for c in source)
        assert isclose(sum(row.contributions.values()), row.total_penalty, abs_tol=0.0001)


def test_exact_detail_shares_cold_reads_between_users_and_preserves_scores(gold_api, monkeypatch):
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, timedelta
    from threading import Barrier

    from app.gold.live_view import LiveReadCache, detail, live_scores
    from app.gold.publications import Snapshot
    from app.infrastructure.cache import LruCache

    client, root = gold_api
    settings = client.app.state.settings
    moment = CUTOFF.replace(tzinfo=UTC) + timedelta(minutes=5)
    live = live_scores(settings, LruCache(1), moment=moment)
    result = next(row for hour in live.hours for row in hour.results if row.result_id)
    original = Snapshot.open(root)
    before = (root / "current.json").read_bytes()
    tables = Counter()
    rows = Snapshot.rows

    def record(snapshot, name, **kwargs):
        tables[name] += 1
        return rows(snapshot, name, **kwargs)

    monkeypatch.setattr(Snapshot, "rows", record)
    reads, barrier = LiveReadCache(), Barrier(4)

    def get():
        barrier.wait(timeout=5)
        return detail(settings, live.publication_id, result.result_id, reads=reads, moment=moment)

    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda _: get(), range(4)))
    assert replies == [replies[0]] * 4
    assert tables["quality_scores"] == tables["quality_score_components"] == 1
    assert "production_assignments" not in tables
    assert len(reads.snapshot(root, live.publication_id)._verified_tables) < 15
    contents = replies[0]
    for row in contents["mia_score_details"]:
        assert row["defect_namespace"] == "fenix_mia"
        assert row["defect_code"] == int(row["codigo_defecto"])
    for row in contents["aql_score_details"]:
        if row["top_defect_code"]:
            assert row["defect_namespace"] == "fenix_ar"
    assert {r["componente"]: r["contribucion"] for r in contents["quality_score_components"]} == (
        result.contributions
    )
    assert (root / "current.json").read_bytes() == before
    assert reads.snapshot(root, live.publication_id).manifest == original.manifest


def test_live_detail_follows_the_accredited_cut_across_publications(
    gold_api, calculation, monkeypatch
):
    from datetime import UTC, timedelta

    from app.gold import api, live_view
    from app.gold.common import digest
    from app.gold.live_delivery import LiveDelivery
    from app.gold.publications import Publisher, Snapshot
    from app.gold.schemas import DIMENSION_COLUMNS, schema
    from app.infrastructure.cache import LruCache

    client, root = gold_api
    source, _ = calculation
    old = Snapshot.open(root, scoped=True)
    settings = client.app.state.settings
    target = max(
        (row for row in old.rows("quality_scores") if row["tipo_ventana"] == "HOUR"),
        key=lambda row: row["fin"],
    )
    target = {
        key: value for key, value in target.items() if key not in schema(DIMENSION_COLUMNS).names
    }
    result = target["id_resultado"]
    start, end = target["inicio"], target["fin"]
    cut = start + (end - start) / 2
    moment = cut.replace(tzinfo=UTC) + timedelta(minutes=5)
    valid = next(row for row in old.rows("publication_scope_status") if row["scope_id"] == result)

    class Update(dict):
        spilled = frozenset()

    def replace(name, score, scope, *, withdrawn=()):
        data = Update(quality_scores=[score] if score else [], publication_scope_status=[scope])
        data.withdrawn_scores = withdrawn
        Publisher(root, environment="test", plant="AV").publish(
            source,
            data,
            config_id=digest(name),
            cutoff=CUTOFF.isoformat(),
            coverage=[],
            fact_bounds=(),
        )
        return Snapshot.open(root, scoped=True)

    def at(settings, publication, identity, **options):
        return live_view.detail(settings, publication, identity, moment=moment, **options)

    monkeypatch.setattr(api, "detail", at)
    # The fixture's business timestamps are naive. Set UTC so that CUTOFF is
    # interpreted identically in the panel, the cold detail and this test.
    monkeypatch.setattr(settings, "gold_live_timezone", "UTC")
    first = replace(
        "open",
        {**target, "corte": cut},
        {**valid, "period_end": cut},
    )
    reads = live_view.LiveReadCache()
    revision = LiveDelivery(None, settings, reads)._version()
    assert revision["live"]
    assert revision["publication_id"] == first.publication_id
    panel = live_view.live_scores(settings, LruCache(1), moment=moment, reads=reads)
    assert any(row.result_id == result and row.cutoff == cut for row in panel.hours[-1].results)
    path = f"/api/live/scores/{first.publication_id}/{result}"
    initial = client.get(path)
    assert initial.status_code == 200, initial.text
    assert initial.json()["traceability"][0]["period_end"] == cut.isoformat()

    second_cut = cut + timedelta(minutes=1)
    second = replace(
        "later",
        {**target, "corte": second_cut, "fecha_calculo": second_cut},
        {**valid, "period_end": second_cut},
    )
    updated = client.get(path)
    assert updated.status_code == 200, updated.text
    assert updated.json()["traceability"][0]["period_end"] == second_cut.isoformat()
    assert client.get(f"/api/live/scores/{second.publication_id}/{result}").json() == updated.json()
    assert updated.json()["quality_score_components"] == initial.json()["quality_score_components"]

    # A genuinely withdrawn score is unavailable even when the caller holds its old pin.
    replace(
        "withdrawn",
        None,
        {**valid, "estado": "WAITING_DEPENDENCY", "reason_code": "AR_SOURCE_COVERAGE_PENDING"},
        withdrawn=(result,),
    )
    response = client.get(path)
    assert response.status_code == 404, response.text


def test_catalog_projection_and_historical_details_survive_maintenance(gold_api, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.gold.live_archive import archived_result
    from app.gold.live_view import LiveReadCache
    from app.gold.maintenance import maintain_live
    from app.gold.publications import Snapshot

    client, root = gold_api
    snapshot = Snapshot.open(root, scoped=True)
    names = {row["name"] for row in snapshot.manifest["tables"]}
    assert len(names) == 6 and "defect_catalog" not in names
    catalog = snapshot.rows("defect_catalog")
    assert any(row["codigo"] == "53" and row["descripcion"] == "Oval mouth" for row in catalog)
    scores = snapshot.rows("quality_scores")
    by_id = {row["id_resultado"]: row for row in scores if row["tipo_ventana"] == "HOUR"}
    target = next(
        by_id[row["id_resultado"]]
        for row in snapshot.rows("mia_score_details")
        if row["id_resultado"] in by_id and row["codigo_defecto"] == "1"
    )
    monkeypatch.setattr("app.gold.live_archive.live_epoch", lambda: target["inicio"])
    settings = client.app.state.settings
    moment = (target["fin"] + timedelta(days=1)).replace(tzinfo=UTC)
    reads = LiveReadCache()

    def load():
        return archived_result(
            settings, snapshot.publication_id, target["id_resultado"], reads=reads, moment=moment
        )

    prior = load()
    assert any(
        row["defect_label"] == "Inspection defect" and row["defect_label_confirmed"]
        for row in prior["details"]["mia_score_details"]
    )
    aql = [row for row in prior["details"]["aql_score_details"] if row["top_defect_code"] == "53"]
    assert aql
    assert all(row["defect_label"] == "Oval mouth" and row["defect_label_confirmed"] for row in aql)
    cutoff = datetime.now(UTC) + timedelta(days=2)
    for phase in range(4):
        maintain_live(root, seconds=4, phase=phase, now=cutoff)
    assert load() == prior
    assert Snapshot.open(root, scoped=True).rows("quality_scores") == scores
    for name in ("mia_window_bases", "ar_window_bases", "zc_window_bases"):
        assert Snapshot.open(root, scoped=True).rows(name) == snapshot.rows(name)


def test_hourly_defect_labels_follow_the_pinned_namespace():
    from types import SimpleNamespace

    from app.gold.live_view import result_details

    def entry(namespace, code, name):
        return {
            "espacio_codigo": namespace,
            "codigo": code,
            "descripcion": name,
            "descripcion_corta": None,
        }

    inputs = {
        "defect_catalog": [
            entry("fenix_mia", "15", "Nombre MIA"),
            entry("fenix_ar", "15", "Nombre AR"),
            entry("fenix_mia", "99", "Descripción A"),
            entry("fenix_mia", "99", "Descripción B"),
        ],
        "mia_score_details": [{"codigo_defecto": "15"}, {"codigo_defecto": "99"}],
        "aql_score_details": [{"top_defect_code": "15"}, {"top_defect_code": None}],
    }
    q = SimpleNamespace(
        snapshot=SimpleNamespace(rows=lambda name, **_: inputs.get(name, [])),
        max_rows=100,
        record_scan=lambda _: None,
    )
    detail = result_details(q, "result", {})
    mia, conflict = detail["mia_score_details"]
    ar, empty = detail["aql_score_details"]
    assert (mia["defect_code"], mia["defect_namespace"], mia["defect_label"]) == (
        15,
        "fenix_mia",
        "Nombre MIA",
    )
    assert (ar["defect_code"], ar["defect_namespace"], ar["defect_label"]) == (
        15,
        "fenix_ar",
        "Nombre AR",
    )
    assert conflict["defect_label"] == "Defecto código 99"
    assert not conflict["defect_label_confirmed"]
    assert "defect_label" not in empty


def test_withdrawal_updates_current_delta_and_hides_pending_score_on_old_pin(
    gold_api, calculation, monkeypatch
):
    from collections import Counter
    from datetime import UTC, timedelta
    from types import SimpleNamespace

    from app.domain.errors import ApplicationError
    from app.gold.common import canonical
    from app.gold.live_archive import analysis_page, archive, archived_result
    from app.gold.live_hours import AR_COVERAGE_PENDING
    from app.gold.live_view import LiveReadCache
    from app.gold.pipeline import SCORE_TABLES
    from app.gold.publications import Publisher, Snapshot
    from app.infrastructure.cache import LruCache

    _, root = gold_api
    source, _ = calculation
    original = Snapshot.open(root, require_gold_contract=True)
    scores = original.rows("quality_scores")
    target = max((r for r in scores if r["tipo_ventana"] == "HOUR"), key=lambda r: r["fin"])
    identity = target["id_resultado"]
    ready = next(r for r in original.rows("publication_scope_status") if r["scope_id"] == identity)
    pending = {**ready, "estado": "WAITING_DEPENDENCY", "reason_code": AR_COVERAGE_PENDING}

    class Withdrawal(dict):
        spilled = frozenset()
        withdrawn_scores = (identity,)

    rows = Withdrawal(
        {**{table: [] for table in SCORE_TABLES}, "publication_scope_status": [pending]}
    )
    publisher = Publisher(root, environment="test", plant="AV")
    options = dict(config_id="withdrawal", cutoff=CUTOFF.isoformat(), coverage=[], fact_bounds=())
    t0 = target["inicio"] - timedelta(hours=1)
    monkeypatch.setattr("app.gold.live_archive.live_epoch", lambda: t0)
    monkeypatch.setattr("app.gold.live_view.live_epoch", lambda: t0)
    settings = SimpleNamespace(
        resolved_gold_root=root,
        gold_query_max_rows=100000,
        gold_query_total_rows=300000,
        gold_live_timezone="Europe/Madrid",
    )
    moment = (target["fin"] + timedelta(hours=7)).replace(tzinfo=UTC)
    reads = LiveReadCache()
    assert (
        archived_result(settings, original.publication_id, identity, moment=moment, reads=reads)[
            "score"
        ]["id_resultado"]
        == identity
    )
    publisher.publish(source, rows, **options)
    current = Snapshot.open(root, require_gold_contract=True)
    for table in SCORE_TABLES:
        assert Counter(map(canonical, current.rows(table))) == Counter(
            canonical(r) for r in original.rows(table) if r["id_resultado"] != identity
        )
    assert pending in current.rows("publication_scope_status")
    assert publisher.publish(source, rows, **options)["status"] == "UNCHANGED"

    with pytest.raises(ApplicationError, match="pendiente de cobertura AR"):
        archived_result(settings, original.publication_id, identity, moment=moment, reads=reads)
    old_page = archive(settings, LruCache(4), moment=moment, publication_id=original.publication_id)
    results = [
        result
        for shift in old_page["shifts"]
        for hour in shift["hours"]
        for result in hour["results"]
    ]
    assert all(row["result_id"] != identity for row in results)
    assert any(
        row["reason"] == AR_COVERAGE_PENDING and row["total_penalty"] is None for row in results
    )

    analysis = analysis_page(
        settings,
        LruCache(4),
        target["inicio"],
        target["fin"],
        1,
        original.publication_id,
        reads=reads,
    )
    withdrawn = next(
        row
        for hour in analysis["hours"]
        for row in hour["results"]
        if row["reason"] == AR_COVERAGE_PENDING
    )
    assert withdrawn["state"] == "withdrawn"
    assert withdrawn["total_penalty"] is None


def test_archive_uses_existing_delta_pins_preserves_t0_and_applies_exact_age(
    gold_api, monkeypatch, calculation
):
    from copy import deepcopy
    from datetime import UTC, timedelta
    from types import SimpleNamespace

    from app.gold.live_archive import archive, archived_result
    from app.gold.publications import Snapshot
    from app.infrastructure.cache import LruCache

    _, root = gold_api
    settings = SimpleNamespace(
        resolved_gold_root=root,
        gold_query_max_rows=100000,
        gold_query_total_rows=300000,
        gold_live_timezone="Europe/Madrid",
    )
    snapshot = Snapshot.open(root, require_gold_contract=True)
    scores = snapshot.rows("quality_scores")
    score = max((r for r in scores if r["tipo_ventana"] == "HOUR"), key=lambda r: r["fin"])
    cutoff = score["fin"]
    t0 = cutoff.replace(hour=10, minute=20)
    monkeypatch.setattr("app.gold.live_archive.live_epoch", lambda: t0)
    monkeypatch.setattr("app.gold.live_view.live_epoch", lambda: t0)
    moment = (cutoff + timedelta(hours=7)).replace(tzinfo=UTC)  # Industrial UTC+1 in November.
    cache = LruCache(4)
    before = archive(settings, cache, moment=moment - timedelta(seconds=1))
    visible = archive(settings, cache, moment=moment, publication_id=snapshot.publication_id)
    assert before["eligible_until"] == cutoff - timedelta(hours=1)
    assert visible["eligible_until"] == cutoff
    assert visible["publication"] == snapshot.publication_id
    assert visible["shifts"][0]["partial_t0"]
    assert all(hour["end"] <= cutoff for shift in visible["shifts"] for hour in shift["hours"])
    assert visible["shifts"][0]["hours"][0]["state"] == "before_t0"
    rows = [
        r
        for shift in visible["shifts"]
        for h in shift["hours"]
        for r in h["results"]
        if r["result_id"]
    ]
    row = next(r for r in rows if r["result_id"] == score["id_resultado"])
    assert row["total_penalty"] == score["total_penalty"]
    result = archived_result(settings, visible["publication"], row["result_id"], moment=moment)
    assert result["score"] == score
    assert result["configuration"]["score"] and result["configuration"]["catalogs"]
    assert result["details"]["quality_score_components"]
    assert result["coverage"]
    assert not result["missing"]
    assert archive(settings, cache, moment=moment) == visible

    source, original_config = calculation
    revised_config = deepcopy(original_config)
    revised_config["weights"]["dar"] += 1
    run(
        source.root,
        root,
        bundle=bundle(),
        config=revised_config,
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
        recalculate_closed_ids={score["id_produccion"]},
        recalculation_reason="Synthetic revision for testing the archived publication pins",
    )
    revised = archive(settings, cache, moment=moment)
    assert revised["publication"] != visible["publication"]
    assert revised["previous_publication"] == visible["publication"]
    new_detail = archived_result(settings, revised["publication"], row["result_id"], moment=moment)
    assert new_detail["score"]["config_id"] != score["config_id"]
    assert (
        archived_result(settings, visible["publication"], row["result_id"], moment=moment) == result
    )


def test_zc_detail_prunes_shared_id_ranges_by_accredited_score_window(gold_api, monkeypatch):
    import json
    from datetime import UTC, timedelta
    from os import environ
    from time import perf_counter

    import pyarrow as pa
    import pyarrow.parquet as pq
    from deltalake import CommitProperties, DeltaTable
    from deltalake.transaction import AddAction

    from app.gold import live_view
    from app.gold.common import digest
    from app.gold.publications import Snapshot, promote_cas, reference
    from app.gold.schemas import SCHEMAS
    from app.infrastructure.cache import LruCache

    client, root = gold_api
    settings = client.app.state.settings
    moment = CUTOFF.replace(tzinfo=UTC) + timedelta(minutes=5)
    live = live_view.live_scores(settings, LruCache(1), moment=moment)
    result = next(row for hour in live.hours for row in hour.results if "ZC" in row.contributions)
    assert result.result_id
    from app.gold.industrial import BASES_BLOCK, _pack, base_block

    snap = Snapshot.open(root, scoped=True)
    ref = snap.ref("calculation_bases")
    location = root / ref["uri"]
    delta = DeltaTable(location)
    original_basis = snap.rows("zc_window_bases")[0]
    actions = []
    count = int(environ.get("FENIX_ZC_BENCH_FILES", "24"))
    for i in range(count):
        hour = original_basis["inicio"] - timedelta(days=8, hours=i)
        times = {
            "inicio": hour,
            "fin": hour + timedelta(hours=1),
            "corte": hour + timedelta(hours=1),
        }
        first, last = "0" + f"{i:063x}", "f" + f"{i:063x}"
        block = base_block(hour)
        path = location / f"{BASES_BLOCK}={block}" / f"historical-{i:04}.parquet"
        path.parent.mkdir(exist_ok=True)
        pq.write_table(
            pa.Table.from_pylist(
                [
                    _pack(
                        "calculation_bases",
                        "zc_window_bases",
                        dict(original_basis, **times, id_base_zc=identity),
                    )
                    for identity in (first, last)
                ],
                schema=SCHEMAS["calculation_bases"],
            ).drop([BASES_BLOCK]),
            path,
        )
        stats = {
            "numRecords": 2,
            "minValues": {"id_base_zc": first},
            "maxValues": {"id_base_zc": last},
            "nullCount": {},
        }
        for key, stamp in times.items():
            for field in ("minValues", "maxValues"):
                stats[field][key] = stamp.isoformat(timespec="microseconds")
            stats["nullCount"][key] = 0
        stats["nullCount"]["id_base_zc"] = 0
        actions.append(
            AddAction(
                path.relative_to(location).as_posix(),
                path.stat().st_size,
                {BASES_BLOCK: block},
                i,
                True,
                json.dumps(stats),
            )
        )

    operation = digest(["synthetic-history", count])
    delta.create_write_transaction(
        actions,
        "append",
        delta.schema(),
        commit_properties=CommitProperties(custom_metadata={"gold_operation_id": operation}),
    )
    delta.update_incremental()
    changed = reference(root, "calculation_bases", ref["uri"], delta.version(), operation)
    promote_cas(
        root,
        [changed],
        environment="test",
        plant="AV",
        input_id=None,
        operation_id=operation,
        coverage=[],
        contract=snap.manifest["contract"],
    )
    original = live_view._zc_detail_bases
    observations = []
    load = live_view.LiveReadCache.load

    def trace(self, key, q, factory, *args, **kwargs):
        data = load(self, key, q, factory, *args, **kwargs)
        observations.append(list(q.timings))
        return data

    monkeypatch.setattr(live_view.LiveReadCache, "load", trace)

    def request(method):
        monkeypatch.setattr(live_view, "_zc_detail_bases", method)
        reads = live_view.LiveReadCache()
        started = perf_counter()
        payload = live_view.detail(
            settings, operation, result.result_id, reads=reads, moment=moment
        )
        elapsed = (perf_counter() - started) * 1000
        started = perf_counter()
        assert (
            live_view.detail(settings, operation, result.result_id, reads=reads, moment=moment)
            == payload
        )
        warm = (perf_counter() - started) * 1000
        telemetry = next(row for row in observations[-2] if row["table"] == "zc_window_bases")
        return payload, elapsed, warm, telemetry

    def former_lookup(q, _score, ids):
        return [
            r for key in ids for r in live_view._by_key(q, "zc_window_bases", "id_base_zc", key)
        ]

    old, cold_before, warm_before, before = request(former_lookup)
    new, cold_after, warm_after, after = request(original)
    print(f"ZC before {before}, cold={cold_before:.1f} ms, reopen={warm_before:.1f} ms")
    print(f"ZC after {after}, cold={cold_after:.1f} ms, reopen={warm_after:.1f} ms")
    assert old == new
    assert new["zc_score_details"][0]["theoretical_count"] > 0
    assert before["candidate_files"] >= count
    assert after["candidate_files"] < before["candidate_files"]
    assert before["decoded"] - after["decoded"] >= 2 * count
    assert not observations[-1]

    trials = int(environ.get("FENIX_DETAIL_HTTP_TRIALS", "0"))
    if trials:
        from math import ceil
        from statistics import median

        from app.gold import api

        def http_detail(settings, publication, identity, *, reads=None, cached_only=False):
            return live_view.detail(
                settings,
                publication,
                identity,
                reads=trial_cache,
                moment=moment,
                cached_only=cached_only,
            )

        monkeypatch.setattr(api, "detail", http_detail)
        path = f"/api/live/scores/{operation}/{result.result_id}"
        samples = {"cold": [], "warm": []}
        for _ in range(trials):
            trial_cache = live_view.LiveReadCache()
            for phase in samples:
                started = perf_counter()
                response = client.get(path)
                samples[phase].append((perf_counter() - started) * 1000)
                assert response.status_code == 200
                assert response.json()["zc_score_details"][0]["theoretical_count"] > 0
        print(
            "FENIX_HTTP_DETAIL",
            {
                phase: {
                    "n": len(values),
                    "p50_ms": round(median(values), 2),
                    "p95_ms": round(sorted(values)[ceil(len(values) * 0.95) - 1], 2),
                    "max_ms": round(max(values), 2),
                }
                for phase, values in samples.items()
            },
        )


def test_zc_zf_handovers_use_distinct_confirmed_boundaries_and_keep_position():
    from datetime import timedelta

    from app.gold.live_view import _production_changes

    start = CUTOFF
    hot, cold, other = (start + timedelta(minutes=offset) for offset in (10, 65, 80))
    old = start - timedelta(hours=2)
    episodes = {
        ("AV31", 7, "ZC"): {("out", old, hot), ("in", hot, None)},
        ("AV31", 7, "ZF"): {("out", old, cold), ("in", cold, None)},
        ("AV31", 8, "ZC"): {("same-a", old, other), ("same-b", other, None)},
        ("AV32", 9, "ZF"): {("open", old, None), ("same-a", old, other), ("same-b", other, None)},
    }
    models = {
        key: {"codigo_modelo_botella": model}
        for key, model in [("out", "A"), ("in", "B"), ("same-a", "C"), ("same-b", "C")]
    }
    changes = _production_changes(episodes, models, start, start + timedelta(hours=2))
    assert [(row.line, row.machine, row.zone, row.at, row.kind) for row in changes] == [
        ("AV31", 7, "ZC", hot, "model"),
        ("AV31", 7, "ZF", cold, "model"),
        ("AV31", 8, "ZC", other, "production"),
    ]
    assert _production_changes(episodes, models, cold, other) == changes[1:]


def test_archive_trend_measures_21_shifts_without_widening_history_page(gold_api, monkeypatch):
    from datetime import UTC, timedelta
    from time import perf_counter

    from app.gold import live_archive
    from app.infrastructure.cache import LruCache

    client, _ = gold_api
    settings = client.app.state.settings
    moment = (CUTOFF + timedelta(hours=8)).replace(tzinfo=UTC)
    monkeypatch.setattr(live_archive, "live_epoch", lambda: CUTOFF - timedelta(days=18))
    monkeypatch.setattr("app.gold.live_view.live_epoch", lambda: CUTOFF - timedelta(days=18))
    query = live_archive.query_live
    telemetry = []

    def tracked(*args, **kwargs):
        q = query(*args, **kwargs)
        q.timings = []
        telemetry.append(q.timings)
        return q

    monkeypatch.setattr(live_archive, "query_live", tracked)
    cache = LruCache(4)

    def page(size):
        began = perf_counter()
        data = live_archive.archive(settings, cache, moment=moment, shift_count=size)
        print(f"Archive {size} shifts: {(perf_counter() - began) * 1000:.1f} ms {telemetry[-1]}")
        return data

    six, trend = page(6), page(21)
    assert len(six["shifts"]) == 6 and len(trend["shifts"]) == 21
    assert six["shifts"][-1]["start"] == trend["shifts"][-1]["start"]
    assert all(row["table"] != "quality_score_components" for row in telemetry[-1])
    earlier = live_archive.archive(settings, cache, before=six["next_before"], moment=moment)
    assert earlier["shifts"][-1]["start"] < six["shifts"][0]["start"]
    assert client.get("/api/live/archive?shifts=22").status_code == 422


def test_live_delivery_coalesces_concurrent_users_on_real_delta(gold_api, monkeypatch):
    import asyncio
    import statistics
    import tracemalloc
    from collections import Counter
    from datetime import UTC, timedelta
    from os import environ
    from threading import Event
    from time import perf_counter

    import httpx

    from app.gold import api as routes
    from app.gold import live_view
    from app.gold.publications import Snapshot
    from app.gold.score_policy import ScorePolicy

    client, root = gold_api
    snapshot = Snapshot.open(root, scoped=True)
    sample_score = snapshot.rows("quality_scores")[0]
    ScorePolicy(root, timezone="Europe/Madrid", interval=600).effective(
        CUTOFF, sample_score["config_id"], publication=snapshot.publication_id
    )
    moment = CUTOFF.replace(tzinfo=UTC) + timedelta(minutes=5)
    counts = Counter()
    opened_files: list[int] = []
    actual_rows = Snapshot.rows
    actual_scores = live_view.live_scores
    actual_detail = live_view.detail

    def rows(snapshot, name, **kwargs):
        original = kwargs.get("on_candidates")

        def candidates(n):
            opened_files.append(n)
            if original:
                original(n)

        kwargs["on_candidates"] = candidates
        counts[name] += 1
        return actual_rows(snapshot, name, **kwargs)

    def scores(settings, cache, **kwargs):
        panel = actual_scores(settings, cache, moment=moment, **kwargs)
        if panel is None:
            return None
        panel = panel.model_copy(deep=True)
        eligible = [
            result
            for hour in panel.hours
            for result in hour.results
            if result.result_id and result.total_penalty is not None
        ]
        eligible.sort(key=lambda score: score.cutoff or score.start, reverse=True)
        for index, result in enumerate(eligible):
            result.classification = "observed" if index < 3 else "good"
        return panel.model_copy(update={"stale": False})

    def details(settings, publication, result, **kwargs):
        counts["detail_calls"] += 1
        data = actual_detail(settings, publication, result, moment=moment, **kwargs)
        counts["detail_finished"] += 1
        return data

    monkeypatch.setattr(Snapshot, "rows", rows)
    monkeypatch.setattr(routes, "live_scores", scores)
    monkeypatch.setattr(routes, "detail", details)

    async def verify():
        metrics = []
        for users in (1, 5, 10, 20):
            counts.clear()
            opened_files.clear()
            app = create_app(client.app.state.settings)
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://localhost"
                ) as http,
            ):

                async def request(url):
                    began = perf_counter()
                    response = await http.get(url)
                    return response, (perf_counter() - began) * 1000

                measure_memory = environ.get("FENIX_BENCH_MEMORY") == "1"
                if measure_memory:
                    tracemalloc.start()
                try:
                    panels = await asyncio.gather(
                        *(request("/api/live/scores") for _ in range(users))
                    )
                    assert all(response.status_code == 200 for response, _ in panels)
                    assert counts["quality_scores"] == 1
                    panel = panels[0][0].json()
                    results = [
                        score
                        for hour in panel["hours"]
                        for score in hour["results"]
                        if score["result_id"] and score["total_penalty"] is not None
                    ]
                    assert results
                    targets = [row for row in results if row["classification"] == "observed"]
                    assert len(targets) == 3
                    urls = [
                        f"/api/live/scores/{panel['publication_id']}/{row['result_id']}"
                        for row in targets
                    ]
                    for _ in range(500):
                        if counts["detail_finished"] == len(urls):
                            break
                        await asyncio.sleep(0.01)
                    assert counts["detail_finished"] == len(urls)
                    await asyncio.sleep(0.05)
                    baseline = counts["quality_score_components"]
                    detail_scan_calls = counts["mia_score_details"]
                    calls_before = sum(opened_files)
                    details_http = await asyncio.gather(
                        *(request(urls[i % len(urls)]) for i in range(users))
                    )
                    assert all(response.status_code == 200 for response, _ in details_http)
                    assert counts["quality_score_components"] == baseline
                    assert counts["mia_score_details"] == detail_scan_calls
                    assert sum(opened_files) == calls_before
                    _, peak = tracemalloc.get_traced_memory()
                    backend_hits = counts["detail_calls"] - len(urls)
                    assert min(users, len(urls)) <= backend_hits <= users
                    executor = app.state.score_query_executor
                    background, interactive, release = Event(), Event(), Event()

                    def block(started, release=release):
                        started.set()
                        assert release.wait(5)

                    job = asyncio.create_task(
                        executor.execute(
                            lambda started=background: block(started), low_priority=True
                        )
                    )
                    assert await asyncio.to_thread(background.wait, 1)
                    foreground = asyncio.create_task(
                        executor.execute(lambda started=interactive: block(started))
                    )
                    try:
                        assert await asyncio.to_thread(interactive.wait, 1)
                        responses = await asyncio.wait_for(
                            asyncio.gather(
                                *(
                                    request(path)
                                    for i in range(users)
                                    for path in (
                                        "/api/live/configuration",
                                        "/api/live/scores",
                                        urls[i % len(urls)],
                                    )
                                )
                            ),
                            timeout=3,
                        )
                        assert all(response.status_code == 200 for response, _ in responses)
                        assert counts["quality_scores"] == 1
                        assert sum(opened_files) == calls_before
                    finally:
                        release.set()
                        await asyncio.gather(job, foreground)
                    panel_times = sorted(ms for _, ms in panels)
                    detail_times = sorted(ms for _, ms in details_http)
                    p95_idx = (95 * len(panels) + 99) // 100 - 1
                    metrics.append(
                        {
                            "users": users,
                            "panel_p50_ms": round(statistics.median(panel_times), 2),
                            "panel_p95_ms": round(panel_times[p95_idx], 2),
                            "warm_p50_ms": round(statistics.median(detail_times), 2),
                            "warm_p95_ms": round(detail_times[p95_idx], 2),
                            "warm_served": users,
                            "backend_cache_hits": backend_hits,
                            "initial_candidate_parquet": calls_before,
                            "warm_parquet": sum(opened_files) - calls_before,
                            "peak_python_kib": round(peak / 1024),
                            "errors": 0,
                        }
                    )
                finally:
                    tracemalloc.stop()
        print(f"FENIX_MULTIUSER {metrics}")

    asyncio.run(verify())


def test_sse_stream_reports_only_effective_revisions_and_reuses_one_observer():
    import asyncio
    from types import SimpleNamespace

    from app.gold.live_delivery import LiveDelivery

    async def verify():
        delivery = LiveDelivery(None, None, None)
        first = {"live": "a", "archive": "x"}
        second = {"live": "b", "archive": "x"}
        delivery._version = lambda: state.version
        state = SimpleNamespace(version=first)
        changed = delivery.changed
        delivery.start_observer()
        await asyncio.wait_for(changed.wait(), 4)
        observer = delivery.observer
        one, two = delivery.events(), delivery.events()
        try:
            assert await anext(one) == await anext(two) == "retry: 3000\n\n"
            assert '"live": "a"' in await anext(one)
            assert '"archive": "x"' in await anext(two)
            assert delivery.observer is observer
            state.version = second
            assert '"live": "b"' in await asyncio.wait_for(anext(one), 4)
            assert '"live": "b"' in await anext(two)
        finally:
            await one.aclose()
            await two.aclose()
            await delivery.close()

    asyncio.run(verify())


def test_history_analysis_pages_keep_exact_official_closure(gold_api, monkeypatch):
    from datetime import timedelta

    from app.gold.publications import Snapshot

    client, root = gold_api
    snapshot = Snapshot.open(root, scoped=True)
    score = max(
        (row for row in snapshot.rows("quality_scores") if row["tipo_ventana"] == "HOUR"),
        key=lambda row: row["fin"],
    )
    end = score["fin"]
    first = end - timedelta(hours=2)
    t0 = first + timedelta(minutes=20)
    monkeypatch.setattr("app.gold.live_archive.live_epoch", lambda: t0)
    monkeypatch.setattr("app.gold.live_view.live_epoch", lambda: t0)
    bounds = client.get("/api/live/archive/analysis/bounds")
    assert bounds.status_code == 200
    assert bounds.json()["t0"] == t0.isoformat()
    query = {
        "after": first.isoformat(),
        "before": end.isoformat(),
        "hours": 1,
        "publication": snapshot.publication_id,
        "production": score["id_produccion"],
    }
    address = "/api/live/archive/analysis"
    response = client.get(address, params=query)
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["publication"] == snapshot.publication_id
    matched = next(
        x
        for hour in page["hours"]
        for x in hour["results"]
        if x["result_id"] == score["id_resultado"]
    )
    assert matched["total_penalty"] == score["total_penalty"]
    assert matched["configuration_version"] == score["config_id"]
    assert matched["contributions"]
    older = client.get(address, params=query | {"before": page["next_before"]})
    assert older.status_code == 200, older.text
    assert older.json()["next_before"] is None
    assert all(hour["end"] <= page["next_before"] for hour in older.json()["hours"])
    assert client.get(address, params=query | {"after": t0.isoformat()}).status_code == 422
    assert Snapshot.open(root, scoped=True).publication_id == snapshot.publication_id
