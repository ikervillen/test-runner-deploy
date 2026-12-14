import sqlite3
from contextlib import closing
from datetime import UTC, timedelta

import pytest

from app.gold import compact_results as compact
from app.gold.common import IntegrityError
from app.gold.pipeline import run
from app.gold.publications import Snapshot, envelope, promote
from app.gold.score_policy import amend
from app.gold.score_simulation import simulate

from .test_live_retention import _write
from .test_score_policy import CUTOFF, base_score, bundle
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


def test_catch_up_records_correction_and_withdrawal_without_reimporting_hours(
    gold_api, calculation, native, tmp_path, monkeypatch
):
    _, root = gold_api
    _, score, original = base_score(root)
    target_id = score["id_resultado"]
    monkeypatch.setenv("FENIX_LIVE_T0", score["inicio"].isoformat())
    target = tmp_path / "results.sqlite"
    cap = 128 * 1024 * 1024
    compact.migrate(root, target, hours=1, until=score["fin"], max_bytes=cap)
    old_ref = compact.read(target, target_id)["score"]
    evidence, _ = calculation
    revised = {
        "weights.categories.Critico": original["score"]["weights"]["categories"]["Critico"] + 1
    }
    run(
        evidence.root,
        root,
        bundle=bundle(),
        config=amend(original["score"], revised),
        cutoff=CUTOFF,
        environment="test",
        plant="AV",
        recalculate_closed_ids={score["id_produccion"]},
        recalculation_reason="Test",
    )
    assert compact.catch_up(root, target, max_bytes=cap)["status"] == "CAUGHT_UP"
    assert compact.read(target, target_id)["score"]["config_id"] != old_ref["config_id"]
    assert compact.catch_up(root, target, max_bytes=cap)["publications_applied"] == 0

    pointer, manifest = envelope(root)
    snapshot = Snapshot.open(root, scoped=True)
    operation = "test-withdrawal"
    refs = {ref["name"]: ref for ref in manifest["tables"]}
    for name, key in (("quality_scores", "id_resultado"), ("publication_scope_status", "scope_id")):
        refs[name] = _write(
            root, name, [r for r in snapshot.rows(name) if r[key] != target_id], operation
        )
    promote(
        root,
        list(refs.values()),
        environment="test",
        plant="AV",
        input_id=manifest["input_publication_id"],
        operation_id=operation,
        generation=pointer["generation"] + 1,
        previous=pointer["publication_id"],
        coverage=[],
    )
    withdrawn = compact.catch_up(root, target, max_bytes=cap)
    assert withdrawn["withdrawn"] == 1
    assert compact.read(target, target_id) is None
    with closing(sqlite3.connect(target)) as reader:
        history = reader.execute(
            "SELECT action FROM revisions WHERE result_id=?", (target_id,)
        ).fetchall()
    assert {row[0] for row in history} == {"REVISED", "WITHDRAWN"}
