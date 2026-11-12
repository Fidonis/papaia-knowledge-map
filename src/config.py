"""Runtime configuration, read once from the environment.

Every knob is an environment variable so the server runs identically as a
papAIa core-profile container, a standalone container, or a local process.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is not None and value.strip() != "":
        return value.strip()
    return default


def _env_int(name: str, default: int, minimum: int | None = None) -> int:
    raw = _env(name)
    if raw is None:
        return default
    value = int(raw)
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    return float(raw) if raw is not None else default


@dataclass(frozen=True)
class Settings:
    # --- OIDC resource server ---
    oidc_issuer_url: str
    oidc_audience: str
    oidc_jwks_cache_ttl: int = 3600
    oidc_roles_claim: str = "roles"

    # --- Map input ---
    map_dir: str = "/map"

    # --- Routing ---
    # OpenAI-compatible embeddings endpoint (e.g. LiteLLM). When unset, the
    # engine falls back to a deterministic lexical scorer, so the server keeps
    # working on installations without an embedding model.
    embedding_api_url: str | None = None
    embedding_api_key: str | None = None
    embedding_model: str = "nomic-embed-text"
    # Below this absolute relevance the server abstains instead of ranking:
    # a confidently wrong route is worse than an honest "no source matches".
    abstention_threshold: float = 0.25
    # Separate floor for requests ranked by the lexical fallback: its score
    # space is not the dense embedder's, so a threshold calibrated against
    # embeddings would abstain on nearly everything during an outage.
    lexical_abstention_threshold: float = 0.2
    # Two top candidates closer than this margin are reported as ambiguous
    # rather than silently resolved — genuine ambiguity is the caller's call.
    ambiguity_margin: float = 0.05
    default_k: int = 4
    max_k: int = 8

    # --- Telemetry ---
    telemetry_dir: str | None = None

    # --- HTTP ---
    mcp_host: str = "0.0.0.0"  # noqa: S104 — container-internal bind, published ports are the operator's call
    mcp_port: int = 8200
    mcp_path: str = "/mcp"
    log_level: str = "INFO"

    extra: dict = field(default_factory=dict)


class ConfigError(Exception):
    """A required environment variable is missing or malformed."""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    issuer = _env("OIDC_ISSUER_URL")
    audience = _env("OIDC_AUDIENCE")
    if not issuer or not audience:
        raise ConfigError("OIDC_ISSUER_URL and OIDC_AUDIENCE are required")
    return Settings(
        oidc_issuer_url=issuer.rstrip("/"),
        oidc_audience=audience,
        oidc_jwks_cache_ttl=_env_int("OIDC_JWKS_CACHE_TTL", 3600, minimum=1),
        oidc_roles_claim=_env("OIDC_ROLES_CLAIM", "roles") or "roles",
        map_dir=_env("KM_MAP_DIR", "/map") or "/map",
        embedding_api_url=_env("KM_EMBEDDING_API_URL"),
        embedding_api_key=_env("KM_EMBEDDING_API_KEY"),
        embedding_model=_env("KM_EMBEDDING_MODEL", "nomic-embed-text") or "nomic-embed-text",
        abstention_threshold=_env_float("KM_ABSTENTION_THRESHOLD", 0.25),
        lexical_abstention_threshold=_env_float("KM_LEXICAL_ABSTENTION_THRESHOLD", 0.2),
        ambiguity_margin=_env_float("KM_AMBIGUITY_MARGIN", 0.05),
        default_k=_env_int("KM_DEFAULT_K", 4, minimum=1),
        max_k=_env_int("KM_MAX_K", 8, minimum=1),
        telemetry_dir=_env("KM_TELEMETRY_DIR"),
        mcp_host=_env("MCP_HOST", "0.0.0.0") or "0.0.0.0",  # noqa: S104
        mcp_port=_env_int("MCP_PORT", 8200, minimum=1),
        mcp_path=_env("MCP_PATH", "/mcp") or "/mcp",
        log_level=_env("LOG_LEVEL", "INFO") or "INFO",
    )
