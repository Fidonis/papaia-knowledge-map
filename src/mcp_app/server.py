"""FastMCP server assembly: map store + routing engine + ASGI auth middleware."""

from __future__ import annotations

import logging

from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from auth.oidc import OIDCValidator
from config import Settings
from mapstore.loader import MapStore
from routing.embedder import build_embedder
from routing.engine import RoutingEngine
from service import MapService
from telemetry import Telemetry

from .http_api import admin_routes, rest_routes
from .middleware import OIDCAuthMiddleware
from .tools import register_tools

logger = logging.getLogger(__name__)


def create_service(settings: Settings, store: MapStore) -> MapService:
    embedder = build_embedder(
        settings.embedding_api_url,
        settings.embedding_api_key,
        settings.embedding_model,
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


def create_app(settings: Settings) -> Starlette:
    """Build the ASGI app: MCP routes + auth middleware + /health."""
    validator = OIDCValidator(
        issuer_url=settings.oidc_issuer_url,
        audience=settings.oidc_audiences,
        allowed_azp=settings.oidc_allowed_azp,
        jwks_cache_ttl=settings.oidc_jwks_cache_ttl,
        roles_claim=settings.oidc_roles_claim,
    )
    store = MapStore(settings.map_dir)
    service = create_service(settings, store)
    mcp = create_mcp(service)

    app: Starlette = mcp.http_app(path=settings.mcp_path, transport="streamable-http")
    app.add_route("/health", _health, methods=["GET"])
    for route in [*rest_routes(service), *admin_routes(service)]:
        app.router.routes.append(route)
    app.add_middleware(OIDCAuthMiddleware, validator=validator)
    return app
