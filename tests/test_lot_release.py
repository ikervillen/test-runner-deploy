"""Superseded Exchange lot generations are measurable and removable."""

import json
from time import time

import pytest

from ingesta_delta_lake.common import IntegrityError, digest
from ingesta_delta_lake.pipeline_lot_index import LOT_SCHEMA, LotIndex
from ingesta_delta_lake.pipeline_lots import (
    _commit_pointer,
    maintain_lots,
    pin_reader,
    release_lot_files,
)
from ingesta_delta_lake.pipeline_publications import immutable_json
from ingesta_delta_lake.runtime import atomic_json


def _measure(root):
    files = [path for path in root.rglob("*") if path.is_file() and path.name != "current.json"]
    return len(files), sum(path.stat().st_size for path in files)


def _publish(root, lots_root):
    value = {
        "schema_id": LOT_SCHEMA,
        "owner": "owner",
        "frontier": None,
        "lots_root": lots_root,
    }
    identity = digest(value)
    immutable_json(root / f"{identity}.json", value)
    _commit_pointer(root, identity)
    return identity


def test_third_lot_generation_releases_the_unreferenced_pages_and_records(tmp_path, monkeypatch):
    monkeypatch.setenv("FENIX_RELEASE", "apply")
    root = tmp_path / "lots"
    index = LotIndex(root / "pages")
    records = root / "records"
    records.mkdir(parents=True)
    entries = {}
    for number in range(120):
        lot_id = digest(number)
        record = digest(("record", number))
        immutable_json(records / f"{record}.json", {"lot_id": lot_id, "n": number})
        entries[lot_id] = [record, False]
    first_root = index.update(None, entries)
    first = _publish(root, first_root)

    changed = next(iter(entries))
    replacement = digest(("record", "changed"))
    immutable_json(records / f"{replacement}.json", {"lot_id": changed, "n": "changed"})
    second_root = index.update(first_root, {changed: [replacement, True]})
    second = _publish(root, second_root)

    other = next(lot_id for lot_id in entries if lot_id != changed)
    again = digest(("record", "again"))
    immutable_json(records / f"{again}.json", {"lot_id": other, "n": "again"})
    third_root = index.update(second_root, {other: [again, False]})
    value = {
        "schema_id": LOT_SCHEMA,
        "owner": "owner",
        "frontier": None,
        "lots_root": third_root,
    }
    third = digest(value)
    immutable_json(root / f"{third}.json", value)
    # Pointer moves first; dry-run and apply must report the same reclaim.
    atomic_json(
        root / "current.json",
        {"publication_id": third, "previous_publication_id": second},
    )
    before = _measure(root)
    estimate = release_lot_files(root, apply=False)
    assert estimate[0] >= 1
    assert estimate[1] > 0
    assert release_lot_files(root, apply=True) == estimate
    after = _measure(root)
    assert before[0] - after[0] == estimate[0]
    assert before[1] - after[1] == estimate[1]
    assert not (root / f"{first}.json").exists()
    assert (root / f"{second}.json").is_file()
    assert (root / f"{third}.json").is_file()
    assert release_lot_files(root, apply=False) == (0, 0, 0)

    two_generations = after[0]
    for step in range(10):
        lot_id = digest(step % 120)
        record = digest(("record", "step", step))
        immutable_json(records / f"{record}.json", {"lot_id": lot_id, "n": step})
        current = json.loads((root / "current.json").read_text(encoding="utf-8"))
        # The index root of the publication that is current.
        page = json.loads((root / f"{current['publication_id']}.json").read_text(encoding="utf-8"))
        _publish(root, index.update(page["lots_root"], {lot_id: [record, False]}))
    bounded = _measure(root)
    assert bounded[0] <= two_generations + 8

    orphan = root / "records" / f"{digest('orphan')}.json"
    orphan.write_bytes(b"x" * 4096)
    assert release_lot_files(root, apply=False) == (1, 4096, 4096)
    assert release_lot_files(root, apply=True) == (1, 4096, 4096)
    assert not orphan.exists()
    assert release_lot_files(root, apply=False) == (0, 0, 0)


def test_gold_reads_generation_a_while_ingesta_publishes_b_and_c(tmp_path, monkeypatch):
    from ingesta_delta_lake.pipeline_lot_index import checked_json

    monkeypatch.setenv("FENIX_RELEASE", "apply")
    root = tmp_path / "lots"
    index = LotIndex(root / "pages")
    records = root / "records"
    records.mkdir(parents=True)
    lot_id = digest("lot")
    record = digest(("record", "a"))
    immutable_json(records / f"{record}.json", {"lot_id": lot_id, "n": "a"})
    root_a = index.update(None, {lot_id: [record, False]})
    generation_a = _publish(root, root_a)
    current_root = root_a
    with pin_reader(root, generation_a):
        for name in ("b", "c"):
            replacement = digest(("record", name))
            immutable_json(records / f"{replacement}.json", {"lot_id": lot_id, "n": name})
            current_root = index.update(current_root, {lot_id: [replacement, True]})
            _publish(root, current_root)
        assert checked_json(root, generation_a)["lots_root"] == root_a
    release_lot_files(root, apply=True)
    assert not (root / f"{generation_a}.json").exists()


def test_automatic_cleanup_is_bounded_despite_a_missing_legacy_lot_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("FENIX_RELEASE", "off")
    root = tmp_path / "lots"
    index = LotIndex(root / "pages")
    records = root / "records"
    records.mkdir(parents=True)
    orphan = records / f"{digest('orphan')}.json"
    orphan.write_bytes(b"x" * 8192)
    first = digest("missing legacy publication")
    tree = None
    plan = {}
    for number in range(12):
        record = {"lot_id": "lot", "number": number}
        key = digest(record)
        immutable_json(records / f"{key}.json", record)
        tree = index.update(tree, {digest("lot"): [key, False]})
        value = {
            "schema_id": LOT_SCHEMA,
            "owner": "producer",
            "frontier": None,
            "lots_root": tree,
            "legacy_publication": first,
        }
        publication = digest(value)
        immutable_json(root / f"{publication}.json", value)
        _commit_pointer(root, publication)
        for _ in range(15):
            maintain_lots(root, plan, before=time() + 1, limit=2, check=lambda: True)
        assert (records / f"{key}.json").is_file()
        assert len(list(records.glob("*.json"))) <= 2
        assert not orphan.exists()
    missing = records / f"{key}.json"
    missing.unlink()
    orphan.write_bytes(b"orphan")
    with pytest.raises(IntegrityError, match="dependency is missing"):
        maintain_lots(root, {}, before=time() + 1, limit=128, check=lambda: True)
    assert orphan.exists()
