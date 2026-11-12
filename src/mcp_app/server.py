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
from telemetry import Telemetry

from .middleware import OIDCAuthMiddleware
from .tools import register_tools

logger = logging.getLogger(__name__)


def create_mcp(settings: Settings, store: MapStore) -> FastMCP:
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
    telemetry = Telemetry(settings.telemetry_dir)
    mcp: FastMCP = FastMCP(
        name="papaia-knowledge-map",
        instructions=(
            "Knowledge-source directory of this installation. Before "
            "answering from company systems, call find_knowledge_source with "
            "a distilled description of the missing information; it returns "
            "WHERE the knowledge lives and which tools reach it. The map "
            "answers with references, never with content. Results are "
            "trimmed to your account's roles. Honour abstention responses: "
            "they mean the information is not available in the mapped "
            "sources, and saying so beats guessing."
        ),
    )
    register_tools(mcp, settings, store, engine, telemetry)
    return mcp


async def _health(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def create_app(settings: Settings) -> Starlette:
    """Build the ASGI app: MCP routes + auth middleware + /health."""
    validator = OIDCValidator(
        issuer_url=settings.oidc_issuer_url,
        audience=settings.oidc_audience,
        jwks_cache_ttl=settings.oidc_jwks_cache_ttl,
        roles_claim=settings.oidc_roles_claim,
    )
    store = MapStore(settings.map_dir)
    mcp = create_mcp(settings, store)

    app: Starlette = mcp.http_app(path=settings.mcp_path, transport="streamable-http")
    app.add_route("/health", _health, methods=["GET"])
    app.add_middleware(OIDCAuthMiddleware, validator=validator)
    return app
