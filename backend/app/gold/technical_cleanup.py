"""One-off Live metadata cleanup. Only a quiescent store can be changed."""

from __future__ import annotations

import argparse
import json
import stat
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

import portalocker

from . import maintenance as m
from .common import IntegrityError, read_json
from .industrial import is_industrial


class _Paused(Exception):
    pass


class _Report(m._LiveSweep):
    """Report unlinked blocks, never the apparent length of shared payloads."""

    def __init__(self, recent, preview, limit):
        super().__init__(float("inf"), recent)
        self.preview = preview
        self.limit = limit
        self.zone = "pins"
        self.steps = 0
        self.last = monotonic()
        self.candidates = 0
        self.shared = {}
        self.compression = 0

    def emit(self, status):
        self.last = monotonic()
        print(
            json.dumps(
                dict(
                    mode="preview" if self.preview else "apply",
                    zone=self.zone,
                    status=status,
                    steps=self.steps,
                    files=self.files,
                    candidate_gib=round(self.candidates / 2**30, 6),
                    compression_input_gib=round(self.compression / 2**30, 6),
                    released_gib=round(self.physical / 2**30, 6),
                    isolated=self.isolated,
                )
            ),
            flush=True,
        )

    def start(self, name):
        self.zone = name
        self.emit("running")

    def check(self):
        self.steps += 1
        if monotonic() - self.last >= 5:
            self.emit("running")
        if not self.preview and self.files >= self.limit:
            raise _Paused
        return True

    def unlink(self, path, *, retired=False):
        self.check()
        info = path.lstat()
        if retired or not stat.S_ISREG(info.st_mode) or info.st_mtime >= self.recent:
            raise IntegrityError(f"Ineligible technical file: {path}")
        if self.preview:
            self.files += 1
            if info.st_nlink > 1:
                key = info.st_dev, info.st_ino
                self.shared[key] = self.shared.get(key, 0) + 1
                if not info.st_ino or self.shared[key] != info.st_nlink:
                    return
            self.candidates += info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size
        else:
            super().unlink(path)

    def compress(self, path):
        from ingesta_delta_lake.exchange_storage import _compact

        self.check()
        self.compression += m._span(path.lstat())
        if self.preview:
            self.files += 1
        else:
            self.physical += _compact(path)
            if not path.exists():
                self.files += 1


def _scan(base, sweep):
    from ingesta_delta_lake.exchange_storage import compact_silver
    from ingesta_delta_lake.pipeline_lots import maintain_lots

    published, inputs = m._layout(base / "gold")
    exchange = base / "exchange"
    _, current = m.envelope(published)
    if not is_industrial(current) or inputs is None:
        raise IntegrityError("Live industrial publication and input pointer required")
    ack = set()
    if m._pending_operations(published, ack) or m._reconciliation_in_use(published, inputs):
        raise IntegrityError("Finish the pending Gold operation before offline cleanup")
    previous = None
    if parent := current.get("previous_publication_id"):
        _, previous = m.envelope(published, parent)
    readers = list((published / "readers").glob("*.json")) + [
        p for p in (published / "leases").glob("*.json") if m._live_lease(p, datetime.now(UTC))
    ]
    guarded, technical = m._active_manifests(
        published, current, previous, [], readers, sweep, m._technical_floor(published)
    )
    sweep.start("inputs")
    m._clean_inputs(published, inputs, guarded, technical, sweep, ack, {})
    sweep.start("evidence")
    m._clean_copied(published, guarded, technical, [], sweep, {})
    sweep.start("auxiliary")
    m._clean_auxiliary(published, sweep, {})
    sweep.start("acknowledged")
    m._retire_technical_records(published, guarded, technical, sweep, ack, {})
    m._retire_reconciliation_checkpoints(published, inputs, sweep)
    for name, run, visit in (
        ("lots", maintain_lots, sweep.unlink),
        ("silver", compact_silver, sweep.compress),
    ):
        sweep.start("exchange/" + name)
        plan = {}
        while True:
            run(
                exchange / name,
                plan,
                before=sweep.recent,
                limit=8192,
                check=sweep.check,
                visit=visit,
            )
            if not plan:
                break


def cleanup(base, *, apply=False, limit=50000):
    base = base.resolve(strict=True)
    if limit < 1:
        raise ValueError("Positive file limit required")
    published = base / "gold/published"
    with ExitStack() as locks:
        for folder in (base / "checkpoint", base / "gold/checkpoint"):
            if read_json(folder / "identity.json").get("lane") != "live":
                raise IntegrityError("Expected Live owner")
            path = folder / "worker.lock"
            if path.resolve(strict=True) != path:
                raise IntegrityError("Indirect worker lock")
            locks.enter_context(portalocker.Lock(path, mode="rb", timeout=0))
        for name in ("live.priority", "pipeline", "writer"):
            path = published / f"{name}.lock"
            locks.enter_context(portalocker.Lock(path, mode="rb", timeout=0))
        for directory in (base / "exchange", base / "gold/inputs", published):
            if directory.resolve(strict=True) != directory:
                raise IntegrityError("Indirect storage root")
        recent = (datetime.now(UTC) - m.LIVE_GRACE).timestamp()
        for preview in [True, False] if apply else [True]:
            sweep = _Report(recent, preview, limit)
            try:
                _scan(base, sweep)
            except _Paused:
                sweep.emit("paused")
                return
            except Exception:
                sweep.emit("interrupted")
                raise
            sweep.emit("complete")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/pipelines/live"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=50000)
    opts = parser.parse_args()
    cleanup(opts.root, apply=opts.apply, limit=opts.limit)
