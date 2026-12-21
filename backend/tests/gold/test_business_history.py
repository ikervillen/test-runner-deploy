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

    current_table = current.table("score_components")
    fragment = Path(current_table.file_uris()[0])
    hidden = fragment.with_suffix(".backup")
    fragment.rename(hidden)
    blocked = business_history.advance(root, seconds=30, floor=floor)
    assert blocked["status"] == "HISTORY_DATA_MISSING"
    assert blocked["blocked"]["publication"] == legacy["publication_id"]
    assert "business_history" not in Snapshot.open(root, scoped=True).manifest
    held = maintain_live(root, seconds=30, phase=0, history_pending=True)
    assert held["status"] == "MAINTAINED"
    assert held["isolated_dependencies"] == [
        {"scope": "historical_delta", "reason": "archive_pending"}
    ]
    assert held["files"] == 0
    hidden.rename(fragment)

    for _ in range(24):
        state = business_history.advance(root, seconds=30, floor=floor)
        if state["status"] != "VERIFYING":
            break
    assert state["status"] == "INDEPENDENT", state
    assert state["recovered"] > 0
    released = maintain_live(root, seconds=30, phase=0, now=datetime.now(UTC) + timedelta(days=2))
    assert released["physical_bytes_released"] > 0
    assert not any((root / "tables" / name).exists() for name in LEGACY_TABLES)
    head = Snapshot.open(root, scoped=True)
    assert head.rows("quality_scores") == scores
    after = simulate(settings, head.publication_id, score["id_resultado"], change, moment=when)
    assert after["official"] == before["official"]
    assert after["simulated"] == before["simulated"]


def test_history_advance_persists_a_score_when_setup_reads_exceed_the_budget(tmp_path, monkeypatch):
    from time import sleep

    from app.gold.industrial import migrate

    from .test_industrial import _create_legacy_176_store

    _, root, _, _ = _create_legacy_176_store(tmp_path, historical_pins=True)
    migrate(root, min_free_bytes=0, cleanup=False)
    scores = Snapshot.open(root, scoped=True).rows("quality_scores")
    floor = min(row["inicio"] for row in scores)
    monkeypatch.setenv("FENIX_LIVE_T0", floor.isoformat())

    reads = {"hour": 0, "package": 0}
    real_hour = business_history._hour_rows
    real_package = business_history._package

    def slow_hour(*args, **kwargs):
        reads["hour"] += 1
        sleep(0.08)
        return real_hour(*args, **kwargs)

    def slow_package(*args, **kwargs):
        reads["package"] += 1
        sleep(0.08)
        return real_package(*args, **kwargs)

    monkeypatch.setattr(business_history, "_hour_rows", slow_hour)
    monkeypatch.setattr(business_history, "_package", slow_package)

    first = business_history.advance(root, seconds=0.05, floor=floor)
    saved = read_json(root / "history-cutover.json")
    assert first["status"] == "VERIFYING"
    assert saved["verified"] > 0
    hour_reads = reads["hour"]
    package_reads = reads["package"]

    second = business_history.advance(root, seconds=0.05, floor=floor)
    progressed = read_json(root / "history-cutover.json")
    assert second["status"] in {"VERIFYING", "IMPORTING_REVISIONS", "INDEPENDENT"}
    assert progressed["verified"] > saved["verified"] or progressed.get("next_hour") != saved.get(
        "next_hour"
    )
    if progressed.get("next_hour") == saved.get("next_hour"):
        assert reads["hour"] == hour_reads
    assert reads["package"] >= package_reads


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
