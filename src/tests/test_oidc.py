"""JWKS cache behaviour that must hold without any network: the forced
refresh (unknown kid) is rate-limited so unauthenticated garbage cannot turn
the validator into a remote-fetch amplifier against the issuer."""

from __future__ import annotations

import json as _json
import time
from datetime import UTC as _UTC
from datetime import datetime as _dt
from datetime import timedelta as _td

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa as _rsa
from jose import jwk as _jwk
from jose import jwt as _jose_jwt

from auth.oidc import InvalidTokenError, OIDCValidator


@pytest.fixture
def validator() -> OIDCValidator:
    return OIDCValidator(
        issuer_url="https://kc.example.test/realms/test",
        audience="mcp-knowledge-map",
    )


async def test_forced_refresh_is_rate_limited(validator, monkeypatch):
    async def _no_network(*_args, **_kwargs):
        raise AssertionError("a forced refresh inside the cooldown must not fetch")

    monkeypatch.setattr(validator, "_discover_jwks_uri", _no_network)
    validator._jwks = {"keys": []}
    validator._jwks_fetched_at = time.monotonic()
    assert await validator._get_jwks(force=True) == {"keys": []}


async def test_fresh_cache_is_served_without_fetching(validator, monkeypatch):
    async def _no_network(*_args, **_kwargs):
        raise AssertionError("a fresh cache must be served without fetching")

    monkeypatch.setattr(validator, "_discover_jwks_uri", _no_network)
    validator._jwks = {"keys": [{"kid": "k1"}]}
    validator._jwks_fetched_at = time.monotonic()
    assert await validator._get_jwks() == {"keys": [{"kid": "k1"}]}


async def test_failed_refresh_serves_the_cached_key_set(validator, monkeypatch):
    """A restarting issuer right after the cache TTL must not turn into a 500
    for every caller: the cached keys stay valid until a fetch succeeds."""
    import httpx

    async def _down(*_args, **_kwargs):
        raise httpx.ConnectError("issuer unreachable")

    monkeypatch.setattr(validator, "_discover_jwks_uri", _down)
    validator._jwks = {"keys": [{"kid": "k1"}]}
    validator._jwks_fetched_at = time.monotonic() - validator._jwks_cache_ttl - 1
    assert await validator._get_jwks() == {"keys": [{"kid": "k1"}]}


async def test_failed_refresh_without_a_cache_still_raises(validator, monkeypatch):
    import httpx

    async def _down(*_args, **_kwargs):
        raise httpx.ConnectError("issuer unreachable")

    monkeypatch.setattr(validator, "_discover_jwks_uri", _down)
    with pytest.raises(httpx.ConnectError):
        await validator._get_jwks()


# ---- full validate() suite against a real RSA key, no network ----

ISSUER = "https://kc.example.test/realms/test"
AUDIENCE = "mcp-knowledge-map"


@pytest.fixture(scope="module")
def keypair():
    key = _rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    jwk_dict = _jwk.construct(public_pem, algorithm="RS256").to_dict()
    jwk_dict.update({"kid": "k1", "use": "sig", "alg": "RS256"})
    return private_pem, {"keys": [jwk_dict]}


def _mint(private_pem: str, *, headers=None, **overrides) -> str:
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "exp": _dt.now(_UTC) + _td(minutes=5),
        "sub": "user-1",
        "typ": "Bearer",
        "roles": ["finance"],
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    if headers is None:
        headers = {"kid": "k1"}
    return _jose_jwt.encode(claims, private_pem, algorithm="RS256", headers=headers)


@pytest.fixture
def live_validator(keypair, monkeypatch):
    _, jwks = keypair
    v = OIDCValidator(issuer_url=ISSUER, audience=AUDIENCE)

    async def _jwks_only(*, force: bool = False):
        return _json.loads(_json.dumps(jwks))

    monkeypatch.setattr(v, "_get_jwks", _jwks_only)
    return v


async def test_valid_token_yields_the_caller(live_validator, keypair):
    private_pem, _ = keypair
    caller = await live_validator.validate(_mint(private_pem))
    assert caller.sub == "user-1"
    assert caller.roles == frozenset({"finance"})


async def test_token_without_aud_is_rejected(live_validator, keypair):
    """python-jose skips audience validation when aud is absent unless it is
    required — an aud-less realm token must not pass the audience boundary."""
    private_pem, _ = keypair
    with pytest.raises(InvalidTokenError):
        await live_validator.validate(_mint(private_pem, aud=None))


async def test_token_for_another_audience_is_rejected(live_validator, keypair):
    private_pem, _ = keypair
    with pytest.raises(InvalidTokenError):
        await live_validator.validate(_mint(private_pem, aud="other-client"))


async def test_token_without_exp_is_rejected(live_validator, keypair):
    private_pem, _ = keypair
    with pytest.raises(InvalidTokenError):
        await live_validator.validate(_mint(private_pem, exp=None))


async def test_expired_token_is_rejected(live_validator, keypair):
    private_pem, _ = keypair
    with pytest.raises(InvalidTokenError, match="expired"):
        await live_validator.validate(
            _mint(private_pem, exp=_dt.now(_UTC) - _td(minutes=5))
        )


async def test_id_token_type_is_rejected(live_validator, keypair):
    private_pem, _ = keypair
    with pytest.raises(InvalidTokenError, match="bearer access token"):
        await live_validator.validate(_mint(private_pem, typ="ID"))


async def test_token_without_kid_is_rejected(live_validator, keypair):
    private_pem, _ = keypair
    with pytest.raises(InvalidTokenError, match="no kid"):
        await live_validator.validate(_mint(private_pem, headers={}))


async def test_unknown_kid_is_rejected_after_one_refetch(live_validator, keypair):
    private_pem, _ = keypair
    with pytest.raises(InvalidTokenError, match="no JWKS key matches"):
        await live_validator.validate(_mint(private_pem, headers={"kid": "ghost"}))


async def test_encryption_keys_never_verify_signatures(keypair, monkeypatch):
    """Keycloak JWKS documents carry enc-use keys too; one must never be
    picked to verify a signature even when its kid matches."""
    private_pem, jwks = keypair
    enc_jwks = _json.loads(_json.dumps(jwks))
    enc_jwks["keys"][0]["use"] = "enc"
    v = OIDCValidator(issuer_url=ISSUER, audience=AUDIENCE)

    async def _jwks_only(*, force: bool = False):
        return enc_jwks

    monkeypatch.setattr(v, "_get_jwks", _jwks_only)
    with pytest.raises(InvalidTokenError, match="no JWKS key matches"):
        await v.validate(_mint(private_pem))


async def test_symmetric_algorithms_are_rejected(live_validator):
    hs_token = _jose_jwt.encode(
        {"iss": ISSUER, "aud": AUDIENCE, "sub": "u"},
        "shared-secret",
        algorithm="HS256",
        headers={"kid": "k1"},
    )
    with pytest.raises(InvalidTokenError, match="disallowed signing algorithm"):
        await live_validator.validate(hs_token)


# ---- several accepted audiences + authorized-party allowlist ----


def _validator_for(keypair, monkeypatch, **kwargs) -> OIDCValidator:
    _, jwks = keypair
    v = OIDCValidator(issuer_url=ISSUER, **kwargs)

    async def _jwks_only(*, force: bool = False):
        return _json.loads(_json.dumps(jwks))

    monkeypatch.setattr(v, "_get_jwks", _jwks_only)
    return v


async def test_any_accepted_audience_passes(keypair, monkeypatch):
    """A team assistant's token is accepted when the operator lists its
    audience — the roles stay those of the user."""
    private_pem, _ = keypair
    v = _validator_for(keypair, monkeypatch, audience=[AUDIENCE, "team-assistant"])
    caller = await v.validate(_mint(private_pem, aud=["team-assistant", "account"]))
    assert caller.roles == frozenset({"finance"})


async def test_unlisted_audience_is_rejected_with_several_accepted(keypair, monkeypatch):
    private_pem, _ = keypair
    v = _validator_for(keypair, monkeypatch, audience=[AUDIENCE, "team-assistant"])
    with pytest.raises(InvalidTokenError, match="audience"):
        await v.validate(_mint(private_pem, aud="some-other-api"))


async def test_missing_aud_is_rejected_with_several_accepted(keypair, monkeypatch):
    private_pem, _ = keypair
    v = _validator_for(keypair, monkeypatch, audience=[AUDIENCE, "team-assistant"])
    with pytest.raises(InvalidTokenError, match="audience"):
        await v.validate(_mint(private_pem, aud=None))


async def test_azp_allowlist_rejects_other_clients(keypair, monkeypatch):
    private_pem, _ = keypair
    v = _validator_for(keypair, monkeypatch, audience=AUDIENCE, allowed_azp=["librechat"])
    assert (await v.validate(_mint(private_pem, azp="librechat"))).sub == "user-1"
    with pytest.raises(InvalidTokenError, match="client"):
        await v.validate(_mint(private_pem, azp="rogue-client"))


def test_empty_audience_set_is_a_configuration_error():
    with pytest.raises(ValueError):
        OIDCValidator(issuer_url=ISSUER, audience=[])
