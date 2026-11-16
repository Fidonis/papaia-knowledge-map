"""Runtime configuration, read once from the environment.

Every knob is an environment variable so the server runs identically as a
papAIa core-profile container, a standalone container, or a local process.
"""

from __future__ import annotations

import os
import re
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


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if raw is None:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


def _csv(raw: str | None) -> tuple[str, ...]:
    return tuple(part.strip() for part in (raw or "").split(",") if part.strip())


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    return float(raw) if raw is not None else default


@dataclass(frozen=True)
class Settings:
    # --- OIDC resource server ---
    oidc_issuer_url: str
    # Accepted audiences. More than one lets another resource server (a team
    # assistant) forward its users' tokens here when the operator wants that;
    # the recommended path is still a token exchange to this audience.
    oidc_audiences: tuple[str, ...]
    # Optional allowlist of the authorized party (azp): only tokens issued to
    # these clients are accepted. Empty = any client.
    oidc_allowed_azp: tuple[str, ...] = ()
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
    # Inventoried MCP servers that no source declares take part in routing as
    # "unverified" candidates. Off: they only turn an abstention into
    # `no_match_unmapped`, never into a route.
    route_undeclared: bool = True

    # --- Admin API (management UI) ---
    # Static bearer for /admin/api/*; unset disables the admin API entirely.
    admin_token: str | None = None
    goldset_path: str | None = None

    # --- Telemetry ---
    telemetry_dir: str | None = None
    # Raw routing records are personal data as soon as a need text derives
    # from a user question: kept this many days, 0 disables telemetry.
    telemetry_retention_days: int = 30
    # off       — no need or domain texts are kept (counts only)
    # aggregate — need and domain texts masked at write time, timestamps at
    #             day precision; they leave the server only aggregated (default)
    # full      — texts verbatim, full timestamps; for short, deliberate
    #             analysis periods under the installation's own processing record
    learning_mode: str = "aggregate"
    # Refinement guardrails: a candidate needs this many occurrences from
    # this many distinct role profiles before it becomes a suggestion.
    refine_min_occurrences: int = 5
    refine_min_profiles: int = 3
    refine_max_learned_examples: int = 10

    # --- HTTP ---
    mcp_host: str = "0.0.0.0"  # noqa: S104 — container-internal bind, published ports are the operator's call
    mcp_port: int = 8200
    mcp_path: str = "/mcp"
    log_level: str = "INFO"

    extra: dict = field(default_factory=dict)


_PLACEHOLDER_TOKEN = re.compile(
    r"CHANGE[_-]?ME|^GENERATE|PLACEHOLDER|REPLACE[_-]?ME|^YOUR[_-]|^<.*>$|EXAMPLE|^X+$",
    re.IGNORECASE,
)
MIN_ADMIN_TOKEN_LEN = 24


def admin_token_problem(token: str | None) -> str | None:
    """Why a configured admin token is unusable, or None if it is fine.

    The admin API exposes the unrestricted map; a short or copied-from-the-
    example token would make it guessable, so such values disable it."""
    if token is None or not token.strip():
        return "not set"
    token = token.strip()
    if len(token) < MIN_ADMIN_TOKEN_LEN:
        return f"shorter than {MIN_ADMIN_TOKEN_LEN} characters"
    if _PLACEHOLDER_TOKEN.search(token) or len(set(token)) < 6:
        return "looks like a placeholder"
    return None


class ConfigError(Exception):
    """A required environment variable is missing or malformed."""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    issuer = _env("OIDC_ISSUER_URL")
    audiences = _csv(_env("OIDC_AUDIENCE"))
    if not issuer or not audiences:
        raise ConfigError("OIDC_ISSUER_URL and OIDC_AUDIENCE are required")
    learning_mode = (_env("KM_LEARNING_MODE", "aggregate") or "aggregate").lower()
    if learning_mode not in ("off", "aggregate", "full"):
        raise ConfigError("KM_LEARNING_MODE must be one of off, aggregate, full")
    return Settings(
        oidc_issuer_url=issuer.rstrip("/"),
        oidc_audiences=audiences,
        oidc_allowed_azp=_csv(_env("OIDC_ALLOWED_AZP")),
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
        route_undeclared=_env_bool("KM_ROUTE_UNDECLARED", True),
        admin_token=_env("KM_ADMIN_TOKEN"),
        goldset_path=_env("KM_GOLDSET_PATH"),
        telemetry_dir=_env("KM_TELEMETRY_DIR"),
        telemetry_retention_days=_env_int("KM_TELEMETRY_RETENTION_DAYS", 30, minimum=0),
        learning_mode=learning_mode,
        refine_min_occurrences=_env_int("KM_REFINE_MIN_OCCURRENCES", 5, minimum=1),
        refine_min_profiles=_env_int("KM_REFINE_MIN_PROFILES", 3, minimum=1),
        refine_max_learned_examples=_env_int("KM_REFINE_MAX_LEARNED_EXAMPLES", 10, minimum=0),
        mcp_host=_env("MCP_HOST", "0.0.0.0") or "0.0.0.0",  # noqa: S104
        mcp_port=_env_int("MCP_PORT", 8200, minimum=1),
        mcp_path=_env("MCP_PATH", "/mcp") or "/mcp",
        log_level=_env("LOG_LEVEL", "INFO") or "INFO",
    )
