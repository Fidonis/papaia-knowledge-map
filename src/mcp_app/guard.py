"""ASGI guard: the input of the standard operations, answered with the error envelope.

kit exposes.v1 requires that invalid input to an operation is refused with the
``error.v1`` envelope of class ``invalid_input`` and the sent correlation id. The MCP
transport turns every error raised inside a tool into a tool result with ``isError``,
which carries no envelope, so the input of ``describe_access`` and ``check_access`` is
checked here, behind the check chain and before the MCP transport: a misfit is answered
with a JSON-RPC error whose ``data`` is the envelope. Every other request, and every
fitting call, passes on unchanged with the body it came with.

The check is the one the tools run (``service.check_access_input``); the message names
fields and limits, never a value.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from papaia_kit.correlation import (
    CORRELATION_HEADER,
    accept_correlation_id,
    correlation_id_from_mcp_meta,
)
from papaia_kit.errors import build_envelope
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from service import check_access_input

logger = logging.getLogger(__name__)

GUARDED_TOOLS = frozenset({"describe_access", "check_access"})
INVALID_INPUT_CODE = "PK-INPUT-001"
# JSON-RPC "Invalid params".
JSONRPC_INVALID_PARAMS = -32602
# A tools/call of a standard operation is small: 100 short ids. A larger body is not
# read whole here and passes on to the transport, which applies its own limits.
MAX_INSPECTED_BODY = 256 * 1024


class StandardOperationGuard:
    def __init__(self, app: ASGIApp, *, path: str) -> None:
        self.app = app
        base = "/" + path.strip("/")
        self._paths = frozenset({base, base + "/"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or scope.get("path") not in self._paths
        ):
            await self.app(scope, receive, send)
            return
        received: list[Message] = []
        body = b""
        while len(body) <= MAX_INSPECTED_BODY:
            message = await receive()
            received.append(message)
            if message["type"] != "http.request":
                break
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        if len(body) <= MAX_INSPECTED_BODY:
            answer = _refusal(scope, body)
            if answer is not None:
                await _respond(send, answer)
                return

        async def replay() -> Message:
            if received:
                return received.pop(0)
            return await receive()

        await self.app(scope, replay, send)


def _refusal(scope: Scope, body: bytes) -> dict[str, Any] | None:
    """The JSON-RPC error for a tools/call of a guarded tool whose input does not fit,
    or None for anything else (including bodies that are no JSON-RPC request)."""
    try:
        message = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(message, dict) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    if not isinstance(params, dict) or params.get("name") not in GUARDED_TOOLS:
        return None
    name = str(params["name"])
    problem = check_access_input(name, params.get("arguments", {}))
    if problem is None:
        return None
    # The problem may name an unknown field, which the caller chose: quoted and cut.
    logger.info("Refused %s: %.200r", name, problem)
    envelope = build_envelope(INVALID_INPUT_CODE, correlation_id=_correlation_id(scope, params))
    return {
        "jsonrpc": "2.0",
        "id": message.get("id"),
        "error": {
            "code": JSONRPC_INVALID_PARAMS,
            "message": f"invalid input to {name}",
            "data": envelope.to_dict(),
        },
    }


def _correlation_id(scope: Scope, params: dict[str, Any]) -> str:
    """The sent correlation id: the header the check chain reads, else the MCP `_meta`
    entry, else a new one."""
    wanted = CORRELATION_HEADER.lower().encode("latin-1")
    for name, value in scope.get("headers", []):
        if name.lower() == wanted:
            return accept_correlation_id(value.decode("latin-1"))
    return correlation_id_from_mcp_meta(params.get("_meta"))


async def _respond(send: Send, body: dict[str, Any]) -> None:
    payload = json.dumps(body).encode("utf-8")
    start: Message = {
        "type": "http.response.start",
        "status": 200,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode("ascii")),
        ],
    }
    await send(start)
    await send({"type": "http.response.body", "body": payload})
