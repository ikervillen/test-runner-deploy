import errno
import json
import os
from time import time

import portalocker
import pytest

from app.gold import technical_cleanup
from app.gold.common import IntegrityError, atomic_json, digest
from app.gold.evidence import save
from app.gold.evidence_storage import publish_reference
from app.gold.industrial import INDUSTRIAL, industrial_id
from app.gold.publications import promote


def _old(path):
    stamp = time() - 90000
    os.utime(path, (stamp, stamp))
    return path


def _store(base):
    gold = base / "gold"
    published = gold / "published"
    for folder in (gold / "checkpoint", base / "checkpoint"):
        atomic_json(folder / "identity.json", {"lane": "live"})
        (folder / "worker.lock").touch()
    (base / "exchange").mkdir()
    head = save(gold / "inputs", {"lane": "live"}, {})
    promote(
        published,
        [{"name": name} for name in INDUSTRIAL],
        environment="test",
        plant="test",
        input_id=head.publication_id,
        operation_id=digest(0),
        generation=1,
        previous=None,
        coverage=[],
        contract={"id": industrial_id()},
    )
    for name in ("live.priority", "pipeline", "writer"):
        (published / f"{name}.lock").touch()
    return published


def _reports(out):
    return [json.loads(line) for line in out.readouterr().out.splitlines()]


def test_preview_resume_keep_reader_ack_and_industrial_history(tmp_path, capsys):
    root = _store(tmp_path)
    keep = root / "industrial/quality_scores" / f"{digest(1)}.parquet"
    keep.parent.mkdir(parents=True)
    keep.write_bytes(b"industrial")
    _old(keep)
    aux = tmp_path / "gold/checkpoint/auxiliary"
    for cursor in range(4):
        head = save(aux, {"cursor": cursor, "feed_identity": "feed"}, {})
        _old(aux / f"{head.publication_id}.json")
        if cursor == 0:
            atomic_json(aux / "readers/user.json", {"publication_id": head.publication_id})
    inputs = tmp_path / "gold/inputs/data"
    inputs.mkdir(exist_ok=True)
    old = inputs / f"{digest('dead')}.parquet"
    old.write_bytes(b"x" * 8192)
    shared = root / "evidence/data" / old.name
    shared.parent.mkdir(parents=True)
    os.link(old, shared)
    _old(old)
    recent = inputs / f"{digest('new')}.parquet"
    recent.write_bytes(b"young")
    for n in range(2):
        run = root / "runs" / f"{n}.json"
        atomic_json(run, {"lane": "live", "publication_id": digest(n), "status": "ACKNOWLEDGED"})
        _old(run)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    technical_cleanup.cleanup(tmp_path)
    preview = _reports(capsys)[-1]
    assert preview["files"] == 4 and preview["candidate_gib"] > 0
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    technical_cleanup.cleanup(tmp_path, apply=True, limit=1)
    assert _reports(capsys)[-1]["status"] == "paused"
    technical_cleanup.cleanup(tmp_path, apply=True)
    assert _reports(capsys)[-1]["files"] == 3
    assert not old.exists() and not shared.exists() and recent.exists()
    assert keep.read_bytes() == b"industrial"
    assert (root / "runs/0.json").exists() and not run.exists()
    assert len(list(aux.glob("*.json"))) == 4
    technical_cleanup.cleanup(tmp_path, apply=True)
    assert _reports(capsys)[-1]["files"] == 0


def test_pending_work_and_worker_lock_block_offline_removal(tmp_path):
    root = _store(tmp_path)
    with (
        portalocker.Lock(tmp_path / "checkpoint/worker.lock", timeout=0),
        pytest.raises(portalocker.exceptions.LockException),
    ):
        technical_cleanup.cleanup(tmp_path, apply=True)
    atomic_json(root / "operations/op.json", {"state": "PREPARED"})
    with pytest.raises(IntegrityError, match="pending"):
        technical_cleanup.cleanup(tmp_path, apply=True)


def test_auxiliary_turn_cleans_only_superseded_checkpoints(tmp_path):
    from app.gold.maintenance import maintain_live

    root = _store(tmp_path)
    aux = tmp_path / "gold/checkpoint/auxiliary"
    manifests = []
    for cursor in range(3):
        head = save(aux, {"cursor": cursor, "feed_identity": "feed"}, {})
        manifests.append(_old(aux / f"{head.publication_id}.json"))
    report = maintain_live(root, seconds=5, phase="auxiliary")
    assert report["phase"] == "auxiliary"
    assert report["files"] == 1
    assert [path.exists() for path in manifests] == [False, True, True]


def test_ntfs_cross_mount_verified_single_copy(tmp_path, monkeypatch):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    doc = {"tables": []}
    ref = {"uri": digest(doc) + ".json", "hash": digest(doc)}
    atomic_json(source / ref["uri"], doc)

    def unsupported(*_):
        raise OSError(errno.EXDEV, "different mounts")

    monkeypatch.setattr(os, "link", unsupported)
    assert publish_reference(source, target, ref) == "new_copy"
    assert publish_reference(source, target, ref) == "existing_copy"
    assert len(list(target.iterdir())) == 1
    (target / ref["uri"]).write_bytes(b"damaged")
    with pytest.raises(IntegrityError):
        publish_reference(source, target, ref)


def test_young_roots_resume_old_children_with_writer_advancing(tmp_path):
    from app.gold.maintenance import _LiveSweep, _sweep_evidence

    root = tmp_path.resolve()
    data = root / "data"
    data.mkdir()

    def fragment(key):
        path = data / f"{digest(key)}.parquet"
        path.write_bytes(b"fragment")
        return _old(path)

    old = [fragment(i) for i in range(50)]
    orphan = fragment("unreferenced")
    doc = {"tables": [{"parts": [{"uri": p.relative_to(root).as_posix()} for p in old]}]}
    atomic_json(root / f"{digest(doc)}.json", doc)
    plan = {}
    for step in range(40):
        # The active pin changes while a different young tree is partially marked.
        active = {"tables": [], "cycle": step}
        atomic_json(root / f"{digest(active)}.json", active)
        sweep = _LiveSweep(float("inf"), time() - 86400)
        budget = 40

        def check():
            nonlocal budget
            budget -= 1
            if budget <= 0:
                raise TimeoutError

        sweep.check = check
        try:
            _sweep_evidence(root, {digest(active)}, sweep, plan=plan)
        except TimeoutError:
            continue
        break
    assert not orphan.exists()
    assert all(p.exists() for p in old)


def test_resume_rechecks_live_roots_and_skips_completed_zones(tmp_path, capsys, monkeypatch):
    from app.gold import maintenance

    _store(tmp_path)
    root = tmp_path / "gold/inputs"
    data = root / "data"
    data.mkdir(exist_ok=True)
    files = []
    for number in range(5):
        path = data / f"{number:064x}.parquet"
        path.write_bytes(b"x" * 8192)
        files.append(_old(path))
    technical_cleanup.cleanup(tmp_path, apply=True, limit=2)
    reports = _reports(capsys)
    assert {r["mode"] for r in reports} == {"apply"}
    paused = reports[-1]
    assert paused["status"] == "paused" and paused["zone"] == "inputs"
    assert paused["total_files"] == 5 and paused["analyzed_files"] == 2
    assert paused["percent"] == 40 and paused["eta_seconds"] >= 0
    assert paused["deleted_files"] == 2 and paused["released_gib"] > 0
    assert not files[0].exists() and not files[1].exists()

    def no_repeat(*args):
        pytest.fail("completed zone scanned twice")

    monkeypatch.setattr(maintenance, "_clean_auxiliary", no_repeat)
    # A reader pins a previously unreferenced child after the first slice.
    doc = {"tables": [{"uri": "data/" + files[2].name}]}
    pin = digest(doc)
    atomic_json(root / f"{pin}.json", doc)
    _old(root / f"{pin}.json")
    atomic_json(root / "readers/reader.json", {"publication_id": pin})
    technical_cleanup.cleanup(tmp_path, apply=True)
    done = _reports(capsys)[-1]
    assert done["percent"] == 100 and done["status"] == "complete"
    assert done["deleted_files"] == 2 and done["eta_seconds"] == 0
    assert files[2].exists() and not files[3].exists() and not files[4].exists()
    assert not (tmp_path / "gold/checkpoint/technical-cleanup.json").exists()


def test_reader_appearing_immediately_before_unlink_defers_collection(tmp_path, monkeypatch):
    from app.gold import maintenance

    root = _store(tmp_path)
    inputs = tmp_path / "gold/inputs"
    old = inputs / "data" / f"{digest(1)}.parquet"
    old.parent.mkdir(exist_ok=True)
    old.write_bytes(b"protected")
    _old(old)
    unlink = maintenance._LiveSweep.unlink

    def add_reader(sweep, path, **kwargs):
        atomic_json(root / "readers/new.json", {"publication_id": digest(0)})
        unlink(sweep, path, **kwargs)

    monkeypatch.setattr(maintenance._LiveSweep, "unlink", add_reader)
    with pytest.raises(IntegrityError, match="reader or pointer changed"):
        maintenance.maintain_live(root, seconds=5, phase=1)
    assert old.read_bytes() == b"protected"
