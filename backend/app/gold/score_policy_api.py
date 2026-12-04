"""Application routes for viewing, simulating and requesting a Gold score policy."""

from datetime import UTC, datetime, timedelta
from hmac import compare_digest
from itertools import islice
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from app.config import Settings
from app.domain.errors import ApplicationError
from app.infrastructure.cache import LruCache

from .common import IntegrityError, digest
from .live_archive import eligible_cutoff
from .score_control import command_path, send_proposal
from .score_policy import (
    EDITABLE,
    Changes,
    Proposal,
    configuration,
    conflict,
    effective_version,
    event_history,
    policy_head,
    valid_id,
)
from .score_simulation import SimulationRange, simulate, simulate_range, simulation_floor
from .simulation_catalog import production_catalog


def next_hour(cutoff, zone, now):
    plant = now.astimezone(zone).replace(tzinfo=None)
    if cutoff:
        plant = max(plant, datetime.fromisoformat(cutoff))
    candidate = plant.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    while (
        candidate.replace(tzinfo=zone, fold=0).utcoffset()
        != candidate.replace(tzinfo=zone, fold=1).utcoffset()
    ):
        candidate += timedelta(hours=1)
    return candidate


def register_score_policy(app: FastAPI, settings: Settings, reads, delivery):
    root = settings.resolved_gold_root
    timezone = ZoneInfo(settings.gold_live_timezone)
    production_cache: LruCache = LruCache(4)
    projection_cache: LruCache = LruCache(32)
    reference_cache: LruCache = LruCache(12)
    configuration_cache: LruCache = LruCache(8)
    audit_cache: LruCache = LruCache(4)

    def manager(request):
        principal = getattr(request.state, "principal", None)
        secret = settings.gold_score_authority
        proof = request.headers.get("X-Fenix-Score-Authority", "").encode()
        return (
            secret is not None
            and compare_digest(proof, secret.get_secret_value().encode())
            and settings.auth_mode == "trusted_proxy"
            and principal is not None
            and (settings.auth_manager_role in principal.roles)
        )

    @app.get("/api/live/configuration")
    async def current(request: Request):
        can_manage = manager(request)

        def read():
            try:
                version = effective_version(root)
                pin = version["publication_id"]
                config_id = version["config_id"]
                if not valid_id(pin) or not valid_id(config_id):
                    raise IntegrityError("Invalid effective configuration receipt")
                snapshot = reads.snapshot(root, None)
                pending = snapshot.publication_id != pin
                if pending:
                    # Promotion and its effective receipt are atomic individually. In
                    # the gap, the last certified policy remains useful for consultation.
                    reads.snapshot(root, pin)
                config = configuration_cache.get_or_compute(
                    config_id, lambda: configuration(root, config_id)
                )[0]
                head = policy_head(root)
                events = audit_cache.get_or_compute(
                    head, lambda: list(islice(event_history(root, head), 30))
                )[0]
                now = datetime.now(UTC)
                floor = simulation_floor()
                upcoming = next_hour(version["cutoff"], timezone, now).isoformat()
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                IntegrityError,
                ApplicationError,
            ) as exc:
                raise conflict(
                    "Gold no acredita una configuración para la publicación actual.", status=503
                ) from exc
            return {
                "effective": version,
                "publication_pending": pending,
                "score": config["score"],
                "head": head,
                "next_hour": upcoming,
                "history_until": eligible_cutoff(settings, now).isoformat(),
                "history_from": floor.isoformat() if floor else None,
                "editable": list(EDITABLE),
                "can_activate": bool(
                    not pending
                    and can_manage
                    and version["cutoff"]
                    and command_path(root).is_socket()
                ),
                "events": events
                if can_manage
                else [
                    {k: v for k, v in event.items() if k not in {"actor", "reason"}}
                    for event in events
                ],
            }

        return JSONResponse(
            await delivery.run(("score-policy", can_manage), read, light=True, request=request),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/live/configuration/activate", status_code=201)
    async def activate(proposal: Proposal, request: Request):
        import asyncio

        if not manager(request):
            raise conflict(
                "La activación requiere un gestor acreditado por la pasarela.", status=403
            )
        principal = request.state.principal

        def activate_accredited():
            try:
                accredited = effective_version(root)["publication_id"]
                publication = reads.snapshot(root, None).publication_id
            except (OSError, ValueError, KeyError, IntegrityError, ApplicationError) as exc:
                raise conflict("Gold no acredita la configuración vigente.", status=503) from exc
            if accredited != publication:
                raise conflict(
                    "Gold aún está acreditando la configuración de su nueva publicación."
                )
            return send_proposal(root, proposal, principal.user)

        event = await asyncio.to_thread(activate_accredited)
        return {"event": event}

    @app.post("/api/live/configuration/simulate/{publication}/{result}")
    async def compare(publication: str, result: str, payload: Changes, request: Request):
        key = ("score-simulation", publication, result, digest(payload.changes))
        return await delivery.run(
            key,
            lambda: simulate(settings, publication, result, payload.changes, reads=reads),
            low_priority=True,
            request=request,
        )

    @app.post("/api/live/configuration/simulate")
    async def compare_range(payload: SimulationRange, request: Request):
        payload.check_range()
        key = ("score-simulation-range", digest(payload.model_dump(mode="json")))

        def compare_page():
            return simulate_range(
                settings,
                payload,
                reads=reads,
                projections=projection_cache,
                references=reference_cache,
                configurations=configuration_cache,
            )

        return JSONResponse(
            await delivery.run(key, compare_page, low_priority=True, request=request),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/live/configuration/productions")
    async def compare_productions(
        request: Request,
        field: Literal["model", "segment", "line", "production"] = "model",
        text: str = Query(default="", max_length=256),
        line: str | None = Query(default=None, max_length=24),
        machine: int | None = Query(default=None, ge=1),
        state: Literal["active", "closed", "unknown"] | None = None,
        publication: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
        offset: int = Query(default=0, ge=0),
    ):
        return await delivery.run(
            ("simulation-productions", field, text, line, machine, state, publication, offset),
            lambda: production_catalog(
                settings,
                reads,
                production_cache,
                field=field,
                text=text.strip(),
                line=line,
                machine=machine,
                state=state,
                publication=publication,
                offset=offset,
            ),
            low_priority=True,
            request=request,
        )
