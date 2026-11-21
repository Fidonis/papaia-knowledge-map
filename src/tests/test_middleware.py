"""The check chain at the HTTP boundary: MCP and REST paths refuse service
accounts and unreleased clients, answer with the shared error envelope and
write one denied row without any part of the token."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any

import pytest
from starlette.testclient import TestClient

from auth.authz import AUDIT_LOGGER, JwksFetcher
from config import Settings
from mcp_app.server import build_authz, create_app
from tests.conftest import source_dict
from tests.fakes import AUDIENCE, CHAT, FOREIGN, ISSUER, SERVICE, STUDIO, FakeIssuer

_ACCEPT = {"Accept": "application/json, text/event-stream"}
_PROBLEM = "application/problem+json"


@pytest.fixture
def issuer() -> FakeIssuer:
    return FakeIssuer()


@pytest.fixture
def client(tmp_path, make_map, issuer: FakeIssuer):
    make_map([source_dict("wiki.main"), source_dict("erp.main", required_roles=["finance"])])
    allowlist = tmp_path / "azp-allowlist.json"
    allowlist.write_text(
        json.dumps(
            {
                "version": 1,
                "audiences": {AUDIENCE: {CHAT: ["read"], STUDIO: ["read"], SERVICE: ["read"]}},
            }
        ),
        encoding="utf-8",
    )
    settings = replace(
        Settings(
            oidc_issuer_url=ISSUER, oidc_audience=AUDIENCE, authz_allowlist_file=str(allowlist)
        ),
        map_dir=str(tmp_path),
    )
    authz = build_authz(settings, jwks=JwksFetcher(ISSUER, transport=issuer.transport()))
    with TestClient(create_app(settings, authz=authz)) as test_client:
        yield test_client


def _auth(token: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", **extra}


def _rpc(method: str, params: dict[str, Any], ident: int = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}


def _result(response) -> dict[str, Any]:
    if response.headers["content-type"].startswith("text/event-stream"):
        data = [line[5:] for line in response.text.splitlines() if line.startswith("data:")]
        return dict(json.loads(data[-1]))
    return dict(response.json())


class _Rows(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())

    def rows(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.lines]


@pytest.fixture
def audit_rows():
    """The rows the audit logger carries (it does not pass them to the root logger)."""
    handler = _Rows()
    audit = logging.getLogger(AUDIT_LOGGER)
    audit.addHandler(handler)
    yield handler
    audit.removeHandler(handler)


_INITIALIZE = _rpc(
    "initialize",
    {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "test-client", "version": "1"},
    },
)


def test_person_reaches_the_rest_api_with_trimmed_results(client, issuer) -> None:
    res = client.get("/api/v1/topics", headers=_auth(issuer.token(azp=STUDIO, roles=["staff"])))
    assert res.status_code == 200
    assert {s["source_id"] for s in res.json()["sources"]} == {"wiki.main"}
    res = client.get("/api/v1/topics", headers=_auth(issuer.token(roles=["finance"])))
    assert {s["source_id"] for s in res.json()["sources"]} == {"wiki.main", "erp.main"}


def test_person_opens_an_mcp_session_through_the_chain(client, issuer) -> None:
    headers = _auth(issuer.token(azp=STUDIO), **_ACCEPT)
    init = client.post("/mcp", json=_INITIALIZE, headers=headers)
    assert init.status_code == 200
    assert _result(init)["result"]["serverInfo"]["name"] == "papaia-knowledge-map"
    session = {"mcp-session-id": init.headers["mcp-session-id"]}
    client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={**headers, **session},
    )
    listed = client.post("/mcp", json=_rpc("tools/list", {}, 2), headers={**headers, **session})
    names = {tool["name"] for tool in _result(listed)["result"]["tools"]}
    assert "find_knowledge_source" in names


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/mcp"), ("GET", "/api/v1/topics"), ("POST", "/api/v1/route")],
)
def test_service_account_is_refused_on_every_path(
    client, issuer, caplog, audit_rows, method, path
) -> None:
    token = issuer.token(sub="service-account-flow", azp=SERVICE, session=False)
    with caplog.at_level(logging.DEBUG):
        res = client.request(
            method,
            path,
            json=_INITIALIZE if path == "/mcp" else {"need": "invoices"},
            headers=_auth(token, **_ACCEPT, **{"X-Papaia-Correlation-Id": "corr-0042"}),
        )
    assert res.status_code == 403
    assert res.headers["content-type"] == _PROBLEM
    body = res.json()
    assert body["code"] == "PK-ACCESS-001"
    assert body["correlation_id"] == "corr-0042"
    (row,) = audit_rows.rows()
    assert row["format"] == "papaia.audit/1"
    assert row["result"] == "denied"
    assert row["identity_kind"] == "service"
    assert row["azp"] == SERVICE
    assert row["correlation_id"] == "corr-0042"
    assert row["operation"] == ("mcp_session" if path == "/mcp" else "rest_api")
    for segment in token.split("."):
        assert segment not in caplog.text
        assert all(segment not in line for line in audit_rows.lines)


def test_unreleased_client_is_refused_with_401_and_an_audit_row(
    client, issuer, audit_rows
) -> None:
    res = client.get("/api/v1/topics", headers=_auth(issuer.token(azp=FOREIGN)))
    assert res.status_code == 401
    assert res.headers["www-authenticate"].startswith("Bearer")
    assert res.json()["code"] == "PK-AUTH-001"
    (row,) = audit_rows.rows()
    assert row["azp"] == FOREIGN
    assert row["error_code"] == "PK-AUTH-001"


@pytest.mark.parametrize("header", [None, "Basic dXNlcjpwYXNz", "Bearer", "Bearer not-a-token"])
def test_missing_or_malformed_bearer_is_refused(client, header) -> None:
    headers = {} if header is None else {"Authorization": header}
    for path in ("/mcp", "/api/v1/topics"):
        res = client.get(path, headers=headers)
        assert res.status_code == 401
        assert res.headers["content-type"] == _PROBLEM
        assert res.json()["code"] == "PK-AUTH-001"


def test_refusal_does_not_tell_the_reason(client, issuer) -> None:
    foreign = client.get("/api/v1/topics", headers=_auth(issuer.token(azp=FOREIGN))).json()
    expired = client.get("/api/v1/topics", headers=_auth(issuer.token(expires_in=-120))).json()
    foreign.pop("correlation_id")
    expired.pop("correlation_id")
    assert foreign == expired


def test_identity_headers_do_not_change_the_caller(client, issuer) -> None:
    """The person and the roles come from the verified token only."""
    res = client.get(
        "/api/v1/topics",
        headers=_auth(
            issuer.token(roles=["staff"]),
            **{"X-Papaia-Remote-User": "finance", "X-Forwarded-User": "finance"},
            **{"X-Papaia-Origin-Azp": STUDIO},
        ),
    )
    assert res.status_code == 200
    assert {s["source_id"] for s in res.json()["sources"]} == {"wiki.main"}


def test_health_needs_no_token(client) -> None:
    assert client.get("/health").status_code == 200
