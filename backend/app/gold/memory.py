"""Small, flushed memory samples for attributing native worker peaks."""

from __future__ import annotations

import ctypes
import gc
import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from time import monotonic
from typing import Any

import pyarrow as pa

_trace: ContextVar[tuple[str, int] | None] = ContextVar("gold_memory_trace", default=None)
_CGROUP = Path("/sys/fs/cgroup")


def _number(path: Path) -> int | None:
    with suppress(OSError, ValueError):
        return int(path.read_text().strip())
    return None


def _fields(path: Path, keys: set[str]) -> dict[str, int]:
    with suppress(OSError, ValueError):
        return {
            key.rstrip(":"): int(value.split()[0])
            for line in path.read_text().splitlines()
            for key, _, value in [line.strip().replace("\t", " ").partition(" ")]
            if key.rstrip(":") in keys
        }
    return {}


def sample() -> dict[str, Any]:
    process = _fields(Path("/proc/self/status"), {"VmRSS", "VmHWM"})
    return {
        "rss_bytes": process["VmRSS"] * 1024 if "VmRSS" in process else None,
        "rss_high_water_bytes": process["VmHWM"] * 1024 if "VmHWM" in process else None,
        "arrow_bytes": pa.total_allocated_bytes(),
        "cgroup_bytes": _number(_CGROUP / "memory.current"),
        "cgroup_limit_bytes": _number(_CGROUP / "memory.max"),
        "cgroup_peak_bytes": _number(_CGROUP / "memory.peak"),
        "cgroup_stat": _fields(_CGROUP / "memory.stat", {"anon", "file", "shmem"}),
        "cgroup_events": _fields(_CGROUP / "memory.events", {"max", "oom", "oom_kill"}),
    }


@contextmanager
def worker_memory(lane: str, cycle: int) -> Iterator[None]:
    token = _trace.set((lane, cycle))
    try:
        yield
    finally:
        _trace.reset(token)


@contextmanager
def memory_stage(name: str, *, table: str | None = None) -> Iterator[None]:
    trace = _trace.get()
    if trace is None:
        yield
        return
    lane, cycle = trace
    started = monotonic()
    fields = {
        "event": "gold_stage_memory",
        "lane": lane,
        "pid": os.getpid(),
        "cycle": cycle,
        "stage": name,
        "table": table,
    }
    print(json.dumps({**fields, "phase": "before", **sample()}), flush=True)
    try:
        yield
    finally:
        print(
            json.dumps(
                {**fields, "phase": "after", "seconds": round(monotonic() - started, 3), **sample()}
            ),
            flush=True,
        )


def release_idle_memory() -> None:
    gc.collect()
    pa.default_memory_pool().release_unused()
    # glibc can retain freed Rust/Python arenas in RSS. This is optional on
    # non-glibc systems and does not change the lifetime of live buffers.
    if sys.platform == "linux":
        with suppress(OSError, AttributeError):
            ctypes.CDLL(None).malloc_trim(0)
