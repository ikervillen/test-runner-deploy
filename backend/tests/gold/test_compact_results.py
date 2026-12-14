import sqlite3
from contextlib import closing
from datetime import UTC, timedelta

import pytest

from app.gold import compact_results as compact
from app.gold.common import IntegrityError
from app.gold.score_simulation import simulate

from .test_score_policy import CUTOFF, base_score
from .test_score_policy import calculation as calculation
from .test_score_policy import gold_api as gold_api
from .test_score_policy import native as native


def test_compact_migration_resumes_and_preserves_simulation(
    gold_api, native, tmp_path, monkeypatch
):
    client, root = gold_api
    snapshot, score, config = base_score(root)
    start = score["inicio"]
    until = score["fin"] + timedelta(hours=1)
    monkeypatch.setenv("FENIX_LIVE_T0", start.isoformat())
    target = tmp_path / "results.sqlite"
    options = dict(hours=1, until=until, max_bytes=128 * 1024 * 1024)
    original = (root / "current.json").read_bytes()
    initial = compact.migrate(root, target, **options)
    assert initial["status"] == "PARTIAL"
    assert initial["source_publication"] == snapshot.publication_id
    record = compact.read(target, score["id_resultado"])
    assert record["score"]["total_penalty"] == score["total_penalty"]
    assert "basis_publication_id" not in record["score"]
    assert record["config"] == config
    assert record["reference"]["mia_reference_sets"]
    changes = {
        "weights.categories.Critico": config["score"]["weights"]["categories"]["Critico"] + 1
    }
    old = simulate(
        client.app.state.settings,
        snapshot.publication_id,
        score["id_resultado"],
        changes,
        moment=CUTOFF.replace(tzinfo=UTC) + timedelta(hours=10),
    )
    assert compact.replay(record, changes) == old
    settings = client.app.state.settings.model_copy(update={"gold_compact_results": target})
    assert (
        simulate(
            settings,
            snapshot.publication_id,
            score["id_resultado"],
            changes,
            moment=CUTOFF.replace(tzinfo=UTC) + timedelta(hours=10),
        )
        == old
    )
    with closing(sqlite3.connect(target)) as reader:
        reader.execute("BEGIN")
        prior = reader.execute("SELECT next_hour FROM migration").fetchone()
        done = compact.migrate(root, target, **options)
        assert done["status"] == "PINNED_COPY_COMPLETE"
        assert reader.execute("SELECT next_hour FROM migration").fetchone() == prior
    before = target.read_bytes()
    rerun = compact.migrate(root, target, **options)
    assert rerun["next_hour"] == done["next_hour"]
    assert rerun["imported"] == done["imported"]
    assert rerun["simulator_verified"] == done["simulator_verified"]
    assert target.read_bytes() == before
    assert (root / "current.json").read_bytes() == original


def test_migration_rolls_back_hour_if_bases_cannot_be_accredited(
    gold_api, native, tmp_path, monkeypatch
):
    _, root = gold_api
    _, score, _ = base_score(root)
    monkeypatch.setenv("FENIX_LIVE_T0", score["inicio"].isoformat())
    target = tmp_path / "results.sqlite"

    def fail(_):
        raise IntegrityError("base no acreditada")

    monkeypatch.setattr(compact, "replay", fail)
    with pytest.raises(IntegrityError, match="base no acreditada"):
        compact.migrate(root, target, hours=1, until=score["fin"], max_bytes=128 * 1024 * 1024)
    assert compact.read(target, score["id_resultado"]) is None
    with closing(sqlite3.connect(target)) as reader:
        assert reader.execute("SELECT imported, verified FROM migration").fetchone() == (0, 0)
        assert reader.execute("SELECT COUNT(*) FROM objects").fetchone() == (0,)
