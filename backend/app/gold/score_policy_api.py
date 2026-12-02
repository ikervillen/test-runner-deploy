"""Application routes for viewing, simulating and requesting a Gold score policy."""

from hmac import compare_digest
from itertools import islice

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.config import Settings

from .common import IntegrityError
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
)
from .score_simulation import simulate


def register_score_policy(app: FastAPI, settings: Settings, reads, delivery):
    root = settings.resolved_gold_root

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
                snapshot = reads.snapshot(root, None)
                if snapshot.publication_id != version["publication_id"]:
                    raise IntegrityError(
                        "Effective configuration receipt does not match the published pin"
                    )
                config = configuration(root, version["config_id"])
                head = policy_head(root)
                events = list(islice(event_history(root, head), 30))
            except (OSError, ValueError, KeyError, IntegrityError) as exc:
                raise conflict(
                    "Gold no acredita una configuración para la publicación actual.", status=503
                ) from exc
            return {
                "effective": version,
                "score": config["score"],
                "head": head,
                "editable": list(EDITABLE),
                "can_activate": bool(
                    can_manage and version["cutoff"] and command_path(root).is_socket()
                ),
                "events": events
                if can_manage
                else [
                    {k: v for k, v in event.items() if k not in {"actor", "reason"}}
                    for event in events
                ],
            }

        return JSONResponse(
            await delivery.run(("score-policy", can_manage), read),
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
        event = await asyncio.to_thread(send_proposal, root, proposal, principal.user)
        return {"event": event}

    @app.post("/api/live/configuration/simulate/{publication}/{result}")
    async def compare(publication: str, result: str, payload: Changes):
        from .common import digest

        return await delivery.run(
            ("score-simulation", publication, result, digest(payload.changes)),
            lambda: simulate(settings, publication, result, payload.changes, reads=reads),
            low_priority=True,
        )
