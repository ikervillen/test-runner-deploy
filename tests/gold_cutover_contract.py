"""Runs explicitly with the pinned Gold environment on Windows and Linux."""

import json
import time
from pathlib import Path

import pytest


def test_cutover_requires_full_equality_and_resumes_after_partial_removal(
    tmp_path, monkeypatch, capsys
):
    from tests.gold.test_industrial import _create_legacy_176_store

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scripts import live_cutover as cut

    _, root, _, _ = _create_legacy_176_store(tmp_path, historical_pins=True)
    checkpoint = root.parent / "checkpoint"
    checkpoint.mkdir(exist_ok=True)
    (checkpoint / "identity.json").write_text('{"lane":"live"}')
    start = min(r["inicio"] for r in cut.snapshot(root).rows("quality_scores"))
    monkeypatch.setenv("FENIX_LIVE_T0", start.isoformat())

    def execute():
        cut.run(root, time.monotonic() + 120)

    reader = root / "readers" / "active.json"
    reader.parent.mkdir(exist_ok=True)
    reader.write_text(json.dumps({"publication_id": cut.snapshot(root).publication_id}))
    with pytest.raises(RuntimeError, match="Pinned reader"):
        execute()
    reader.unlink()
    dirs = [root / "tables" / n for n in cut.ind.LEGACY_TABLES]
    assert len(dirs) == 36 and all(d.is_dir() for d in dirs)
    (root / "verified-cutover-stale.json").write_text("invalid")
    (root / "history-cutover.json").write_text('{"verified":999999}')

    def forbid(*args, **kwargs):
        pytest.fail("No publication-chain recovery during industrial cutover")

    monkeypatch.setattr(cut.business, "_fill_from_pins", forbid)
    actual = cut.actual

    def changed(head, name, **kwargs):
        index = actual(head, name, **kwargs)
        if name == "score_components":
            index[next(iter(index))] = b"changed"
        return index

    with monkeypatch.context() as patch:
        patch.setattr(cut, "actual", changed)
        with pytest.raises(RuntimeError, match="Full row equivalence failed"):
            execute()
    assert all(d.is_dir() for d in dirs)
    retire = cut.maint._retire_live_tables

    def interrupt(root, pins, sweep):
        sweep.files = 2047
        retire(root, pins, sweep)
        assert sweep.files == 2048
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(cut.maint, "_retire_live_tables", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            execute()
    assert "PENDING" in capsys.readouterr().out
    execute()
    assert all(not d.exists() for d in dirs)
    rows = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.startswith('{"table":')
    ]
    progress = json.loads((root / "group-cutover.json").read_text())
    assert progress["phase"] == "complete"
    assert progress["physical_bytes_released"] > 0
    assert len(rows) == 36
    assert {row["table"] for row in rows} == set(cut.ind.LEGACY_TABLES)
    assert all(row["state"] == "REMOVED" and not row["dependencies"] for row in rows)
    with capsys.disabled():
        for row in rows:
            print("Synthetic Delta:", json.dumps(row))
    first = cut.snapshot(root).publication_id
    execute()
    assert cut.snapshot(root).publication_id == first
    assert capsys.readouterr().out.count('"state": "ALREADY_ABSENT"') == 36
