"""Check chain of the map server: own audience only, released clients only,
persons only. The chain is the shared one of ``papaia_kit.authz``; these tests
pin how this server wires it."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from papaia_kit.authz import AuthzDenied, Principal

from auth.authz import CATALOG_ID, AllowListSource, JwksFetcher, ServerAuthz
from tests.fakes import ASSIST, AUDIENCE, CHAT, FOREIGN, ISSUER, SERVICE, STUDIO, FakeIssuer

ALLOWED = {
    "version": 1,
    "audiences": {
        AUDIENCE: {CHAT: ["read"], STUDIO: ["read"], ASSIST: ["read"]},
        "mcp-paperless": {FOREIGN: ["read"]},
    },
}


def _write(path: Path, data: object) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class Harness:
    def __init__(self, issuer: FakeIssuer, allowlist_file: Path, *, trust: str = "addon") -> None:
        self.issuer = issuer
        self.allowlist_file = allowlist_file
        self.rows: list[dict[str, Any]] = []
        self.authz = ServerAuthz(
            audience=AUDIENCE,
            issuer=ISSUER,
            trust=trust,
            upstream_origins={},
            allowlist=AllowListSource(allowlist_file),
            jwks=JwksFetcher(ISSUER, transport=issuer.transport()),
            audit=self.rows.append,
        )

    def check(self, token: str, **kwargs: Any) -> Principal:
        params = {"operation": "rest_api", "correlation_id": "corr-0001", "origin_header": None}
        return self.authz.check(token, **{**params, **kwargs})

    def denied(self, token: str, **kwargs: Any) -> AuthzDenied:
        with pytest.raises(AuthzDenied) as info:
            self.check(token, **kwargs)
        return info.value


@pytest.fixture
def issuer() -> FakeIssuer:
    return FakeIssuer()


@pytest.fixture
def allowlist_file(tmp_path: Path) -> Path:
    return _write(tmp_path / "azp-allowlist.json", ALLOWED)


@pytest.fixture
def harness(issuer: FakeIssuer, allowlist_file: Path) -> Harness:
    return Harness(issuer, allowlist_file)


def _assert_denied_row(row: dict[str, Any], code: str) -> None:
    assert row["format"] == "papaia.audit/1"
    assert row["result"] == "denied"
    assert row["writer"] == AUDIENCE
    assert row["catalog_id"] == CATALOG_ID
    assert row["effect"] == "read"
    assert row["correlation_id"] == "corr-0001"
    assert row["error_code"] == code


# --- persons only ----------------------------------------------------------


def test_person_token_is_accepted(harness: Harness) -> None:
    principal = harness.check(harness.issuer.token(azp=STUDIO, roles=["user", "finance"]))
    assert principal.sub == "anna-0001"
    assert principal.person_id == "anna-0001"
    assert principal.azp == STUDIO
    assert principal.audience == AUDIENCE
    assert principal.roles == frozenset({"user", "finance"})
    assert harness.rows == []


def test_service_account_token_is_refused(issuer: FakeIssuer, tmp_path: Path) -> None:
    """Even a service account that the allow list names gets nothing: the map
    serves persons only, so it can never become a way around role trimming."""
    released = {"version": 1, "audiences": {AUDIENCE: {CHAT: ["read"], SERVICE: ["read"]}}}
    harness = Harness(issuer, _write(tmp_path / "with-service.json", released))
    token = issuer.token(sub="service-account-flow", azp=SERVICE, session=False)
    denied = harness.denied(token)
    assert denied.status == 403
    assert denied.envelope.to_dict()["code"] == "PK-ACCESS-001"
    (row,) = harness.rows
    _assert_denied_row(row, "PK-ACCESS-001")
    assert row["identity_kind"] == "service"
    assert row["service_account"] == SERVICE
    assert token.split(".")[2] not in json.dumps(row)
    # Positive control: a person through the same list passes.
    assert harness.check(issuer.token(azp=CHAT)).sub == "anna-0001"


def test_service_account_outside_the_allow_list_is_refused(harness: Harness) -> None:
    denied = harness.denied(harness.issuer.token(azp=SERVICE, session=False))
    assert denied.status == 401


def test_person_client_token_without_session_is_refused(harness: Harness) -> None:
    denied = harness.denied(harness.issuer.token(azp=STUDIO, session=False))
    assert denied.status == 401
    assert harness.rows[0]["result"] == "denied"


def test_token_without_sub_is_refused(harness: Harness) -> None:
    assert harness.denied(harness.issuer.token(omit=["sub"])).status == 401


# --- azp allow list --------------------------------------------------------


def test_foreign_azp_is_refused_with_an_audit_row_naming_it(harness: Harness) -> None:
    denied = harness.denied(harness.issuer.token(azp=FOREIGN))
    assert denied.status == 401
    assert denied.envelope.to_dict()["code"] == "PK-AUTH-001"
    (row,) = harness.rows
    _assert_denied_row(row, "PK-AUTH-001")
    assert row["azp"] == FOREIGN
    assert row["sub"] == "anna-0001"


def test_azp_released_for_another_audience_only_is_refused(harness: Harness) -> None:
    # FOREIGN is released for mcp-paperless, not for this server.
    assert harness.denied(harness.issuer.token(azp=FOREIGN)).status == 401


def test_token_without_azp_is_refused(harness: Harness) -> None:
    assert harness.denied(harness.issuer.token(omit=["azp"])).status == 401


@pytest.mark.parametrize(
    "content",
    [
        {"version": 1, "audiences": {}},
        {"version": 1, "audiences": {AUDIENCE: {}}},
        {"version": 1, "audiences": {"mcp-paperless": {CHAT: ["read"]}}},
        {"version": 1, "audiences": {AUDIENCE: {CHAT: ["read"]}}, "extra": True},
        "not an allow list",
    ],
)
def test_empty_or_invalid_allow_list_refuses_every_token(
    issuer: FakeIssuer, tmp_path: Path, content: object
) -> None:
    harness = Harness(issuer, _write(tmp_path / "list.json", content))
    for azp in (CHAT, STUDIO, ASSIST):
        assert harness.denied(issuer.token(azp=azp)).status == 401


def test_missing_allow_list_file_refuses_every_token(issuer: FakeIssuer, tmp_path: Path) -> None:
    harness = Harness(issuer, tmp_path / "absent.json")
    assert harness.denied(issuer.token()).status == 401
    assert harness.authz.allowlist_error is not None


def test_changed_allow_list_is_picked_up(harness: Harness) -> None:
    token = harness.issuer.token(azp=ASSIST)
    assert harness.check(token).azp == ASSIST
    _write(harness.allowlist_file, {"version": 1, "audiences": {AUDIENCE: {CHAT: ["read"]}}})
    stat = os.stat(harness.allowlist_file)
    os.utime(harness.allowlist_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert harness.denied(token).status == 401
    assert harness.check(harness.issuer.token(azp=CHAT)).azp == CHAT


def test_read_effect_must_be_released(issuer: FakeIssuer, tmp_path: Path) -> None:
    only_check = {"version": 1, "audiences": {AUDIENCE: {STUDIO: ["check"]}}}
    harness = Harness(issuer, _write(tmp_path / "list.json", only_check))
    assert harness.denied(issuer.token(azp=STUDIO)).status == 403


# --- audience --------------------------------------------------------------


def test_foreign_audience_is_refused(harness: Harness) -> None:
    assert harness.denied(harness.issuer.token(audience="mcp-paperless")).status == 401


def test_missing_audience_is_refused(harness: Harness) -> None:
    assert harness.denied(harness.issuer.token(omit=["aud"])).status == 401


def test_scope_naming_the_audience_does_not_replace_aud(harness: Harness) -> None:
    token = harness.issuer.token(
        audience="mcp-paperless", extra={"scope": f"aud-{AUDIENCE} {AUDIENCE}"}
    )
    assert harness.denied(token).status == 401


def test_two_audiences_are_refused_at_an_addon_server(harness: Harness) -> None:
    token = harness.issuer.token(audience=[AUDIENCE, "mcp-paperless"])
    assert harness.denied(token).status == 401


def test_two_audiences_pass_only_at_a_platform_server_from_the_chat_client(
    issuer: FakeIssuer, allowlist_file: Path
) -> None:
    harness = Harness(issuer, allowlist_file, trust="platform")
    both = [AUDIENCE, "mcp-paperless"]
    assert harness.check(issuer.token(azp=CHAT, audience=both)).azp == CHAT
    assert harness.denied(issuer.token(azp=STUDIO, audience=both)).status == 401


# --- rights source ---------------------------------------------------------


def test_roles_come_from_the_flat_roles_claim_only(harness: Harness) -> None:
    token = harness.issuer.token(
        roles=[],
        extra={
            "scope": "finance roles",
            "realm_access": {"roles": ["finance"]},
            "resource_access": {AUDIENCE: {"roles": ["finance"]}},
        },
    )
    assert harness.check(token).roles == frozenset()


# --- signature, issuer, lifetime --------------------------------------------


def test_wrong_issuer_is_refused(harness: Harness) -> None:
    token = harness.issuer.token(issuer="https://idp.test/realms/other")
    assert harness.denied(token).status == 401


def test_foreign_key_is_refused(harness: Harness) -> None:
    assert harness.denied(FakeIssuer().token()).status == 401


def test_unsigned_and_symmetric_tokens_are_refused(harness: Harness) -> None:
    assert harness.denied(harness.issuer.token(algorithm="none")).status == 401
    hs = harness.issuer.token(algorithm="HS256", key="shared-secret-of-at-least-32-bytes!")
    assert harness.denied(hs).status == 401


def test_expired_token_is_refused(harness: Harness) -> None:
    assert harness.denied(harness.issuer.token(expires_in=-120)).status == 401


def test_id_token_is_refused(harness: Harness) -> None:
    assert harness.denied(harness.issuer.token(extra={"typ": "ID"})).status == 401


def test_discovery_naming_another_issuer_loads_no_keys(harness: Harness) -> None:
    harness.issuer.discovery_issuer = "https://idp.test/realms/other"
    assert harness.denied(harness.issuer.token()).status == 401


# --- configuration -----------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"issuer": "http://idp.test/realms/papaia"},
        {"audience": "team-assistant"},
        {"trust": "everyone"},
        {"upstream_origins": {"papaia-data": ["papaia-data-ui"]}},
    ],
)
def test_misconfiguration_stops_the_server(
    issuer: FakeIssuer, allowlist_file: Path, overrides: dict[str, Any]
) -> None:
    params: dict[str, Any] = {
        "audience": AUDIENCE,
        "issuer": ISSUER,
        "trust": "addon",
        "upstream_origins": {},
        "allowlist": AllowListSource(allowlist_file),
        "jwks": JwksFetcher(ISSUER, transport=issuer.transport()),
        "audit": lambda row: None,
        **overrides,
    }
    with pytest.raises(ValueError):
        ServerAuthz(**params)
