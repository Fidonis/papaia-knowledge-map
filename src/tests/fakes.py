"""A local OIDC issuer for tests: RSA keypair, JWKS, and token minting.

Everything runs in-process through httpx.MockTransport - no identity
provider, no network, and the private key never leaves the test run.
Tokens look like access tokens of the platform realm: ``typ: Bearer``, a
session id and the sign-in time ``auth_time`` for persons, ``azp`` of the
calling client and the flat ``roles`` claim.
"""
from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

ISSUER = "https://idp.test/realms/papaia"
AUDIENCE = "mcp-knowledge-map"
# Clients of the naming register used by the tests.
CHAT = "librechat"
STUDIO = "papaia-studio-gateway"
ASSIST = "assist-gate"
# A service account (client credentials, no session id).
SERVICE = "svc-flow-runner"
# A client with an audience mapper on the server's audience that no pairing
# releases (PLT-18-A1).
FOREIGN = "papaia-kit-testclient"


class FakeIssuer:
    def __init__(self, kid: str = "test-key-1") -> None:
        self.kid = kid
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.private_pem = self._key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        self.discovery_calls = 0
        self.jwks_calls = 0
        # Extra keys served by the JWKS endpoint, e.g. after a rotation.
        self.extra_jwks: list[dict[str, Any]] = []
        # Issuer named by the discovery document.
        self.discovery_issuer = ISSUER
        self.fail_jwks = False

    def public_jwk(
        self,
        kid: str | None = None,
        alg: str | None = "RS256",
        use: str | None = "sig",
    ) -> dict[str, Any]:
        jwk: dict[str, Any] = dict(RSAAlgorithm.to_jwk(self._key.public_key(), as_dict=True))
        jwk["kid"] = kid or self.kid
        if use is not None:
            jwk["use"] = use
        if alg is not None:
            jwk["alg"] = alg
        return jwk

    def jwks(self) -> dict[str, Any]:
        return {"keys": [self.public_jwk(), *self.extra_jwks]}

    def token(
        self,
        *,
        sub: str = "anna-0001",
        audience: str | list[str] = AUDIENCE,
        issuer: str = ISSUER,
        azp: str = CHAT,
        roles: list[str] | None = None,
        expires_in: int = 300,
        issued_at: int | None = None,
        auth_time: int | None = None,
        session: bool = True,
        kid: str | None = None,
        include_kid: bool = True,
        algorithm: str = "RS256",
        key: Any = None,
        omit: Iterable[str] = (),
        extra: dict[str, Any] | None = None,
    ) -> str:
        """Mint a token.

        ``omit`` drops any claim by name, ``extra`` overrides or adds claims
        verbatim, ``session=False`` leaves out the session id and ``auth_time``
        (service account), ``auth_time`` sets the sign-in time of a person
        (default: the issue time), and ``include_kid=False`` leaves the ``kid`` out of the header.
        """
        now = int(time.time()) if issued_at is None else issued_at
        claims: dict[str, Any] = {
            "sub": sub,
            "aud": audience,
            "iss": issuer,
            "azp": azp,
            "typ": "Bearer",
            "iat": now,
            "exp": now + expires_in,
            "roles": roles if roles is not None else ["user"],
        }
        if session:
            claims["sid"] = "session-0001"
            claims["auth_time"] = now if auth_time is None else auth_time
        claims.update(extra or {})
        for name in omit:
            claims.pop(name, None)

        signing_key: Any
        if algorithm == "none":
            signing_key = None
        else:
            signing_key = key if key is not None else self.private_pem
        return jwt.encode(
            claims,
            signing_key,
            algorithm=algorithm,
            headers={"kid": kid or self.kid} if include_kid else {},
        )

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/.well-known/openid-configuration"):
                self.discovery_calls += 1
                return httpx.Response(
                    200,
                    json={
                        "issuer": self.discovery_issuer,
                        "jwks_uri": f"{ISSUER}/protocol/openid-connect/certs",
                    },
                )
            if path.endswith("/certs"):
                self.jwks_calls += 1
                if self.fail_jwks:
                    return httpx.Response(503)
                return httpx.Response(200, json=self.jwks())
            return httpx.Response(404, json={"error": "not found"})

        return httpx.MockTransport(handler)
