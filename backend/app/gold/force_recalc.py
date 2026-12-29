"""Bounded mandatory rescoring of previously published hours."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from .common import IntegrityError, read_json
from .evidence import EvidenceBytesMismatch, EvidenceFragmentMissing
from .lanes import canonical_hour, hour_holding
from .live_hours import RECOVERY_MIN, recover_closures, recovery_budget

REQUEST_NAME = "force_score_recalc.json"
SCHEMA = "force-score-recalc-v1"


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
        if progress.get("request_id") == request["request_id"] and "before" in progress:
            return progress
    return {
        "request_id": request["request_id"],
        "before": hour_holding(datetime.fromisoformat(request["end"]))[1].isoformat(),
        "retry": {},
        "complete": False,
    }


def pending(exchange: Path, gold: Path) -> bool:
    request = read_request(exchange)
    if request is None:
        return False
    return not load_progress(gold, request).get("complete")


def band_hours(seconds: float) -> int:
    return max(1, (recovery_budget(seconds) - RECOVERY_MIN) // RECOVERY_MIN)


def select_hours(
    visible,
    coverage,
    request: dict,
    progress: dict,
    *,
    prepare,
    dependency_changed,
    first_hour=None,
    last_cycle_seconds=0.0,
    budget_rows=1_000_000,
    horizon=None,
) -> tuple[list, dict]:
    """Visit a bounded band, then rotate unresolved hours without replaying ready peers."""
    start = datetime.fromisoformat(request["start"])
    if first_hour is not None:
        start = max(start, first_hour)
    upper = datetime.fromisoformat(progress["before"])
    retry = progress.get("retry", {})
    page = {
        "request_id": request["request_id"],
        "before": upper.isoformat(),
        "start": start.isoformat(),
        "targets": [],
        "previous": progress["before"],
        "done": {},
        "origins": request.get("origins", []),
        "blocked": [],
        "hours": [],
    }
    if upper > start:
        # Keep capacity for normal recent and historical recovery.
        hours = band_hours(last_cycle_seconds)
        left = max(start, upper - timedelta(hours=hours))
        page["before"] = left.isoformat()
    elif retry:
        stamp = progress.get("next_retry")
        key = stamp if isinstance(stamp, str) and stamp in retry else max(retry)
        left = datetime.fromisoformat(key)
        upper = left + timedelta(hours=1)
    else:
        return [], page
    page["slice_start"] = left.isoformat()
    origins = set(request.get("origins") or ())
    selected = []
    while left < upper:
        stamp = left.isoformat()
        end = left + timedelta(hours=1)
        page["hours"].append(stamp)
        telemetry: dict = {}
        done = set(retry.get(stamp, ()))
        if done:
            page["done"][stamp] = sorted(done)
        if horizon is not None and end > horizon:
            # Never score an incomplete final hour at an invented future cutoff.
            page["blocked"].append(stamp)
            left = end
            continue
        try:
            candidates = recover_closures(
                visible,
                coverage,
                (left, end),
                budget_rows,
                prepare=prepare,
                dependency_changed=dependency_changed,
                telemetry=telemetry,
                force=True,
                completed=done,
                origins=origins,
            )
        except (EvidenceBytesMismatch, EvidenceFragmentMissing, FileNotFoundError):
            page["blocked"].append(stamp)
            left = end
            continue
        if any(telemetry["discarded"].values()):
            page["blocked"].append(stamp)
        selected.extend(candidates)
        left = end
    page["targets"] = selected
    return selected, page


def missing_owners(page: dict, productions) -> list[str]:
    """Gold's prior publication may not yet include a newly imported DANTA owner."""
    missing = []
    origins = set(page.get("origins", ()))
    for stamp in page["hours"]:
        start = datetime.fromisoformat(stamp)
        owners, ambiguous = canonical_hour(productions, start, start + timedelta(hours=1))
        expected = {
            key for key, row in owners.items() if not origins or row["origen_fenix"] in origins
        }
        planned = {r[0] for r in page["targets"] if r[1] == stamp}
        if ambiguous or expected - planned - set(page.get("done", {}).get(stamp, ())):
            missing.append(stamp)
    return missing


def acknowledge(progress: dict, page: dict, ready: list, missing=()) -> dict:
    """Only newly computed and published scores can clear a target."""
    if (
        progress["complete"]
        or page["previous"] != progress["before"]
        or progress["request_id"] != page["request_id"]
    ):
        return progress
    retry = dict(progress.get("retry", {}))
    accepted = {tuple(row) for row in ready}
    for stamp in page["hours"]:
        targets = [row for row in page["targets"] if row[1] == stamp]
        done = set(retry.pop(stamp, ()))
        done.update(row[0] for row in targets if tuple(row) in accepted)
        if (
            stamp in missing
            or stamp in page["blocked"]
            or any(row[0] not in done for row in targets)
        ):
            retry[stamp] = sorted(done)
    last = page["hours"][-1] if page["hours"] else ""
    following = max((key for key in retry if key < last), default=None)
    return {
        "request_id": page["request_id"],
        "before": page["before"],
        "retry": retry,
        "next_retry": following or max(retry, default=None),
        "complete": page["before"] <= page["start"] and not retry,
    }
