"""FastMCP server assembly: map store + routing engine + ASGI auth middleware."""

from __future__ import annotations

import logging
from collections.abc import Callable

from fastmcp import FastMCP
from papaia_kit.catalog import ServicesReader
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from auth.authz import AllowListSource, JwksFetcher, ServerAuthz, log_audit_row
from config import ConfigError, Settings
from mapstore.loader import MapError, MapStore
from routing.embedder import build_embedder
from routing.engine import RoutingEngine
from service import MapService
from telemetry import Telemetry

from .guard import StandardOperationGuard
from .http_api import admin_routes, rest_routes
from .middleware import AuthzMiddleware
from .tools import register_tools

logger = logging.getLogger(__name__)


def create_service(settings: Settings, store: MapStore) -> MapService:
    if settings.ranking == "embedding" and not settings.embedding_api_url:
        raise ConfigError("KM_RANKING=embedding requires KM_EMBEDDING_API_URL")
    # `lexical`: no embedder at all, so no request ever reaches the endpoint
    # (routing, agents, the draft check of the entry editor all rank through
    # the engine).
    embedder = (
        None
        if settings.ranking == "lexical"
        else build_embedder(
            settings.embedding_api_url,
            settings.embedding_api_key,
            settings.embedding_model,
        )
    )
    engine = RoutingEngine(
        store,
        embedder,
        abstention_threshold=settings.abstention_threshold,
        ambiguity_margin=settings.ambiguity_margin,
        lexical_abstention_threshold=settings.lexical_abstention_threshold,
    )
    telemetry = Telemetry(
        settings.telemetry_dir,
        retention_days=settings.telemetry_retention_days,
        learning_mode=settings.learning_mode,
    )
    return MapService(settings, store, engine, telemetry)


def create_mcp(service: MapService) -> FastMCP:
    mcp: FastMCP = FastMCP(
        name="papaia-knowledge-map",
        # Errors we did not raise as ToolError (a map that cannot be read names
        # its directory) stay in the log; the caller gets a neutral message.
        mask_error_details=True,
        instructions=(
            "Knowledge-source directory of this installation. Before "
            "answering from company systems, call find_knowledge_source with "
            "a distilled description of the missing information; it returns "
            "WHERE the knowledge lives and which tools reach it. The map "
            "answers with references, never with content. Results are "
            "trimmed to your account's roles. Honour abstention responses: "
            "with abstention_code no_match the information is not available "
            "in the connected systems, and saying so beats guessing. Report "
            "how a suggested source worked with report_outcome."
        ),
    )
    register_tools(mcp, service)
    return mcp


async def _health(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def build_authz(settings: Settings, *, jwks: Callable[[], object] | None = None) -> ServerAuthz:
    """The check chain of this server; raises ValueError on invalid settings.

    `jwks` replaces the key fetch through OIDC discovery of the issuer."""
    return ServerAuthz(
        audience=settings.oidc_audience,
        issuer=settings.oidc_issuer_url,
        trust=settings.authz_trust,
        upstream_origins=settings.authz_upstream_origins,
        allowlist=AllowListSource(settings.authz_allowlist_file),
        jwks=jwks or JwksFetcher(settings.oidc_issuer_url),
        audit=log_audit_row,
        jwks_max_age_seconds=settings.oidc_jwks_cache_ttl,
    )


def create_app(settings: Settings, *, authz: ServerAuthz | None = None) -> Starlette:
    """Build the ASGI app: MCP routes + check chain middleware + /health."""
    authz = authz or build_authz(settings)
    store = MapStore(
        settings.map_dir,
        catalog=ServicesReader(settings.catalog_file),
        self_audience=settings.oidc_audience,
    )
    service = create_service(settings, store)
    try:
        store.limits_state()  # logs one line when the configured catalog is unusable
    except MapError as exc:
        logger.warning("knowledge map not loaded at start: %s", exc)
    mcp = create_mcp(service)

    app: Starlette = mcp.http_app(path=settings.mcp_path, transport="streamable-http")
    app.add_route("/health", _health, methods=["GET"])
    for route in [*rest_routes(service), *admin_routes(service)]:
        app.router.routes.append(route)
    # Inner to outer: the guard of the standard operations' input runs behind the
    # check chain, so only a verified caller's request body is read.
    app.add_middleware(StandardOperationGuard, path=settings.mcp_path)
    app.add_middleware(AuthzMiddleware, authz=authz)
    return app
