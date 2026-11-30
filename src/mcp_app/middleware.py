"""ASGI middleware: run the check chain and attach the caller to scope.

A low-level ASGI middleware (instead of Starlette's `BaseHTTPMiddleware`)
because the streamable-HTTP transport sends streaming responses, which
`BaseHTTPMiddleware` would buffer.

The chain decides from the token and the headers alone. The request body is
never read here, so a request without a valid token of a released client is
refused before the server buffers anything.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import anyio.to_thread
from papaia_kit.authz import CORRELATION_HEADER, ORIGIN_HEADER, AuthzDenied, bearer_token
from papaia_kit.errors import CONTENT_TYPE, build_envelope, normalize_correlation_id
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from auth.authz import MCP_OPERATION, REST_OPERATION, ServerAuthz
from auth.models import Caller

logger = logging.getLogger(__name__)

# Scope-state keys; exposed to tools via ``get_http_request().state``.
STATE_CALLER = "caller"
STATE_PRINCIPAL = "principal"

_PUBLIC_PATHS = frozenset({"/health", "/healthz"})
# Not public: guarded by the admin token inside the handlers (http_api.py),
# because its caller is the management service, not an OIDC user.
_ADMIN_PREFIX = "/admin/api/"
_REST_PREFIX = "/api/"


class AuthzMiddleware:
    def __init__(self, app: ASGIApp, *, authz: ServerAuthz) -> None:
        self.app = app
        self._authz = authz

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in _PUBLIC_PATHS or path.startswith(_ADMIN_PREFIX):
            await self.app(scope, receive, send)
            return

        token = bearer_token(_get_header(scope, b"authorization")) or ""
        correlation_id = _get_header(scope, CORRELATION_HEADER.lower().encode("latin-1"))
        origin_header = _get_header(scope, ORIGIN_HEADER.lower().encode("latin-1"))
        operation = REST_OPERATION if path.startswith(_REST_PREFIX) else MCP_OPERATION
        try:
            # The chain may fetch the issuer's keys (blocking, short timeout).
            principal = await anyio.to_thread.run_sync(
                lambda: self._authz.check(
                    token,
                    operation=operation,
                    correlation_id=correlation_id,
                    origin_header=origin_header,
                )
            )
        except AuthzDenied as denied:
            # The reason stays in the log; the caller only sees the class.
            logger.info("Request refused: %s", denied.reason.value)
            await _respond(send, denied.status, denied.envelope.to_dict())
            return
        except Exception:
            logger.exception("Unexpected error in the check chain")
            envelope = build_envelope(
                "PK-INTERNAL-001", correlation_id=normalize_correlation_id(correlation_id)
            )
            await _respond(send, envelope.status, envelope.to_dict())
            return

        # The person and the roles come from the verified token only; the
        # flat `roles` claim drives the trimming of map entries.
        state = scope.setdefault("state", {})
        state[STATE_CALLER] = Caller(sub=principal.sub, roles=principal.roles)
        state[STATE_PRINCIPAL] = principal
        await self.app(scope, receive, send)


def _get_header(scope: Scope, name: bytes) -> str | None:
    for raw_name, raw_value in scope.get("headers", []):
        if raw_name.lower() == name:
            return raw_value.decode("latin-1")
    return None


async def _respond(send: Send, status: int, body: dict[str, Any]) -> None:
    payload = json.dumps(body).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", CONTENT_TYPE.encode("ascii")),
        (b"content-length", str(len(payload)).encode("ascii")),
    ]
    if status == 401:
        headers.append((b"www-authenticate", b'Bearer realm="mcp", error="invalid_token"'))
    start: Message = {"type": "http.response.start", "status": status, "headers": headers}
    await send(start)
    body_msg: Message = {"type": "http.response.body", "body": payload}
    await send(body_msg)
