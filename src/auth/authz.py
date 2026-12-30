"""Server side of the shared check chain (``papaia_kit.authz``).

Every request on the MCP and REST paths is checked by the same chain as every
other server of the platform: signature and exact issuer, access token type,
a single audience (several only at a ``trust: platform`` server and only from
the chat client), ``azp`` in the allow list of the own audience, identity
kind, and the effect the allow list releases for that ``azp``. The ``scope``
claim is never read.

The map serves persons only. A service account (a token without a session
id) is refused even when the allow list names its client, so the map can
never become a way around role trimming. Every operation of the map has the
effect ``read``: it answers with references and writes nothing but its own
telemetry.

This module adds what the kit leaves to the server: reading the allow list
file (re-read when it changes, fail closed when it is missing or invalid),
fetching the issuer's keys with a short timeout, and the audit sink (which
writes its rows whatever the logging verbosity is).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
from papaia_kit.authz import (
    AuditSink,
    AzpAllowList,
    CheckChain,
    Effect,
    IdentityKind,
    JwksCache,
    Principal,
    Request,
    ServerConfig,
)

logger = logging.getLogger(__name__)

# Catalog entry the rows of this server are recorded under: the id of the entry the
# core declares for this server (profile `knowledge-map`). The kit's audit-per-write
# check compares the operation rows against exactly that id.
CATALOG_ID = "knowledge-map"
AUDIT_FORMAT = "papaia.audit/1"
# Operations recorded by the chain: any message on the MCP path, and any
# request of the REST API.
MCP_OPERATION = "mcp_session"
REST_OPERATION = "rest_api"

# Logger that carries the papaia.audit/1 rows of refused requests, one JSON
# document per line. The rows are records, not diagnostics: the logger has its
# own level and its own handler and does not pass rows on to the root logger,
# so `LOG_LEVEL` cannot switch them off.
AUDIT_LOGGER = "papaia_knowledge_map.audit"
_audit_logger = logging.getLogger(AUDIT_LOGGER)
_audit_write_lock = threading.Lock()


def _write_audit_line(line: str) -> None:
    # The stream is looked up per row, so a replaced standard error is followed.
    with _audit_write_lock:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()


class _AuditHandler(logging.Handler):
    """Writes each row as one plain line to standard error."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            _write_audit_line(record.getMessage())
        except Exception:  # noqa: BLE001 - a logging handler reports, never raises
            self.handleError(record)


def configure_audit_logger() -> logging.Logger:
    """Give the audit logger its own level and handler; safe to call again."""
    _audit_logger.setLevel(logging.INFO)
    _audit_logger.propagate = False
    if not any(isinstance(handler, _AuditHandler) for handler in _audit_logger.handlers):
        _audit_logger.addHandler(_AuditHandler(level=logging.INFO))
    return _audit_logger


configure_audit_logger()

# The JWKS fetch runs under the key cache lock, so it must give up quickly.
JWKS_TIMEOUT_SECONDS = 5.0
_EMPTY_ALLOWLIST = AzpAllowList(MappingProxyType({}))
_PERSONS_ONLY = frozenset({IdentityKind.PERSON})


def log_audit_row(row: Mapping[str, Any]) -> None:
    """Audit sink: one JSON line per row. Rows never carry a token.

    A row is written whatever the logging configuration says. Should the
    audit logger have been silenced from outside (level raised, logger or
    logging disabled), the row goes to standard error directly.
    """
    line = json.dumps(dict(row), sort_keys=True, separators=(",", ":"))
    if _audit_logger.isEnabledFor(logging.INFO):
        _audit_logger.info("%s", line)
    else:
        _write_audit_line(line)


def operation_row(
    principal: Principal, *, operation: str, effect: str, now: float | None = None
) -> dict[str, Any]:
    """The server's own `papaia.audit/1` row of one allowed operation call: who called
    (from the verified token, never the token), which operation of which catalog entry,
    with which effect, under the request's correlation id. The writer is the server's
    audience, as in the rows the check chain writes."""
    moment = datetime.fromtimestamp(time.time() if now is None else now, UTC)
    return {
        "format": AUDIT_FORMAT,
        "time": moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z",
        "writer": principal.audience,
        "result": "allowed",
        "event": "operation",
        **principal.audit_fields(),
        "catalog_id": CATALOG_ID,
        "operation": operation,
        "effect": effect,
    }


class AllowListSource:
    """The ``azp-allowlist.json`` file, read again whenever it changes.

    A missing, unreadable or invalid file yields an empty allow list, so the
    chain refuses every token (fail closed) until a valid file is in place.
    """

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._stamp: tuple[int, int, int] | None = None
        self._current = _EMPTY_ALLOWLIST
        self._error: str | None = "not loaded"

    @property
    def error(self) -> str | None:
        """Why the current list is empty by fault, or None when the file is valid."""
        return self._error

    def current(self) -> AzpAllowList:
        with self._lock:
            try:
                stat = os.stat(self._path)
            except OSError as exc:
                self._set_failed(None, f"cannot read {self._path}: {exc.__class__.__name__}")
                return self._current
            stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if stamp != self._stamp:
                try:
                    self._current = AzpAllowList.from_file(self._path)
                except (OSError, ValueError) as exc:
                    self._set_failed(stamp, f"invalid allow list {self._path}: {exc}")
                else:
                    self._stamp = stamp
                    self._error = None
                    logger.info("Loaded azp allow list %s", self._path)
            return self._current

    def _set_failed(self, stamp: tuple[int, int, int] | None, error: str) -> None:
        if error != self._error:
            logger.error("Refusing every token: %s", error)
        self._stamp = stamp
        self._current = _EMPTY_ALLOWLIST
        self._error = error


class JwksFetcher:
    """Fetches the issuer's JWKS through OIDC discovery, with a short timeout.

    The discovery document must name exactly the configured issuer; otherwise
    no keys are loaded and every token is refused.
    """

    def __init__(
        self,
        issuer: str,
        *,
        timeout: float = JWKS_TIMEOUT_SECONDS,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._issuer = issuer
        self._timeout = timeout
        self._transport = transport

    def __call__(self) -> object:
        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            response = client.get(f"{self._issuer.rstrip('/')}/.well-known/openid-configuration")
            response.raise_for_status()
            discovery = response.json()
            if not isinstance(discovery, dict) or discovery.get("issuer") != self._issuer:
                logger.error("OIDC discovery does not name the configured issuer")
                raise ValueError("discovery issuer mismatch")
            jwks_uri = discovery.get("jwks_uri")
            if not isinstance(jwks_uri, str) or not jwks_uri.startswith("https://"):
                raise ValueError("discovery has no https jwks_uri")
            response = client.get(jwks_uri)
            response.raise_for_status()
            return response.json()


class ServerAuthz:
    """The check chain of this server, rebuilt whenever the allow list changes.

    All settings are validated here, so a misconfigured server does not start.
    A valid allow list that the kit refuses for this server (a chain holder
    released without its upstream origin) fails closed like an invalid file.
    """

    def __init__(
        self,
        *,
        audience: str,
        issuer: str,
        trust: str,
        upstream_origins: Mapping[str, Iterable[str]],
        allowlist: AllowListSource,
        jwks: Callable[[], object],
        audit: AuditSink,
        jwks_max_age_seconds: float = 300.0,
    ) -> None:
        self._settings: dict[str, Any] = {
            "audience": audience,
            "issuer": issuer,
            "trust": trust,
            # The audit writer of this server is named after its audience.
            "writer": audience,
            "upstream_origins": {
                holder: list(origins) for holder, origins in upstream_origins.items()
            },
        }
        # Validates audience, issuer, trust, writer and upstream origins.
        ServerConfig(allowlist=_EMPTY_ALLOWLIST, **self._settings)
        self._allowlist = allowlist
        self._audit = audit
        self._keys = JwksCache(jwks, max_age_seconds=jwks_max_age_seconds, clock=time.monotonic)
        self._lock = threading.Lock()
        self._chain_for: AzpAllowList | None = None
        self._chain: CheckChain | None = None
        self._config_error: str | None = None

    @property
    def allowlist_error(self) -> str | None:
        """Why every token is refused by configuration, or None."""
        return self._allowlist.error or self._config_error

    def check(
        self,
        token: str,
        *,
        operation: str,
        correlation_id: str | None,
        origin_header: str | None,
    ) -> Principal:
        """Run the chain for one request; raises ``AuthzDenied`` on refusal."""
        request = Request(
            catalog_id=CATALOG_ID,
            operation=operation,
            effect=Effect.READ,
            identity_kinds=_PERSONS_ONLY,
            correlation_id=correlation_id,
            origin_header=origin_header,
            # What a person may see is decided per map entry from the flat
            # `roles` claim (rbac.py); the routes need no module role.
            no_role_required=True,
            roles=frozenset(),
        )
        return self._current_chain().check(token, request)

    def _current_chain(self) -> CheckChain:
        allowlist = self._allowlist.current()
        with self._lock:
            if self._chain is None or allowlist is not self._chain_for:
                self._chain = self._build_chain(allowlist)
                self._chain_for = allowlist
            return self._chain

    def _build_chain(self, allowlist: AzpAllowList) -> CheckChain:
        try:
            config = ServerConfig(allowlist=allowlist, **self._settings)
            self._config_error = None
        except ValueError as exc:
            self._config_error = str(exc)
            logger.error("Refusing every token: %s", exc)
            config = ServerConfig(allowlist=_EMPTY_ALLOWLIST, **self._settings)
        # The signed revocation list loader is not part of the kit yet; until
        # it is, step 5 of the chain is disabled (revocations=None).
        return CheckChain(config, self._keys, audit=self._audit, revocations=None)
