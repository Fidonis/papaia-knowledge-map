"""Runtime configuration, read once from the environment.

Every knob is an environment variable so the server runs identically as a
papAIa core-profile container, a standalone container, or a local process.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from types import MappingProxyType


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


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    return float(raw) if raw is not None else default


DEFAULT_CATALOG_FILE = "/run/papaia/platform/services.json"
MAX_PATH_LEN = 4096


@dataclass(frozen=True)
class Settings:
    # --- OIDC resource server ---
    # Exact issuer of the tokens (https); the discovery document must name it.
    oidc_issuer_url: str
    # The one audience of this server. A token must carry exactly this `aud`;
    # other modules reach the map through a token exchange to it.
    oidc_audience: str
    # Seconds after which the issuer's keys are fetched again.
    oidc_jwks_cache_ttl: int = 300

    # --- Check chain ---
    # azp allow list, generated from the released pairings and mounted
    # read-only. Missing, empty or invalid: every token is refused.
    authz_allowlist_file: str = "/run/papaia/security/azp-allowlist.json"
    # `addon`, or `platform` for a server the chat client may call with a
    # token that carries several audiences.
    authz_trust: str = "addon"
    # Chain holder -> its one allowed origin, as published in the catalog.
    authz_upstream_origins: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    # --- Map input ---
    map_dir: str = "/map"
    # The platform catalog, mounted read-only by the core. Its `mcp` entries
    # are the map's inventory of connected servers; absent means stand-alone
    # operation without the platform.
    catalog_file: str = DEFAULT_CATALOG_FILE

    # --- Routing ---
    # OpenAI-compatible embeddings endpoint (e.g. LiteLLM). When unset, the
    # engine ranks by a deterministic word matcher over the structured fields
    # of each source (see routing/words.py), so the server keeps working on
    # installations without an embedding model.
    embedding_api_url: str | None = None
    embedding_api_key: str | None = None
    embedding_model: str = "nomic-embed-text"
    # Which ranking runs: `auto` (embedding when an endpoint is configured,
    # else the word matcher), `lexical` (the word matcher always; the endpoint,
    # if any, is never called) or `embedding` (requires an endpoint).
    ranking: str = "auto"

    @property
    def effective_ranking(self) -> str:
        """What actually ranks: "embedding" or "lexical" (the word matcher)."""
        return "embedding" if self.embedding_api_url and self.ranking != "lexical" else "lexical"
    # Below this absolute relevance the server abstains instead of ranking:
    # a confidently wrong route is worse than an honest "no source matches".
    abstention_threshold: float = 0.25
    # Floor for requests ranked by the word matcher alone: no embedding
    # endpoint is configured, or the endpoint failed for this request. Without
    # an endpoint this is the only floor that applies (it used to be
    # `abstention_threshold`, which no longer applies there). The score is the share of the
    # need's rarity-weighted words a source accounts for, not a cosine, so a
    # value calibrated against embeddings would be meaningless here.
    lexical_abstention_threshold: float = 0.3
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


RANKINGS = ("auto", "lexical", "embedding")


class ConfigError(Exception):
    """A required environment variable is missing or malformed."""


JWKS_CACHE_TTL_RANGE = (30, 3600)
MAX_UPSTREAM_ORIGINS_LEN = 4096


def _catalog_file(raw: str | None) -> str:
    """An absolute path of printable characters; the default when unset."""
    if raw is None or raw == "":
        return DEFAULT_CATALOG_FILE
    if len(raw) > MAX_PATH_LEN or not raw.startswith("/") or not raw.isprintable():
        raise ConfigError(
            f"KM_CATALOG_FILE must be an absolute path of at most {MAX_PATH_LEN} "
            "printable characters"
        )
    return raw


def _upstream_origins(raw: str | None) -> Mapping[str, tuple[str, ...]]:
    """AUTHZ_UPSTREAM_ORIGINS: a JSON object of chain holder -> list of
    origins. The names themselves are checked by the check chain at start."""
    if raw is None:
        return MappingProxyType({})
    if len(raw) > MAX_UPSTREAM_ORIGINS_LEN:
        raise ConfigError("AUTHZ_UPSTREAM_ORIGINS is too long")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ConfigError("AUTHZ_UPSTREAM_ORIGINS must be a JSON object") from exc
    if not isinstance(data, dict):
        raise ConfigError("AUTHZ_UPSTREAM_ORIGINS must be a JSON object")
    origins: dict[str, tuple[str, ...]] = {}
    for holder, names in data.items():
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ConfigError("AUTHZ_UPSTREAM_ORIGINS values must be lists of client names")
        origins[holder] = tuple(names)
    return MappingProxyType(origins)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    issuer = _env("OIDC_ISSUER_URL")
    audience = _env("OIDC_AUDIENCE")
    if not issuer or not audience:
        raise ConfigError("OIDC_ISSUER_URL and OIDC_AUDIENCE are required")
    if not issuer.startswith("https://"):
        raise ConfigError("OIDC_ISSUER_URL must be the exact https issuer of the tokens")
    if "," in audience or any(char.isspace() for char in audience):
        raise ConfigError(
            "OIDC_AUDIENCE takes exactly one audience; other modules reach the "
            "map through a token exchange to it"
        )
    # Settings of earlier releases that would now be ignored silently: a
    # deployment relying on them must not start with weaker checks than it
    # expects.
    if _env("OIDC_ALLOWED_AZP") is not None:
        raise ConfigError(
            "OIDC_ALLOWED_AZP is no longer read; released clients come from the "
            "allow list file (AUTHZ_ALLOWLIST_FILE)"
        )
    if (_env("OIDC_ROLES_CLAIM", "roles") or "roles") != "roles":
        raise ConfigError("OIDC_ROLES_CLAIM is no longer read; roles come from the claim `roles`")
    trust = (_env("AUTHZ_TRUST", "addon") or "addon").lower()
    if trust not in ("addon", "platform"):
        raise ConfigError("AUTHZ_TRUST must be addon or platform")
    try:
        jwks_cache_ttl = _env_int("OIDC_JWKS_CACHE_TTL", 300, minimum=JWKS_CACHE_TTL_RANGE[0])
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if jwks_cache_ttl > JWKS_CACHE_TTL_RANGE[1]:
        raise ConfigError(f"OIDC_JWKS_CACHE_TTL must be <= {JWKS_CACHE_TTL_RANGE[1]}")
    learning_mode = (_env("KM_LEARNING_MODE", "aggregate") or "aggregate").lower()
    if learning_mode not in ("off", "aggregate", "full"):
        raise ConfigError("KM_LEARNING_MODE must be one of off, aggregate, full")
    ranking = (_env("KM_RANKING", "auto") or "auto").lower()
    if ranking not in RANKINGS:
        raise ConfigError(f"KM_RANKING must be one of {', '.join(RANKINGS)}")
    if ranking == "embedding" and not _env("KM_EMBEDDING_API_URL"):
        raise ConfigError("KM_RANKING=embedding requires KM_EMBEDDING_API_URL")
    return Settings(
        # Taken verbatim: the issuer must equal the `iss` claim exactly.
        oidc_issuer_url=issuer,
        oidc_audience=audience,
        oidc_jwks_cache_ttl=jwks_cache_ttl,
        authz_allowlist_file=_env("AUTHZ_ALLOWLIST_FILE", "/run/papaia/security/azp-allowlist.json")
        or "/run/papaia/security/azp-allowlist.json",
        authz_trust=trust,
        authz_upstream_origins=_upstream_origins(_env("AUTHZ_UPSTREAM_ORIGINS")),
        map_dir=_env("KM_MAP_DIR", "/map") or "/map",
        catalog_file=_catalog_file(_env("KM_CATALOG_FILE")),
        embedding_api_url=_env("KM_EMBEDDING_API_URL"),
        embedding_api_key=_env("KM_EMBEDDING_API_KEY"),
        embedding_model=_env("KM_EMBEDDING_MODEL", "nomic-embed-text") or "nomic-embed-text",
        ranking=ranking,
        abstention_threshold=_env_float("KM_ABSTENTION_THRESHOLD", 0.25),
        lexical_abstention_threshold=_env_float("KM_LEXICAL_ABSTENTION_THRESHOLD", 0.3),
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
