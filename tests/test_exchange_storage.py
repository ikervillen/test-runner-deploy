import hashlib
import os
from contextlib import closing
from time import time
from types import SimpleNamespace

from ingesta_delta_lake.common import digest
from ingesta_delta_lake.exchange_storage import BRONZE_BLOCK, compact_bronze, compact_silver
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
        (root / "entries" / "5.json").unlink()
        assert compact_bronze(root, intake, before=time() + 1, through=BRONZE_BLOCK) > 0
        assert compact_bronze(root, intake, before=time() + 1, through=BRONZE_BLOCK) == 0
        assert list(feed.captures(after=0, limit=BRONZE_BLOCK + 1)) == before
        assert not (root / "entries" / "5.json").exists()
        assert len(list((root / "entries").glob("*.json"))) == 1
        assert feed.read(before[4], max_file_bytes=128) == raw.read_bytes()
