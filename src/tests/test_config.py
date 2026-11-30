"""Settings of the check chain are validated at start: one audience, no
client list beside the allow list file, no alternative roles claim."""

from __future__ import annotations

import pytest

from config import ConfigError, get_settings

_BASE = {
    "OIDC_ISSUER_URL": "https://idp.test/realms/papaia",
    "OIDC_AUDIENCE": "mcp-knowledge-map",
}
_NAMES = (
    "OIDC_ALLOWED_AZP",
    "OIDC_ROLES_CLAIM",
    "OIDC_JWKS_CACHE_TTL",
    "AUTHZ_ALLOWLIST_FILE",
    "AUTHZ_TRUST",
    "AUTHZ_UPSTREAM_ORIGINS",
)


@pytest.fixture
def env(monkeypatch):
    for name in _NAMES:
        monkeypatch.delenv(name, raising=False)

    def apply(**values: str):
        for name, value in {**_BASE, **values}.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()
        return get_settings()

    yield apply
    get_settings.cache_clear()


def test_defaults(env) -> None:
    settings = env()
    assert settings.oidc_audience == "mcp-knowledge-map"
    assert settings.authz_allowlist_file == "/run/papaia/security/azp-allowlist.json"
    assert settings.authz_trust == "addon"
    assert settings.authz_upstream_origins == {}
    assert settings.oidc_jwks_cache_ttl == 300


def test_upstream_origins_are_read_as_json(env) -> None:
    settings = env(AUTHZ_UPSTREAM_ORIGINS='{"papaia-data": ["papaia-studio-gateway"]}')
    assert settings.authz_upstream_origins == {"papaia-data": ("papaia-studio-gateway",)}


@pytest.mark.parametrize(
    "values",
    [
        {"OIDC_AUDIENCE": "mcp-knowledge-map,team-assistant"},
        {"OIDC_ALLOWED_AZP": "librechat"},
        {"OIDC_ROLES_CLAIM": "groups"},
        {"OIDC_ISSUER_URL": "http://idp.test/realms/papaia"},
        {"AUTHZ_TRUST": "everyone"},
        {"AUTHZ_UPSTREAM_ORIGINS": "papaia-data=papaia-studio-gateway"},
        {"AUTHZ_UPSTREAM_ORIGINS": '["papaia-data"]'},
        {"AUTHZ_UPSTREAM_ORIGINS": '{"papaia-data": "papaia-studio-gateway"}'},
        {"AUTHZ_UPSTREAM_ORIGINS": '{"papaia-data": [1]}'},
        {"OIDC_JWKS_CACHE_TTL": "10"},
        {"OIDC_JWKS_CACHE_TTL": "86400"},
    ],
)
def test_invalid_settings_stop_the_server(env, values) -> None:
    with pytest.raises(ConfigError):
        env(**values)
