import hashlib
import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from time import time

import pytest
from test_pipeline_runtime import pipeline_config as pipeline_config

from ingesta_delta_lake.common import IntegrityError
from ingesta_delta_lake.exchange_storage import BRONZE_BLOCK, bronze_document, compact_bronze
from ingesta_delta_lake.pipeline_bronze import BronzeFeed
from ingesta_delta_lake.pipeline_coverage import journal_rows
from ingesta_delta_lake.pipeline_intake import Intake
from ingesta_delta_lake.pipeline_runtime import PipelineWorker
from ingesta_delta_lake.runtime import atomic_json
from ingesta_delta_lake.sources import Snapshot, capture, capture_identity


def test_slot_receipts_only_attest_exact_successful_revisions(config, pipeline_config):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    family, stamp = "LISTA_RECH", "2026-11-25T08:30:01"
    path = config.sources[0][1] / "25112026_83001_LISTA_RECH.csv"
    path.write_bytes(b"")
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        first = intake.remember(family, capture(worker.source, "AV21", path, stamp))
        intake.publish_captures(worker.storage.exchange, limit=8)
        for result in (
            {"status": "FAILED"},
            {"status": "PARTIAL"},
            {"status": "APPLIED", "complete": False},
            {"status": "APPLIED", "remaining_versions": 1},
        ):
            assert intake.slot_receipts(family, [first], result) == [
                [1, first, "AV21", stamp, False]
            ]
        accepted = {"status": "APPLIED", "delta_version": 1}
        assert journal_rows(intake, worker.storage, ids=[first], result=accepted) == [
            (family, "AV21", "2026-11-25T08:30:00", [1, first, "empty"])
        ]
        assert intake.slot_receipts(family, [first], accepted) == [[1, first, "AV21", stamp, 2]]
        intake.acknowledge([first], accepted, published_at="2026-11-25T07:31:00+00:00")
        assert intake.slot_receipts(family, [], {}) == [[1, first, "AV21", stamp, 2]]
        path.write_bytes(b" ")
        second = intake.remember(family, capture(worker.source, "AV21", path, stamp))
        intake.publish_captures(worker.storage.exchange, limit=8)
        assert second != first
        assert journal_rows(intake, worker.storage, after=0, through=1) == []
        assert journal_rows(intake, worker.storage, after=0, through=2) == [
            (family, "AV21", "2026-11-25T08:30:00", [2, second, "pending"])
        ]
        assert (
            journal_rows(intake, worker.storage, ids=[second], result={"status": "NO_CHANGE"})[0][
                3
            ][2]
            == "empty"
        )
        assert intake.slot_receipts(family, [first], accepted) == [
            [2, second, "AV21", stamp, False]
        ]
        assert intake.slot_receipts(family, [second], {"status": "NO_CHANGE"}) == [
            [2, second, "AV21", stamp, True]
        ]


def test_interrupted_capture_recovers_before_mutable_fenix_alias_is_read_again(
    config, pipeline_config
):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    path = config.sources[0][1] / "SIP_MODELO.csv"
    path.write_text("2;3082/360;1;\n")
    original = capture(worker.source, "AV21", path, None)
    path.write_text("3;3083/360;1;\n")
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        result = worker.cycle(intake, phases=(("SIP_MODELO",),))
        assert result["SIP_MODELO"]["status"] == "APPLIED"
        assert intake.db.execute("SELECT count(*) FROM inputs").fetchone()[0] == 2
        row = intake.db.execute(
            "SELECT descriptor FROM inputs WHERE sha256=?", (original.sha256,)
        ).fetchone()
        assert json.loads(row[0]) == original.descriptor()
        assert not list((worker.storage.checkpoint / "capture-intents").glob("*.json"))
    feed = BronzeFeed(worker.storage)
    published = list(feed.captures(after=0, limit=2))
    assert len(published) == 2
    assert published[0].snapshot.descriptor() == original.descriptor()
    assert Path(published[0].snapshot.bronze_path).read_text() == "2;3082/360;1;\n"
    first = published[:1]
    assert (
        len(first) == 1
        and feed.read(first[0], max_file_bytes=1024) == Path(original.bronze_path).read_bytes()
    )
    assert len(list(feed.captures(after=first[0].sequence, limit=1))) == 1
    from ingesta_delta_lake.exchange_storage import load_bronze_pack, write_bronze_pack

    _, records = load_bronze_pack(worker.storage.exchange / "bronze", 2)
    records[1] = {**records[1], "family": "foreign"}
    write_bronze_pack(worker.storage.exchange / "bronze", 1, records)
    with pytest.raises(IntegrityError, match="envelope"):
        list(feed.captures(after=1, limit=1))


@pytest.mark.parametrize("complete", [True, False])
def test_capture_recovers_fsynced_staging_bytes_and_retains_incomplete_evidence(
    config, pipeline_config, complete
):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    body = b"2;3082/360;1;\n"
    sha = hashlib.sha256(body).hexdigest()
    target = worker.storage.bronze / "AIALA" / "AV21" / "SIP_MODELO" / "2026-11-17" / (sha + ".csv")
    target.parent.mkdir(parents=True)
    staged = target.parent / ".capture-interrupted"
    staged.write_bytes(body if complete else body[:3])
    snapshot = Snapshot(
        "AV21",
        str(config.sources[0][1] / "SIP_MODELO.csv"),
        sha,
        str(target),
        len(body),
        1,
        "2026-11-17T16:00:00+00:00",
        None,
    )
    intent = (
        worker.storage.checkpoint
        / "capture-intents"
        / (capture_identity("SIP_MODELO", snapshot) + ".json")
    )
    intent.parent.mkdir()
    atomic_json(
        intent,
        {"family": "SIP_MODELO", "snapshot": snapshot.descriptor(), "staging_path": str(staged)},
    )
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        assert intake.recover_captures(worker.source, limit=1) == int(complete)
        if complete:
            assert target.read_bytes() == body and not staged.exists() and not intent.exists()
        else:
            assert not target.exists() and staged.exists() and intent.exists()
            assert intake.db.execute("SELECT count(*) FROM failures").fetchone()[0] == 1


def test_bronze_publication_replays_lost_checkpoint_without_duplicate_envelopes(
    config, pipeline_config, monkeypatch
):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    path = config.sources[0][1] / "SIP_MODELO.csv"
    path.write_text("2;3082/360;1;\n")
    original = capture(worker.source, "AV21", path, None)
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        intake.remember("SIP_MODELO", original)
        with monkeypatch.context() as patch:
            patch.setattr(
                intake, "set", lambda *_: (_ for _ in ()).throw(OSError("lost checkpoint"))
            )
            with pytest.raises(OSError):
                intake.publish_captures(worker.storage.exchange, limit=1)
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        assert intake.publish_captures(worker.storage.exchange, limit=1) == 1
        assert intake.publish_captures(worker.storage.exchange, limit=1) == 0
    root = worker.storage.exchange / "bronze"
    published = list(BronzeFeed(worker.storage).captures(after=0, limit=1))
    assert len(published) == 1 and published[0].sequence == 1
    assert json.loads((root / "current.json").read_text())["sequence"] == 1


def test_invalid_capture_intention_cannot_escape_its_origin(config, pipeline_config):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    path = config.sources[0][1] / "SIP_MODELO.csv"
    path.write_text("2;3082/360;1;\n")
    original = capture(worker.source, "AV21", path, None)
    forged = replace(original, bronze_path=str(worker.storage.bronze.parent / "foreign.csv"))
    intent = (
        worker.storage.checkpoint
        / "capture-intents"
        / (capture_identity("SIP_MODELO", forged) + ".json")
    )
    atomic_json(
        intent, {"family": "SIP_MODELO", "snapshot": forged.descriptor(), "staging_path": None}
    )
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        assert intake.recover_captures(worker.source, limit=1) == 0
        assert not Path(forged.bronze_path).exists()


def test_bronze_family_index_returns_only_parameter_revisions(config, pipeline_config):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    folder = config.sources[0][1]
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        for name, family, content in (
            ("backlog.csv", "CONT_GEN", b"1;01/11/2026 06:00:00;1;0;0;0;\n"),
            (
                "01_MP9_PARAM_MODELO.csv",
                "MP9_PARAM_MODELO",
                b"1;9;01/11/2026 06:00;NULL;8;0;0;0;0;\n",
            ),
            (
                "02_MP9_PARAM_MODELO.csv",
                "MP9_PARAM_MODELO",
                b"1;9;01/11/2026 06:00;01/11/2026 14:00;8;0;0;0;0;\n",
            ),
        ):
            path = folder / name
            path.write_bytes(content)
            snapshot = capture(
                replace(worker.source, family=family, stable_wait_seconds=0.001),
                "AV21",
                path,
                None,
                settle=False,
            )
            intake.remember(family, snapshot)
            intake.publish_captures(worker.storage.exchange, limit=8)
    feed = BronzeFeed(worker.storage)
    captures = list(feed.family_captures("MP9_PARAM_MODELO", after=0))
    assert feed.family_through("MP9_PARAM_MODELO") == feed.sequence
    assert [capture.family for capture in captures] == ["MP9_PARAM_MODELO", "MP9_PARAM_MODELO"]
    assert captures[0].sequence < captures[1].sequence <= feed.sequence


def test_bronze_publication_resumes_an_interrupted_intent(config, pipeline_config, monkeypatch):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    path = config.sources[0][1] / "SIP_MODELO.csv"
    path.write_text("2;3082/360;1;\n")
    original = capture(worker.source, "AV21", path, None)
    root = worker.storage.exchange / "bronze"
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        intake.remember("SIP_MODELO", original)
        real = atomic_json

        def interrupt(target, value):
            if Path(target).name == "current.json" and Path(target).parent == root:
                raise OSError("interrupted publication")
            return real(target, value)

        monkeypatch.setattr("ingesta_delta_lake.runtime.atomic_json", interrupt)
        with pytest.raises(OSError, match="interrupted publication"):
            intake.publish_captures(worker.storage.exchange, limit=1)
        assert (root / "publish-intent.json").is_file()
        assert not (root / "current.json").exists()
    monkeypatch.undo()
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        assert intake.publish_captures(worker.storage.exchange, limit=1) == 1
        assert not (root / "publish-intent.json").exists()
    published = list(BronzeFeed(worker.storage).captures(after=0, limit=1))
    assert len(published) == 1 and published[0].snapshot.sha256 == original.sha256


def test_bronze_reader_loads_each_compressed_block_once(config, pipeline_config, monkeypatch):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    folder = config.sources[0][1]
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        for item in range(BRONZE_BLOCK):
            path = folder / f"{item}.csv"
            path.write_text(f"2;3082/360;{item};\n")
            intake.remember("SIP_MODELO", capture(worker.source, "AV21", path, None))
        intake.publish_captures(worker.storage.exchange, limit=BRONZE_BLOCK)
    loads = []
    real = __import__(
        "ingesta_delta_lake.pipeline_bronze", fromlist=["load_bronze_pack"]
    ).load_bronze_pack

    def counted(root, sequence):
        loads.append(sequence)
        return real(root, sequence)

    monkeypatch.setattr("ingesta_delta_lake.pipeline_bronze.load_bronze_pack", counted)
    published = list(BronzeFeed(worker.storage).captures(after=0, limit=BRONZE_BLOCK))
    assert len(published) == BRONZE_BLOCK
    assert loads == [1]


def test_bronze_family_index_advances_without_rewriting_when_no_parameters_arrive(
    config, pipeline_config
):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    folder = config.sources[0][1]
    index = worker.storage.exchange / "bronze" / "by-family" / "MP9_PARAM_MODELO.json"
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        path = folder / "01_MP9_PARAM_MODELO.csv"
        path.write_bytes(b"1;9;01/11/2026 06:00;NULL;8;0;0;0;0;\n")
        intake.remember(
            "MP9_PARAM_MODELO",
            capture(
                replace(worker.source, family="MP9_PARAM_MODELO", stable_wait_seconds=0.001),
                "AV21",
                path,
                None,
                settle=False,
            ),
        )
        intake.publish_captures(worker.storage.exchange, limit=1)
        before = index.read_bytes()
        other = folder / "backlog.csv"
        other.write_bytes(b"1;01/11/2026 06:00:00;1;0;0;0;\n")
        intake.remember("CONT_GEN", capture(worker.source, "AV21", other, None))
        intake.publish_captures(worker.storage.exchange, limit=1)
    feed = BronzeFeed(worker.storage)
    assert index.read_bytes() == before
    assert feed.family_through("MP9_PARAM_MODELO") == feed.sequence == 2
    assert [capture.sequence for capture in feed.family_captures("MP9_PARAM_MODELO", after=0)] == [
        1
    ]


def test_bronze_reader_keeps_legacy_entries_and_new_packs_during_retirement(
    config, pipeline_config
):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    folder = config.sources[0][1]
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        for item in range(BRONZE_BLOCK + 1):
            path = folder / f"{item}.csv"
            path.write_text(f"2;3082/360;{item};\n")
            intake.remember("SIP_MODELO", capture(worker.source, "AV21", path, None))
        intake.publish_captures(worker.storage.exchange, limit=BRONZE_BLOCK + 1)
        root = worker.storage.exchange / "bronze"
        entries = root / "entries"
        entries.mkdir()
        identity = json.loads(intake.setting("identity"))["identity"]
        for row in intake.db.execute("SELECT rowid,* FROM inputs ORDER BY rowid"):
            atomic_json(entries / f"{row['rowid']}.json", bronze_document(identity, "live", row))
        feed = BronzeFeed(worker.storage)
        before = list(feed.captures(after=0, limit=BRONZE_BLOCK + 1))
        assert compact_bronze(root, intake, before=time() + 1, through=BRONZE_BLOCK) > 0
        after = list(BronzeFeed(worker.storage).captures(after=0, limit=BRONZE_BLOCK + 1))
    assert after == before
    assert not (entries / "1.json").exists()
    assert (entries / f"{BRONZE_BLOCK + 1}.json").is_file()


def test_bronze_family_index_rebuilds_from_intake_when_the_index_is_lost(config, pipeline_config):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    folder = config.sources[0][1]
    index = worker.storage.exchange / "bronze" / "by-family" / "MP9_PARAM_MODELO.json"
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        path = folder / "01_MP9_PARAM_MODELO.csv"
        path.write_bytes(b"1;9;01/11/2026 06:00;NULL;8;0;0;0;0;\n")
        intake.remember(
            "MP9_PARAM_MODELO",
            capture(
                replace(worker.source, family="MP9_PARAM_MODELO", stable_wait_seconds=0.001),
                "AV21",
                path,
                None,
                settle=False,
            ),
        )
        intake.publish_captures(worker.storage.exchange, limit=1)
        index.unlink()
        intake.publish_captures(worker.storage.exchange, limit=1)
        rebuilt = [item["sequence"] for item in json.loads(index.read_text())["captures"]]
        assert rebuilt == [1]
        for item in range(2, 66):
            other = folder / f"{item}.csv"
            other.write_text(f"2;3082/360;{item};\n")
            intake.remember("SIP_MODELO", capture(worker.source, "AV21", other, None))
        intake.publish_captures(worker.storage.exchange, limit=64)
        later = folder / "02_MP9_PARAM_MODELO.csv"
        later.write_bytes(b"1;9;01/11/2026 06:00;01/11/2026 14:00;8;0;0;0;0;\n")
        intake.remember(
            "MP9_PARAM_MODELO",
            capture(
                replace(worker.source, family="MP9_PARAM_MODELO", stable_wait_seconds=0.001),
                "AV21",
                later,
                None,
                settle=False,
            ),
        )
        intake.publish_captures(worker.storage.exchange, limit=1)
    feed = BronzeFeed(worker.storage)
    assert [capture.sequence for capture in feed.family_captures("MP9_PARAM_MODELO", after=0)] == [
        1,
        66,
    ]


def test_bronze_reader_falls_back_to_the_pack_when_a_legacy_entry_disappears(
    config, pipeline_config, monkeypatch
):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    folder = config.sources[0][1]
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        path = folder / "SIP_MODELO.csv"
        path.write_text("2;3082/360;1;\n")
        intake.remember("SIP_MODELO", capture(worker.source, "AV21", path, None))
        intake.publish_captures(worker.storage.exchange, limit=1)
        root = worker.storage.exchange / "bronze"
        entries = root / "entries"
        entries.mkdir()
        identity = json.loads(intake.setting("identity"))["identity"]
        row = intake.db.execute("SELECT rowid,* FROM inputs WHERE rowid=1").fetchone()
        atomic_json(entries / "1.json", bronze_document(identity, "live", row))
    original = Path.read_text

    def disappear(self, *args, **kwargs):
        if self.name == "1.json" and self.parent.name == "entries" and self.exists():
            self.unlink()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", disappear)
    published = list(BronzeFeed(worker.storage).captures(after=0, limit=1))
    assert len(published) == 1 and published[0].sequence == 1
    assert not (entries / "1.json").exists()
    assert (root / "packs" / "1.json.gz").is_file()


def test_bronze_reader_keeps_the_generation_it_opened_when_the_family_cursor_advances(
    config, pipeline_config
):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    folder = config.sources[0][1]
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        path = folder / "01_MP9_PARAM_MODELO.csv"
        path.write_bytes(b"1;9;01/11/2026 06:00;NULL;8;0;0;0;0;\n")
        intake.remember(
            "MP9_PARAM_MODELO",
            capture(
                replace(worker.source, family="MP9_PARAM_MODELO", stable_wait_seconds=0.001),
                "AV21",
                path,
                None,
                settle=False,
            ),
        )
        intake.publish_captures(worker.storage.exchange, limit=1)
        feed = BronzeFeed(worker.storage)
        other = folder / "backlog.csv"
        other.write_bytes(b"1;01/11/2026 06:00:00;1;0;0;0;\n")
        intake.remember("CONT_GEN", capture(worker.source, "AV21", other, None))
        intake.publish_captures(worker.storage.exchange, limit=1)
    assert feed.sequence == 1
    assert feed.family_through("MP9_PARAM_MODELO") == 1
    assert [capture.sequence for capture in feed.family_captures("MP9_PARAM_MODELO", after=0)] == [
        1
    ]


def test_bronze_family_index_rebuilds_when_an_older_index_is_restored(config, pipeline_config):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    folder = config.sources[0][1]
    index = worker.storage.exchange / "bronze" / "by-family" / "MP9_PARAM_MODELO.json"
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        path = folder / "01_MP9_PARAM_MODELO.csv"
        path.write_bytes(b"1;9;01/11/2026 06:00;NULL;8;0;0;0;0;\n")
        intake.remember(
            "MP9_PARAM_MODELO",
            capture(
                replace(worker.source, family="MP9_PARAM_MODELO", stable_wait_seconds=0.001),
                "AV21",
                path,
                None,
                settle=False,
            ),
        )
        intake.publish_captures(worker.storage.exchange, limit=1)
        stale = index.read_bytes()
        for item in range(2, 66):
            other = folder / f"{item}.csv"
            other.write_text(f"2;3082/360;{item};\n")
            intake.remember("SIP_MODELO", capture(worker.source, "AV21", other, None))
        intake.publish_captures(worker.storage.exchange, limit=64)
        later = folder / "02_MP9_PARAM_MODELO.csv"
        later.write_bytes(b"1;9;01/11/2026 06:00;01/11/2026 14:00;8;0;0;0;0;\n")
        intake.remember(
            "MP9_PARAM_MODELO",
            capture(
                replace(worker.source, family="MP9_PARAM_MODELO", stable_wait_seconds=0.001),
                "AV21",
                later,
                None,
                settle=False,
            ),
        )
        intake.publish_captures(worker.storage.exchange, limit=1)
        index.write_bytes(stale)
        feed = BronzeFeed(worker.storage)
        assert feed.family_through("MP9_PARAM_MODELO") is None
        intake.publish_captures(worker.storage.exchange, limit=1)
    feed = BronzeFeed(worker.storage)
    assert feed.family_through("MP9_PARAM_MODELO") == 66
    assert [capture.sequence for capture in feed.family_captures("MP9_PARAM_MODELO", after=0)] == [
        1,
        66,
    ]


def test_bronze_reader_does_not_accredit_a_cursor_if_the_index_disappears(config, pipeline_config):
    worker = PipelineWorker(pipeline_config, "live", config)
    worker.prepare()
    folder = config.sources[0][1]
    index = worker.storage.exchange / "bronze" / "by-family" / "MP9_PARAM_MODELO.json"
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        path = folder / "01_MP9_PARAM_MODELO.csv"
        path.write_bytes(b"1;9;01/11/2026 06:00;NULL;8;0;0;0;0;\n")
        intake.remember(
            "MP9_PARAM_MODELO",
            capture(
                replace(worker.source, family="MP9_PARAM_MODELO", stable_wait_seconds=0.001),
                "AV21",
                path,
                None,
                settle=False,
            ),
        )
        intake.publish_captures(worker.storage.exchange, limit=1)
        for item in range(2, 66):
            other = folder / f"{item}.csv"
            other.write_text(f"2;3082/360;{item};\n")
            intake.remember("SIP_MODELO", capture(worker.source, "AV21", other, None))
        intake.publish_captures(worker.storage.exchange, limit=64)
        later = folder / "02_MP9_PARAM_MODELO.csv"
        later.write_bytes(b"1;9;01/11/2026 06:00;01/11/2026 14:00;8;0;0;0;0;\n")
        intake.remember(
            "MP9_PARAM_MODELO",
            capture(
                replace(worker.source, family="MP9_PARAM_MODELO", stable_wait_seconds=0.001),
                "AV21",
                later,
                None,
                settle=False,
            ),
        )
        intake.publish_captures(worker.storage.exchange, limit=1)
    feed = BronzeFeed(worker.storage)
    indexed = feed.family_through("MP9_PARAM_MODELO")
    assert indexed == 66
    index.unlink()
    with pytest.raises(IntegrityError, match="unavailable"):
        list(feed.family_captures("MP9_PARAM_MODELO", after=0, through=indexed))
    with closing(
        Intake(worker.source.intake_path, lane="live", identity=worker.identity)
    ) as intake:
        intake.publish_captures(worker.storage.exchange, limit=1)
    feed = BronzeFeed(worker.storage)
    assert [capture.sequence for capture in feed.family_captures("MP9_PARAM_MODELO", after=0)] == [
        1,
        66,
    ]
