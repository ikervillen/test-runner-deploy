"""Superseded Gold input generations are measurable and removable."""

import os
from datetime import datetime
from types import SimpleNamespace

import pyarrow as pa
import pytest

from app.gold.common import IntegrityError, atomic_json
from app.gold.evidence import Evidence, pin_reader, release_unreferenced, save
from app.gold.independent_inputs import release_stale_inputs
from app.gold.publications import promote


def _table(left, right):
    return pa.table(
        {
            "origen_fenix": ["AV21", "AV21"],
            "FECHA": [datetime(2026, 11, 20, 8), datetime(2026, 11, 20, 8, 10)],
            "value": [left, right],
        }
    )


def _files(root):
    return [path for path in root.rglob("*") if path.is_file() and path.name != "current.json"]


def _publish_three(root):
    first = save(root, {"lane": "live"}, {"CONT_ZC": _table(1, 2)}, window_seconds=600)
    second = save(
        root, {"lane": "live"}, {"CONT_ZC": _table(1, 3)}, window_seconds=600, reuse=first
    )
    third = save(
        root, {"lane": "live"}, {"CONT_ZC": _table(4, 3)}, window_seconds=600, reuse=second
    )
    return first, second, third


def test_dry_run_matches_release_of_unpinned_input_generations(tmp_path):
    root = tmp_path / "inputs"
    first, second, third = _publish_three(root)
    orphan = root / "data" / "orphan.parquet"
    orphan.write_bytes(b"x" * 4096)
    before = _files(root)
    before_bytes = sum(path.stat().st_size for path in before)

    estimate = release_unreferenced(root, apply=False)
    assert estimate[0] >= 2
    assert estimate[1] >= 4096
    assert release_unreferenced(root, apply=True) == estimate

    after = _files(root)
    after_bytes = sum(path.stat().st_size for path in after)
    assert len(before) - len(after) == estimate[0]
    assert before_bytes - after_bytes == estimate[1]
    assert not orphan.exists()
    assert not (root / f"{first.publication_id}.json").exists()
    assert Evidence.open(root).publication_id == third.publication_id
    assert Evidence.open(root).table("CONT_ZC", max_rows=2).equals(_table(4, 3))
    assert (
        Evidence.open(root, second.publication_id).table("CONT_ZC", max_rows=2).equals(_table(1, 3))
    )
    assert release_unreferenced(root, apply=False) == (0, 0, 0)
    latest = third
    for step in range(10):
        latest = save(
            root,
            {"lane": "live", "step": step},
            {"CONT_ZC": _table(step, 3)},
            window_seconds=600,
            reuse=latest,
        )
        release_unreferenced(root, apply=True)
    assert len(_files(root)) <= 8


def test_published_pin_and_pending_operation_keep_their_input_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("FENIX_RELEASE", "apply")
    root = tmp_path / "inputs"
    first, _second, third = _publish_three(root)
    gold = tmp_path
    published = gold / "published"
    promote(
        published,
        [],
        environment="test",
        plant="aiala",
        input_id=first.publication_id,
        operation_id="ab" * 32,
        generation=1,
        previous=None,
        coverage=[],
    )
    atomic_json(
        published / "operations" / "pending.json",
        {"state": "PENDING", "input_publication_id": first.publication_id},
    )
    assert release_stale_inputs(SimpleNamespace(gold=gold)) == (0, 0, 0)
    assert (root / f"{first.publication_id}.json").exists()
    assert Evidence.open(root, first.publication_id).publication_id == first.publication_id
    assert Evidence.open(root).publication_id == third.publication_id

    atomic_json(
        published / "operations" / "pending.json",
        {"state": "ACKNOWLEDGED", "input_publication_id": first.publication_id},
    )
    (published / "current.json").unlink()
    (published / "publications").mkdir(exist_ok=True)
    for path in (published / "publications").glob("*.json"):
        path.unlink()
    # The published pin is gone and the operation is acknowledged, so the first
    # generation is no longer required. The previous pin still protects the second.
    estimate = release_unreferenced(root, apply=False)
    assert estimate[0] >= 1
    assert (root / f"{first.publication_id}.json").exists()
    release_stale_inputs(SimpleNamespace(gold=gold))
    assert not (root / f"{first.publication_id}.json").exists()


def test_reader_of_generation_a_survives_publications_b_and_c(tmp_path):
    root = tmp_path / "inputs"
    first, _second, third = _publish_three(root)
    with pin_reader(root, first.publication_id):
        fourth = save(
            root,
            {"lane": "live", "step": "b"},
            {"CONT_ZC": _table(5, 3)},
            window_seconds=600,
            reuse=third,
        )
        release_unreferenced(root, apply=True)
        save(
            root,
            {"lane": "live", "step": "c"},
            {"CONT_ZC": _table(6, 3)},
            window_seconds=600,
            reuse=fourth,
        )
        release_unreferenced(root, apply=True)
        assert Evidence.open(root, first.publication_id).publication_id == first.publication_id
    release_unreferenced(root, apply=True)
    assert not (root / f"{first.publication_id}.json").exists()


def test_corrupt_or_incomplete_pin_deletes_nothing(tmp_path):
    root = tmp_path / "inputs"
    _, _, current = _publish_three(root)
    orphan = root / "data" / "orphan.parquet"
    orphan.write_bytes(b"y" * 128)
    manifest = root / f"{current.publication_id}.json"
    original = manifest.read_bytes()
    before = set(_files(root))
    manifest.write_text("{", encoding="utf-8")
    with pytest.raises(IntegrityError):
        release_unreferenced(root, apply=True)
    assert set(_files(root)) == before

    manifest.write_bytes(original)
    # A glob can return the orphan or a superseded fragment before a pinned one.
    fragment = next(current.parts(current.document["tables"][0]))
    referenced = root / fragment["uri"]
    assert referenced != orphan and referenced in before
    referenced.unlink()
    with pytest.raises(IntegrityError):
        release_unreferenced(root, apply=True)
    assert set(_files(root)) == before - {referenced}


def test_hardlink_reports_logical_bytes_without_physical_recovery(tmp_path):
    root = tmp_path / "inputs"
    _publish_three(root)
    release_unreferenced(root, apply=True)
    orphan = root / "data" / "linked.parquet"
    payload = b"z" * 2048
    orphan.write_bytes(payload)
    held = tmp_path / "held.parquet"
    os.link(orphan, held)
    assert release_unreferenced(root, apply=True) == (1, 2048, 0)
    assert not orphan.exists()
    assert held.read_bytes() == payload


def test_release_is_bounded_and_resumes(tmp_path):
    root = tmp_path / "inputs"
    _publish_three(root)
    for number in range(5):
        (root / "data" / f"extra-{number}.parquet").write_bytes(b"e" * 10)
    pending = release_unreferenced(root, apply=False)[0]
    assert pending >= 5
    assert release_unreferenced(root, apply=True, limit=2)[0] == 2
    assert release_unreferenced(root, apply=False)[0] == pending - 2


def test_automatic_release_stays_off_until_requested(tmp_path, monkeypatch):
    root = tmp_path / "inputs"
    first, _second, _third = _publish_three(root)
    monkeypatch.delenv("FENIX_RELEASE", raising=False)
    assert release_stale_inputs(SimpleNamespace(gold=tmp_path)) == (0, 0, 0)
    assert (root / f"{first.publication_id}.json").exists()
