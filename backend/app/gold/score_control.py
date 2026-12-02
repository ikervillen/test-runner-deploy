"""Local command channel. Connecting to a Unix socket does not write the mounted volume."""

from __future__ import annotations

import json
import os
import socket
import socketserver
from contextlib import contextmanager, suppress
from threading import Thread

from pydantic import ValidationError
from structlog import get_logger

from app.domain.errors import ApplicationError

from .common import IntegrityError, canonical
from .score_policy import Proposal, conflict

WIRE_BYTES = 16_384


def command_path(published):
    return published.parent / "checkpoint" / "score-policy.sock"


@contextmanager
def configuration_commands(policy):
    if os.name != "posix":
        yield
        return
    path = command_path(policy.root)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(2)
            try:
                line = self.rfile.readline(WIRE_BYTES + 1)
                if not line.endswith(b"\n") or len(line) > WIRE_BYTES:
                    raise conflict("Solicitud demasiado grande o incompleta.", status=422)
                data = json.loads(line)
                result = {
                    "event": policy.schedule(
                        Proposal.model_validate(data["proposal"]), data["actor"]
                    )
                }
            except ApplicationError as error:
                result = {"error": error.message, "status": error.status_code}
            except (TypeError, ValueError, KeyError, ValidationError):
                result = {"error": "La solicitud o la configuración no son válidas.", "status": 422}
            except OSError:
                return
            with suppress(OSError):
                self.wfile.write(canonical(result) + b"\n")

    server = None
    try:
        if path.is_symlink() or (path.exists() and not path.is_socket()):
            raise IntegrityError("Score command path is occupied")
        if path.is_socket():
            path.unlink()
        server = socketserver.UnixStreamServer(str(path), Handler)
        path.chmod(0o600)
    except (IntegrityError, OSError) as exc:
        if server is not None:
            server.server_close()
        get_logger().warning(
            "gold_score_command_channel_unavailable", error_type=type(exc).__name__
        )
        yield
        return
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
            with suppress(OSError):
                path.unlink(missing_ok=True)


def send_proposal(root, proposal: Proposal, actor: str):
    family = getattr(socket, "AF_UNIX", None)
    if family is None:
        raise conflict("El canal local de Gold no está disponible.", status=503)
    try:
        with socket.socket(family, socket.SOCK_STREAM) as client:
            client.settimeout(3)
            client.connect(str(command_path(root)))
            client.sendall(
                canonical({"actor": actor, "proposal": proposal.model_dump(mode="json")}) + b"\n"
            )
            with client.makefile("rb") as stream:
                raw = stream.readline(WIRE_BYTES + 1)
            if not raw.endswith(b"\n") or len(raw) > WIRE_BYTES:
                raise ValueError("Invalid Gold response")
            result = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise conflict("El propietario de Gold no confirma la operación.", status=503) from exc
    if "error" in result:
        raise conflict(result["error"], status=result["status"])
    return result["event"]
