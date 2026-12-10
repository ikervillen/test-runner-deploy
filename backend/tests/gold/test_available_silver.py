"""The live cut uses Silver data that is already stored, then the API returns it."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.factory import create_app
from app.gold.independent_inputs import cutoff
from app.gold.pipeline import run
from app.gold.publications import Snapshot

from .test_independent import industrial_evidence, save
from .test_pipeline import CUTOFF, START, bundle


def test_live_scores_the_stored_slot_and_the_api_returns_every_component(tmp_path, monkeypatch):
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
    old_end = START + timedelta(hours=1)
    evidence = save(
        evidence.root,
        dict(
            evidence.document,
            coverage=coverage,
            retry_closures=[
                ["production-0", START.isoformat(), old_end.isoformat(), old_end.isoformat()]
            ],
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

    repeated = run(evidence.root, output, confirmed_input=evidence, **options)
    assert repeated["status"] == "UNCHANGED"
    assert Snapshot.open(output).publication_id == published.publication_id
