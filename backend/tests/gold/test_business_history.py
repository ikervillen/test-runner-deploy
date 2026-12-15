import pytest

from app.gold import business_history
from app.gold.business_history import _append, _revision_row, resume, revision
from app.gold.common import digest, read_json
from app.gold.publications import Snapshot

from .test_api import calculation as calculation
from .test_api import gold_api as gold_api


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
