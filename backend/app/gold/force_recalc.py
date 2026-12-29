"""Bounded mandatory rescoring of previously published hours."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from .common import IntegrityError, read_json
from .live_hours import RECOVERY_BATCH, RECOVERY_MIN, recover_closures, recovery_budget

REQUEST_NAME = "force_score_recalc.json"
SCHEMA = "force-score-recalc-v1"
SLICE_HOURS = 4


def request_path(exchange: Path) -> Path:
    return exchange / REQUEST_NAME


def progress_path(gold: Path) -> Path:
    return gold / "checkpoint" / REQUEST_NAME


def read_request(exchange: Path) -> dict | None:
    path = request_path(exchange)
    if not path.exists():
        return None
    request = read_json(path)
    if (
        request.get("schema") != SCHEMA
        or not isinstance(request.get("request_id"), str)
        or not isinstance(request.get("start"), str)
        or not isinstance(request.get("end"), str)
        or request.get("reuse_prior_results") is not False
    ):
        raise IntegrityError("Force score recalculation request is invalid")
    origins = request.get("origins")
    if origins is not None and (
        not isinstance(origins, list) or not all(isinstance(item, str) for item in origins)
    ):
        raise IntegrityError("Force score recalculation origins are invalid")
    datetime.fromisoformat(request["start"])
    datetime.fromisoformat(request["end"])
    return request


def load_progress(gold: Path, request: dict) -> dict:
    path = progress_path(gold)
    if path.exists():
        progress = read_json(path)
        if progress.get("request_id") == request["request_id"]:
            return progress
    return {
        "request_id": request["request_id"],
        "slice_start": request["start"],
        "after": None,
        "complete": False,
    }


def pending(exchange: Path, gold: Path) -> bool:
    request = read_request(exchange)
    if request is None:
        return False
    return not load_progress(gold, request).get("complete")


def select_hours(
    visible,
    coverage,
    request: dict,
    progress: dict,
    *,
    prepare,
    dependency_changed,
    observed_changes=None,
    has_observations=None,
    first_hour=None,
    last_cycle_seconds=0.0,
    budget_rows=1_000_000,
) -> tuple[list, dict]:
    """Return the next forced closures and the cursor to persist after publication."""
    start = datetime.fromisoformat(request["start"])
    end = datetime.fromisoformat(request["end"])
    if first_hour is not None:
        start = max(start, first_hour)
    slice_start = datetime.fromisoformat(progress.get("slice_start") or request["start"])
    if slice_start < start:
        slice_start = start
    after = progress.get("after")
    origins = set(request.get("origins") or ())
    selected: list = []
    complete = slice_start >= end
    next_progress = {
        "request_id": request["request_id"],
        "slice_start": slice_start.isoformat(),
        "after": after,
        "complete": complete,
    }
    if complete:
        return selected, next_progress
    budget = max(RECOVERY_MIN, min(RECOVERY_BATCH, recovery_budget(last_cycle_seconds)))
    while slice_start < end and len(selected) < budget:
        slice_end = min(end, slice_start + timedelta(hours=SLICE_HOURS))
        positions: dict = {}
        candidates = recover_closures(
            visible,
            coverage,
            (slice_start, slice_end),
            budget_rows,
            prepare=prepare,
            dependency_changed=dependency_changed,
            observed_changes=observed_changes,
            has_observations=has_observations,
            after=after,
            positions=positions,
            newest_first=False,
            force=True,
        )
        if origins:
            candidates = [
                row for row in candidates if positions.get(row[0], (None, None))[0] in origins
            ]
        room = budget - len(selected)
        page = candidates[:room]
        selected.extend(page)
        if len(candidates) > len(page):
            if not page:
                return selected, next_progress
            last = page[-1]
            next_progress = {
                "request_id": request["request_id"],
                "slice_start": slice_start.isoformat(),
                "after": [last[1], last[0]],
                "complete": False,
            }
            return selected, next_progress
        slice_start = slice_end
        after = None
        next_progress = {
            "request_id": request["request_id"],
            "slice_start": slice_start.isoformat(),
            "after": None,
            "complete": slice_start >= end,
        }
    return selected, next_progress
