import json

import pytest

from deployment.gold_cutover import pending_publication


@pytest.fixture
def gold(tmp_path):
    (tmp_path / "published" / "operations").mkdir(parents=True)
    (tmp_path / "inputs").mkdir()
    return tmp_path


def journal(gold, identity, state="PREPARED", source="f" * 64):
    path = gold / "published" / "operations" / f"{identity}.json"
    path.write_text(
        json.dumps(
            {
                "state": state,
                "operation_id": identity,
                "input_publication_id": source,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_preflight_hands_one_prepared_operation_to_native_recovery(gold):
    journal(gold, "a" * 64, state="ACKNOWLEDGED")
    assert pending_publication(gold) == ""
    identity = "b" * 64
    pending = journal(gold, identity)
    (gold / "inputs" / f"{'f' * 64}.json").write_text("{}", encoding="utf-8")
    previous = pending.read_bytes()
    assert pending_publication(gold) == identity
    assert pending.read_bytes() == previous


def test_promoted_publication_can_be_acknowledged_without_replaying_input(gold):
    identity = "b" * 64
    pending = journal(gold, identity, state="VERIFIED")
    (gold / "published" / "current.json").write_text(
        json.dumps({"publication_id": identity}),
        encoding="utf-8",
    )
    assert pending_publication(gold) == identity
    assert json.loads(pending.read_bytes())["state"] == "VERIFIED"


def test_preflight_hands_historical_append_to_the_resume_path(gold):
    base, identity = "c" * 64, "b" * 64
    directory = gold / "published" / "publications"
    directory.mkdir()
    (directory / f"{base}.json").write_text("{}", encoding="utf-8")
    path = gold / "published" / "operations" / f"business-{identity}.json"
    path.write_text(
        json.dumps(
            {
                "kind": "gold-business-history-append",
                "operation_id": identity,
                "state": "PREPARED",
                "base_publication_id": base,
            }
        ),
        encoding="utf-8",
    )
    assert pending_publication(gold) == identity
    (directory / f"{base}.json").unlink()
    with pytest.raises(ValueError, match="Unrecognized Gold maintenance"):
        pending_publication(gold)


@pytest.mark.parametrize("reason", ["missing", "unknown", "multiple"])
def test_cutover_stops_on_unrecognized_or_ambiguous_recovery(gold, reason):
    journal(gold, "b" * 64, state="OTHER" if reason == "unknown" else "PREPARED")
    messages = {
        "missing": "missing its original input",
        "unknown": "Unrecognized",
        "multiple": "multiple",
    }
    if reason == "multiple":
        journal(gold, "c" * 64)
    with pytest.raises(ValueError, match=messages[reason]):
        pending_publication(gold)
