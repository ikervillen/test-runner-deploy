"""Superseded Gold input generations are measurable and removable."""

from datetime import datetime
from types import SimpleNamespace

import pyarrow as pa

from app.gold.common import atomic_json
from app.gold.evidence import Evidence, release_unreferenced, save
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
    assert Evidence.open(root, second.publication_id).table("CONT_ZC", max_rows=2).equals(
        _table(1, 3)
    )
    assert release_unreferenced(root, apply=False) == (0, 0)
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


def test_published_pin_and_pending_operation_keep_their_input_generation(tmp_path):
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
    assert release_stale_inputs(SimpleNamespace(gold=gold)) == (0, 0)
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
