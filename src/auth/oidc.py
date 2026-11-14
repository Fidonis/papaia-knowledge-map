"""OIDC bearer-token validator backed by JWKS and OIDC discovery.

Deliberately minimal: validate signature, issuer, audience, expiry and token
type, then extract realm roles. The map server never writes anywhere on behalf
of the caller, so no downstream token is derived — the roles alone drive the
deterministic trimming of map entries.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from typing import Any

import httpx
from jose import jwt
from jose.exceptions import ExpiredSignatureError, JWTError

from .models import Caller

logger = logging.getLogger(__name__)

# Asymmetric signing algorithms accepted from OIDC providers. Symmetric (HS*)
# and 'none' are excluded to prevent algorithm-confusion attacks: an attacker
# controlling only the token cannot mint an HS-signed token using the JWKS
# public key as the HMAC secret.
_ALLOWED_ALGS = frozenset({"RS256", "RS384", "RS512", "ES256", "ES384", "ES512"})

# Keycloak stamps access tokens with "Bearer"; ID tokens carry "ID" and must
# not be usable here, since they are issued to the client rather than to this
# resource server. A missing `typ` is tolerated for providers that omit it.
_ALLOWED_TOKEN_TYPES = frozenset({"Bearer", "bearer"})

# Minimum seconds between forced JWKS refetches. An unknown kid triggers a
# forced refresh (key rotation), but unauthenticated garbage kids must not
# become a remote-fetch amplifier against the issuer: rotations are rare, so
# one forced refetch per interval is plenty.
_FORCE_REFRESH_MIN_INTERVAL = 30.0


class InvalidTokenError(Exception):
    """Raised when a token cannot be validated."""


class OIDCValidator:
    """Validates OIDC access tokens against a remote JWKS endpoint."""

    def __init__(
        self,
        *,
        issuer_url: str,
        audience: str | Sequence[str],
        jwks_cache_ttl: int = 3600,
        roles_claim: str = "roles",
        allowed_azp: Sequence[str] = (),
    ) -> None:
        self._issuer = issuer_url.rstrip("/")
        self._audiences = frozenset([audience] if isinstance(audience, str) else audience)
        if not self._audiences:
            raise ValueError("at least one accepted audience is required")
        self._allowed_azp = frozenset(allowed_azp)
        self._jwks_cache_ttl = jwks_cache_ttl
        self._roles_claim = roles_claim
        self._jwks: dict[str, Any] | None = None
        self._jwks_uri: str | None = None
        self._jwks_fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def validate(self, token: str) -> Caller:
        jwks = await self._get_jwks()
        try:
            header = jwt.get_unverified_header(token)
        except JWTError as exc:
            raise InvalidTokenError(f"undecodable token header: {exc}") from exc

        alg = header.get("alg")
        if alg not in _ALLOWED_ALGS:
            raise InvalidTokenError(f"disallowed signing algorithm: {alg}")
        kid = header.get("kid")
        if not kid:
            # Without a kid there is no deterministic key choice — a kid-less
            # token must never match a kid-less JWKS entry via None == None.
            raise InvalidTokenError("token header carries no kid")

        key = self._key_for(jwks, kid, alg)
        if key is None:
            # A rotated signing key is the one legitimate reason for an
            # unknown kid; refetch once before rejecting.
            jwks = await self._get_jwks(force=True)
            key = self._key_for(jwks, kid, alg)
            if key is None:
                raise InvalidTokenError("no JWKS key matches the token kid")

        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[alg],
                issuer=self._issuer,
                # python-jose only validates exp when the claim is present; a
                # signed token WITHOUT it would never expire. The audience is
                # checked below against the accepted SET (python-jose takes a
                # single audience only, and its require_aud would silently
                # re-enable its own single-audience check). A token without
                # any aud yields an empty set there and is rejected.
                options={"require_exp": True, "verify_aud": False},
            )
        except ExpiredSignatureError as exc:
            raise InvalidTokenError("token expired") from exc
        except JWTError as exc:
            raise InvalidTokenError(str(exc)) from exc

        aud = claims.get("aud")
        token_audiences = {aud} if isinstance(aud, str) else set(aud or [])
        if not token_audiences & self._audiences:
            raise InvalidTokenError("token audience is not accepted by this server")
        if self._allowed_azp and claims.get("azp") not in self._allowed_azp:
            raise InvalidTokenError("token was issued to a client that is not allowed here")

        typ = claims.get("typ")
        if typ is not None and typ not in _ALLOWED_TOKEN_TYPES:
            raise InvalidTokenError(f"token type {typ!r} is not a bearer access token")

        return Caller(
            sub=str(claims.get("sub", "")),
            preferred_username=claims.get("preferred_username"),
            roles=frozenset(self._extract_roles(claims)),
        )

    def _extract_roles(self, claims: dict[str, Any]) -> set[str]:
        """Realm roles, read from the configured flat claim with a
        `realm_access.roles` fallback for realms without a flattening mapper."""
        raw = claims.get(self._roles_claim)
        if isinstance(raw, list):
            return {str(r) for r in raw}
        realm_access = claims.get("realm_access")
        if isinstance(realm_access, dict) and isinstance(realm_access.get("roles"), list):
            return {str(r) for r in realm_access["roles"]}
        return set()

    @staticmethod
    def _key_for(jwks: dict[str, Any], kid: str, alg: str) -> dict[str, Any] | None:
        """The key matching kid — but only a signature key whose declared alg
        (if any) matches the token's. Keycloak JWKS documents also carry
        encryption keys; those must never verify a signature."""
        for key in jwks.get("keys", []):
            if key.get("kid") != kid:
                continue
            if key.get("use", "sig") != "sig":
                continue
            if key.get("alg") not in (None, alg):
                continue
            return key
        return None

    async def _get_jwks(self, *, force: bool = False) -> dict[str, Any]:
        async with self._lock:
            age = time.monotonic() - self._jwks_fetched_at
            if self._jwks is not None:
                if not force and age < self._jwks_cache_ttl:
                    return self._jwks
                if force and age < _FORCE_REFRESH_MIN_INTERVAL:
                    return self._jwks
            try:
                # The jwks_uri itself is stable for an issuer; discover it
                # once and reuse it instead of refetching the discovery
                # document on every refresh.
                if self._jwks_uri is None:
                    self._jwks_uri = await self._discover_jwks_uri()
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.get(self._jwks_uri)
                    response.raise_for_status()
                    self._jwks = response.json()
            except httpx.HTTPError as exc:
                # A restarting issuer right after the cache TTL must not turn
                # into a 500 for every caller: signing keys rotate rarely, so
                # the cached set stays valid. Back off before the next
                # attempt instead of hammering the issuer per request.
                if self._jwks is not None:
                    logger.warning(
                        "JWKS refresh failed (%s); serving the cached key set", exc
                    )
                    self._jwks_fetched_at = time.monotonic() - max(
                        self._jwks_cache_ttl - _FORCE_REFRESH_MIN_INTERVAL, 0.0
                    )
                    return self._jwks
                raise
            self._jwks_fetched_at = time.monotonic()
            return self._jwks

    async def _discover_jwks_uri(self) -> str:
        discovery = f"{self._issuer}/.well-known/openid-configuration"
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(discovery)
            response.raise_for_status()
            jwks_uri = response.json().get("jwks_uri")
        if not jwks_uri:
            raise InvalidTokenError("OIDC discovery document carries no jwks_uri")
        return str(jwks_uri)
