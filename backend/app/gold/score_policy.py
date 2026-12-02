"""Versioned score weights and temporal selection. Gold alone owns the files."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from re import fullmatch
from threading import RLock
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from app.domain.errors import ApplicationError
from app.domain.score_config import SEVERITIES

from .common import IntegrityError, atomic_json, digest, immutable_json, read_json
from .scoring import validate_config

EDITABLE = {
    "weights.mia_defect": ("weights", "mia_defect"),
    "weights.dar": ("weights", "dar"),
    "weights.zc": ("weights", "zc"),
    **{f"weights.categories.{name}": ("weights", "categories", name) for name in SEVERITIES},
    **{
        f"score.interpretation.{name}": ("score", "interpretation", name)
        for name in ("good_max", "observed_max", "bad_max")
    },
}
Amount = Annotated[float, Field(ge=0, strict=True, allow_inf_nan=False)]


class Changes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changes: dict[str, Amount] = Field(max_length=len(EDITABLE))


class Proposal(Changes):
    base: str = Field(pattern=r"^[a-f0-9]{64}$")
    head: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    effective_from: datetime
    reason: str = Field(min_length=1, max_length=400)
    restore: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def conflict(message, *, status=409):
    return ApplicationError("SCORE_POLICY_CONFLICT", message, status_code=status)


def amend(score, changes):
    if not changes.keys() <= EDITABLE.keys():
        raise conflict("Solo se pueden modificar los pesos y umbrales autorizados.", status=422)
    target = deepcopy(score)
    for name, value in changes.items():
        path = EDITABLE[name]
        node = target
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    try:
        validate_config(target)
    except (IntegrityError, ApplicationError) as exc:
        raise conflict(str(exc), status=422) from exc
    weights = target["weights"]
    if not any(
        float(value) > 0
        for value in (
            weights["mia_defect"],
            weights["dar"],
            weights["zc"],
            *weights["categories"].values(),
        )
    ):
        raise conflict("Al menos un componente debe tener peso positivo.", status=422)
    return target


def valid_id(identity):
    return isinstance(identity, str) and fullmatch("[0-9a-f]{64}", identity) is not None


def configuration(root, identity):
    if not valid_id(identity):
        raise IntegrityError("Invalid effective score configuration identity")
    value = read_json(root / "configs" / f"{identity}.json")
    if (
        value.get("schema_id") != "quality-effective-config-v1"
        or digest([value["score"], value["catalogs"]]) != identity
    ):
        raise IntegrityError("Effective score configuration hash differs")
    validate_config(value["score"])
    return value


def store_configuration(root, score, catalogs):
    identity = digest([score, catalogs])
    immutable_json(
        root / "configs" / f"{identity}.json",
        {"schema_id": "quality-effective-config-v1", "score": score, "catalogs": catalogs},
    )
    return identity


def effective_version(root):
    path = root / "score-policy" / "effective.json"
    if path.exists():
        return read_json(path)
    # This receipt was written by the previous Live owner after a complete horizon.
    receipt = read_json(root / "lanes" / "live.json")
    if receipt.get("status") != "ACKNOWLEDGED" or receipt.get("horizon") != "COMPLETE":
        raise IntegrityError("No complete Live configuration receipt")
    return {
        "config_id": receipt["effective_config_id"],
        "publication_id": receipt["publication_id"],
        "cutoff": None,
        "activation": None,
    }


def event_history(root, head):
    seen = set()
    while head is not None:
        if not valid_id(head) or head in seen:
            raise IntegrityError("Invalid score policy audit chain")
        seen.add(head)
        event = read_json(root / "score-policy" / "events" / f"{head}.json")
        if digest(event) != head:
            raise IntegrityError("Invalid score policy event hash")
        yield {"id": head, **event}
        head = event["previous"]


def policy_head(root):
    path = root / "score-policy" / "head.json"
    return read_json(path)["head"] if path.is_file() else None


class ScorePolicy:
    def __init__(self, root: Path, *, timezone: str, interval: int):
        self.root, self.interval = root, interval
        self.zone = ZoneInfo(timezone)
        self.lock = RLock()
        self.head = None
        self.events = ()
        self.processing_cutoff: datetime | None = None

    def timeline(self):
        with self.lock:
            head = policy_head(self.root)
            if head != self.head:
                self.events = tuple(reversed(tuple(event_history(self.root, head))))
                self.head = head
            return self.events

    def start_cut(self, cutoff):
        with self.lock:
            self.processing_cutoff = cutoff
            return self.timeline()

    def effective(self, cutoff, base, *, publication):
        events = self.timeline()
        selected = next(
            (
                event
                for event in reversed(events)
                if datetime.fromisoformat(event["effective_from"]) <= cutoff
            ),
            None,
        )
        value = {
            "config_id": selected["config_id"] if selected else base,
            "publication_id": publication,
            "cutoff": cutoff.isoformat(),
            "activation": selected["id"] if selected else None,
        }
        path = self.root / "score-policy" / "effective.json"
        if not path.is_file() or read_json(path) != value:
            atomic_json(path, value)

    def schedule(self, request: Proposal, actor: str, *, now=None):
        with self.lock:
            return self._schedule(request, actor, now=now)

    def _schedule(self, request, actor, *, now=None):
        events = self.timeline()
        effective = effective_version(self.root)
        actor, reason = actor.strip(), request.reason.strip()
        if not actor or not reason or len(actor) > 256:
            raise conflict("Identidad y motivo acreditados requeridos.", status=422)
        when = request.effective_from
        current = (now or datetime.now(UTC)).astimezone(self.zone).replace(tzinfo=None)
        last_cut = effective.get("cutoff")
        floor = max(
            current,
            self.processing_cutoff or current,
            datetime.fromisoformat(last_cut) if last_cut else current,
        )
        previous = events[-1] if events else None
        if not last_cut or request.head != self.head or request.base != effective["config_id"]:
            raise conflict("La configuración efectiva ha cambiado. Actualiza la consulta.")
        if previous and datetime.fromisoformat(previous["effective_from"]) > datetime.fromisoformat(
            last_cut
        ):
            raise conflict("Ya hay una activación pendiente de confirmación por Gold.")
        if (
            when.tzinfo is not None
            or when.microsecond
            or when <= floor
            or (when - when.replace(hour=0, minute=0, second=0)).total_seconds() % self.interval
            or (previous and when <= datetime.fromisoformat(previous["effective_from"]))
        ):
            raise conflict(
                "Selecciona un corte Fenix futuro y posterior al último programado.", status=422
            )
        # A plain local clock is ambiguous or invalid on the DST transition.
        if (
            when.replace(tzinfo=self.zone, fold=0).utcoffset()
            != when.replace(tzinfo=self.zone, fold=1).utcoffset()
        ):
            raise conflict("El corte coincide con el cambio de hora.", status=422)
        original = configuration(self.root, request.base)
        if request.restore:
            known = {value for event in events for value in (event["base"], event["config_id"])}
            if request.changes or request.restore not in known:
                raise conflict("Selecciona una versión histórica acreditada.", status=422)
            restored = configuration(self.root, request.restore)
            changes = {}
            for name, path in EDITABLE.items():
                source = restored["score"]
                for key in path:
                    source = source[key]
                changes[name] = source
        else:
            changes = request.changes
        if not changes:
            raise conflict("No se han indicado cambios.", status=422)
        score = amend(original["score"], changes)
        config_id = store_configuration(self.root, score, original["catalogs"])
        event = {
            "schema_id": "gold-score-activation-v1",
            "previous": self.head,
            "base": request.base,
            "config_id": config_id,
            "effective_from": when.isoformat(),
            "requested_at": utc_time(now),
            "actor": actor,
            "reason": reason,
            "restore": request.restore,
        }
        identity = digest(event)
        immutable_json(self.root / "score-policy" / "events" / f"{identity}.json", event)
        atomic_json(self.root / "score-policy" / "head.json", {"head": identity})
        return {"id": identity, **event}


def utc_time(now):
    return (now or datetime.now(UTC)).astimezone(UTC).isoformat()


def window_configuration(window, previous, cutoff, baseline, timeline, root, cache):
    # A prior intrahour calculation does not pin the next, longer cutoff.
    if previous and (previous["corte"] == window.cutoff or previous["fin"] < cutoff):
        identity = previous["config_id"]
    else:
        identity = next(
            (
                entry["config_id"]
                for entry in reversed(timeline)
                if datetime.fromisoformat(entry["effective_from"]) <= window.cutoff
            ),
            baseline[0],
        )
    if identity == baseline[0]:
        return baseline
    if identity not in cache:
        cache[identity] = configuration(root, identity)["score"]
    return identity, cache[identity]
