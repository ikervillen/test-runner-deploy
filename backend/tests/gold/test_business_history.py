import pytest

from app.gold import business_history
from app.gold.business_history import _append, _revision_row, resume, revision
from app.gold.common import digest, read_json
from app.gold.publications import Snapshot

from .test_api import calculation as calculation
from .test_api import gold_api as gold_api


def test_missing_historical_components_recover_and_release_without_changing_scores(
    tmp_path, monkeypatch
):
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    from app.config import Settings
    from app.gold.industrial import LEGACY_TABLES, migrate
    from app.gold.live_retention import _load_scores, _tables_for
    from app.gold.maintenance import maintain_live
    from app.gold.publications import MissingDeltaData
    from app.gold.score_simulation import simulate
    from app.gold.scoring import has_official_total

    from .test_industrial import _create_legacy_176_store

    _, root, _, legacy = _create_legacy_176_store(tmp_path, historical_pins=True)
    original = Snapshot.open(root, publication_id=legacy["publication_id"], scoped=True)
    migrate(root, min_free_bytes=0, cleanup=False)
    current = Snapshot.open(root, scoped=True)
    scores = current.rows("quality_scores")
    score = next(
        row
        for row in scores
        if row["tipo_ventana"] == "HOUR" and has_official_total(row["formula_version"])
    )
    floor = min(row["inicio"] for row in scores)
    monkeypatch.setenv("FENIX_LIVE_T0", floor.isoformat())
    settings = Settings(data_root=tmp_path / "source", data_backend="gold", gold_root=root)
    when = (score["fin"] + timedelta(days=1)).replace(tzinfo=UTC)
    change = {"weights.dar": 12}
    before = simulate(settings, current.publication_id, score["id_resultado"], change, moment=when)
    legacy_parts = original.rows("quality_score_components")
    missing = Path(original.table("quality_score_components").file_uris()[0])
    missing.unlink()
    with pytest.raises(MissingDeltaData) as error:
        original.rows("quality_score_components")
    assert error.value.details["delta_version"] == 0
    assert error.value.details["missing_file"].endswith(missing.name)

    raw = _load_scores(root, legacy, result_ids=[score["id_resultado"]])
    archived = _tables_for(root, legacy, raw)
    assert archived["quality_score_components"] == [
        row for row in legacy_parts if row["id_resultado"] == score["id_resultado"]
    ]

    state = business_history.advance(root, seconds=30, floor=floor)
    assert state["status"] == "INDEPENDENT", state
    released = maintain_live(root, seconds=30, phase=0, now=datetime.now(UTC) + timedelta(days=2))
    assert released["physical_bytes_released"] > 0
    assert not any((root / "tables" / name).exists() for name in LEGACY_TABLES)
    head = Snapshot.open(root, scoped=True)
    assert head.rows("quality_scores") == scores
    after = simulate(settings, head.publication_id, score["id_resultado"], change, moment=when)
    assert after["official"] == before["official"]
    assert after["simulated"] == before["simulated"]


def test_six_table_independence_recalculates_in_batches_without_historical_pins(
    tmp_path, monkeypatch
):
    from datetime import UTC, timedelta
    from time import perf_counter

    from app.config import Settings
    from app.gold.business_history import basis_publication
    from app.gold.industrial import migrate
    from app.gold.score_simulation import simulate

    from .test_industrial import _create_legacy_176_store

    _, root, _, _ = _create_legacy_176_store(tmp_path, historical_pins=True)
    migrate(root, min_free_bytes=0, cleanup=False)
    current = Snapshot.open(root, scoped=True)
    scores = current.rows("quality_scores")
    floor = min(row["inicio"] for row in scores)
    monkeypatch.setenv("FENIX_LIVE_T0", floor.isoformat())
    assert all(basis_publication(current, score) is None for score in scores)

    settings = Settings(data_root=tmp_path / "source", data_backend="gold", gold_root=root)
    score = next(row for row in scores if row["tipo_ventana"] == "HOUR")
    when = (score["fin"] + timedelta(days=1)).replace(tzinfo=UTC)
    before = simulate(
        settings, current.publication_id, score["id_resultado"], {"weights.dar": 12}, moment=when
    )

    started = perf_counter()
    state = business_history.advance(root, seconds=45, floor=floor)
    elapsed = perf_counter() - started
    assert state["status"] == "INDEPENDENT", state
    assert state["verified"] == len(
        [row for row in scores if row.get("vigente") is not False and row["corte"] > floor]
    )
    assert elapsed < 30
    opened = []
    real_open = Snapshot.open

    def tracked(path, *args, **kwargs):
        opened.append(kwargs.get("publication_id"))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Snapshot, "open", tracked)
    head = Snapshot.open(root, scoped=True)
    head.rows("quality_scores")
    head.rows("quality_score_components")
    after = simulate(
        settings, head.publication_id, score["id_resultado"], {"weights.dar": 12}, moment=when
    )
    assert {k: v for k, v in before.items() if k != "publication_id"} == {
        k: v for k, v in after.items() if k != "publication_id"
    }
    assert all(pin in {None, head.publication_id} for pin in opened)


def test_interrupted_business_append_reuses_the_committed_delta_revision(gold_api, monkeypatch):
    _, root = gold_api
    head = Snapshot.open(root, scoped=True)
    semantic = {"score": {"config_id": "original", "total_penalty": 18}}
    key = digest(semantic)
    record = {
        "revision": key,
        "id_resultado": "sample",
        "semantic": semantic,
        "action": "WITHDRAWN",
    }

    def interrupt(*args, **kwargs):
        raise RuntimeError("interrupted after Delta append")

    with monkeypatch.context() as patch:
        patch.setattr(business_history, "promote", interrupt)
        with pytest.raises(RuntimeError, match="interrupted after Delta append"):
            _append(root, head, {"processing_state": {key: _revision_row(record)}})
    assert Snapshot.open(root, scoped=True).publication_id == head.publication_id
    pending = next((root / "operations").glob("business-*.json"))
    state = read_json(pending)
    resume(root, pending, state)
    confirmed = Snapshot.open(root, scoped=True)
    assert confirmed.ref("processing_state")["delta_version"] == (
        head.ref("processing_state")["delta_version"] + 1
    )
    assert revision(root, key) == record
    assert "rows" not in read_json(pending)
