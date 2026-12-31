import hashlib
import os
from contextlib import closing
from time import time
from types import SimpleNamespace

import pytest

from ingesta_delta_lake import pipeline_publications
from ingesta_delta_lake.common import digest
from ingesta_delta_lake.exchange_storage import (
    BRONZE_BLOCK,
    bronze_document,
    compact_bronze,
    compact_silver,
)
from ingesta_delta_lake.pipeline_bronze import BronzeFeed
from ingesta_delta_lake.pipeline_intake import Intake
from ingesta_delta_lake.pipeline_publications import SilverSnapshot, immutable_json
from ingesta_delta_lake.runtime import atomic_json
from ingesta_delta_lake.sources import Snapshot


def test_silver_compacts_publications_and_controls_without_changing_pins(tmp_path):
    root = tmp_path / "silver"
    proof = {
        "schema_id": "fenix-control-snapshot-v1",
        "family": "LISTA_AR",
        "extra": {"case": "datos acreditados " * 2048},
    }
    key = digest(proof)
    control = root / "controls" / f"{key}.json"
    payload = {
        "schema_id": "fenix-silver-snapshot-v1",
        "controls": {"LISTA_AR": {"hash": key, "uri": f"controls/{key}.json"}},
        "tables": {},
        "lane": "live",
        "identity": "producer",
        "parent": None,
        "provenance": "captura confirmada " * 2048,
    }
    identity = digest(payload)
    publication = root / "publications" / f"{identity}.json"
    for path, value in ((control, proof), (publication, {**payload, "publication_id": identity})):
        path.parent.mkdir(parents=True, exist_ok=True)
        immutable_json(path, value)
        os.utime(path, (1, 1))
    atomic_json(root / "current.json", {"publication_id": identity})
    storage = SimpleNamespace(exchange=tmp_path)
    before = SilverSnapshot.open(storage)
    plan = {}
    assert compact_silver(root, plan, before=time(), limit=1, check=lambda: True) > 0
    assert compact_silver(root, plan, before=time(), limit=1, check=lambda: True) > 0
    assert compact_silver(root, plan, before=time(), limit=8, check=lambda: True) == 0
    after = SilverSnapshot.open(storage, publication_id=identity)
    assert before.manifest == after.manifest and after.control("LISTA_AR") == proof
    immutable_json(control, proof)
    assert not control.exists() and not publication.exists()


def test_silver_pointer_retries_windows_sharing_failure_without_relaxing_validation(
    tmp_path, monkeypatch
):
    pointer = tmp_path / "current.json"
    atomic_json(pointer, {"publication_id": "expected"})
    attempts = 0
    waits = []
    real_read = pipeline_publications._read

    def intermittent(path):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError(13, "sharing conflict")
        return real_read(path)

    monkeypatch.setattr(pipeline_publications, "_WINDOWS", True)
    monkeypatch.setattr(pipeline_publications.time, "sleep", waits.append)
    monkeypatch.setattr(pipeline_publications, "_read", intermittent)
    assert pipeline_publications._read_pointer(pointer) == {"publication_id": "expected"}
    assert waits == [0.01]

    def denied(_):
        raise PermissionError(13, "permanent access denial")

    waits.clear()
    monkeypatch.setattr(pipeline_publications, "_read", denied)
    with pytest.raises(PermissionError, match="permanent access denial"):
        pipeline_publications._read_pointer(pointer)
    assert waits == [0.01, 0.02, 0.03, 0.04]


def test_bronze_restores_a_missing_exchange_descriptor_from_its_owner(tmp_path):
    bronze = tmp_path / "bronze"
    bronze.mkdir()
    exchange = tmp_path / "exchange"
    raw = bronze / "capture.csv"
    raw.write_bytes(b"contenido original")
    key = hashlib.sha256(raw.read_bytes()).hexdigest()
    with closing(Intake(tmp_path / "intake.sqlite", lane="live", identity="producer")) as intake:
        for item in range(BRONZE_BLOCK + 1):
            receipt = Snapshot(
                "AV21",
                f"source/{item}.csv",
                key,
                str(raw),
                raw.stat().st_size,
                0,
                "2026-11-25T10:00:00+00:00",
                "2026-11-25T10:00:00",
            )
            intake.remember("LISTA_RECH", receipt)
        intake.publish_captures(exchange, limit=BRONZE_BLOCK + 1)
        feed = BronzeFeed(SimpleNamespace(exchange=exchange, bronze=bronze))
        before = list(feed.captures(after=0, limit=BRONZE_BLOCK + 1))
        root = exchange / "bronze"
        entries = root / "entries"
        entries.mkdir()
        for row in intake.db.execute("SELECT rowid,* FROM inputs ORDER BY rowid"):
            atomic_json(entries / f"{row['rowid']}.json", bronze_document("producer", "live", row))
        for pack in (root / "packs").glob("*.json.gz"):
            pack.unlink()
        (entries / "5.json").unlink()
        assert compact_bronze(root, intake, before=time() + 1, through=BRONZE_BLOCK) > 0
        assert compact_bronze(root, intake, before=time() + 1, through=BRONZE_BLOCK) == 0
        assert list(feed.captures(after=0, limit=BRONZE_BLOCK + 1)) == before
        assert not (entries / "5.json").exists()
        assert len(list(entries.glob("*.json"))) == 1
        assert feed.read(before[4], max_file_bytes=128) == raw.read_bytes()
