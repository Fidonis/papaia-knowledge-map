"""The standard operations of kit exposes.v1: describe_access and check_access.

Rights come from the role trimming alone (`Source.visible_to`): readable are the entries
the account sees, never the ones it may only learn exist (`on_denied: acknowledge`);
write and delete are never granted; anyone signed in may report outcomes. Both answer
ids only. Input that does not fit is refused with the error envelope of class
`invalid_input` and the sent correlation id, and `report_outcome` writes one allowed
audit row per call (kit audit-per-write).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from typing import Any

import pytest
from papaia_kit.audit import validate_event
from papaia_kit.correlation import CORRELATION_HEADER, new_correlation_id
from papaia_kit.errors import parse_envelope
from starlette.testclient import TestClient

from auth.authz import AUDIT_LOGGER, CATALOG_ID, JwksFetcher
from config import Settings
from mcp_app.server import build_authz, create_app
from service import MAX_CHECK_RESOURCES, MAX_ID_LEN, check_access_input
from tests.conftest import source_dict
from tests.fakes import AUDIENCE, CHAT, ISSUER, STUDIO, FakeIssuer
from tests.test_service import OFFER_AGENT, as_roles, service_for

WIKI = source_dict("wiki.main")
ERP = source_dict("erp.main", required_roles=["finance"])
HR = source_dict("hr.main", required_roles=["hr"], on_denied="acknowledge")
AGENT = {**OFFER_AGENT, "required_roles": []}
MAP = [WIKI, ERP, HR, AGENT]

TOOLS = {
    "find_knowledge_source",
    "plan_lookup",
    "find_agent",
    "describe_source",
    "list_topics",
    "list_candidates",
    "report_outcome",
    "describe_access",
    "check_access",
}
RFC3339_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _resources(*ids: str) -> list[dict[str, str]]:
    return [{"type": "source", "id": ident} for ident in ids]


# ------------------------------------------------------------ describe_access


def test_describe_access_names_the_readable_entries_and_the_outcome_reports(make_map):
    svc = service_for(make_map(MAP))
    answer = svc.describe_access(as_roles("staff"))
    assert set(answer) == {"scopes", "as_of"}
    assert answer["scopes"] == [
        {"resource_type": "source", "ids_or_pattern": ["agent.offers", "wiki.main"],
         "rights": ["read"]},
        {"resource_type": "outcome_report", "ids_or_pattern": "*", "rights": ["write"]},
    ]
    finance = svc.describe_access(as_roles("finance", "hr"))
    assert finance["scopes"][0]["ids_or_pattern"] == [
        "agent.offers", "erp.main", "hr.main", "wiki.main"
    ]


def test_an_acknowledged_entry_is_known_but_not_readable(make_map):
    svc = service_for(make_map(MAP))
    assert svc.describe(as_roles("staff"), "hr.main")["access_denied"] is True
    ids = svc.describe_access(as_roles("staff"))["scopes"][0]["ids_or_pattern"]
    assert "hr.main" not in ids


def test_the_entry_scope_stays_when_nothing_is_readable(make_map):
    svc = service_for(make_map([ERP]))
    scopes = svc.describe_access(as_roles("staff"))["scopes"]
    assert scopes[0] == {"resource_type": "source", "ids_or_pattern": [], "rights": ["read"]}


def test_as_of_is_when_the_map_was_loaded_not_the_call(make_map):
    store = make_map(MAP)
    svc = service_for(store)
    first = svc.describe_access(as_roles("staff"))["as_of"]
    assert RFC3339_UTC.fullmatch(first)
    assert store.as_of is not None
    assert first == store.as_of.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert svc.describe_access(as_roles("staff"))["as_of"] == first


# ------------------------------------------------------------ check_access


def test_check_access_answers_read_per_entry_in_the_asked_order(make_map):
    svc = service_for(make_map(MAP))
    asked = _resources("erp.main", "wiki.main", "nope.unknown", "hr.main", "wiki.main",
                       "agent.offers")
    answer = svc.check_access(as_roles("staff"), asked, "read")
    assert answer == {"results": [
        {"type": "source", "id": "erp.main", "allowed": False},
        {"type": "source", "id": "wiki.main", "allowed": True},
        {"type": "source", "id": "nope.unknown", "allowed": False},
        {"type": "source", "id": "hr.main", "allowed": False},
        {"type": "source", "id": "wiki.main", "allowed": True},
        {"type": "source", "id": "agent.offers", "allowed": True},
    ]}
    finance = svc.check_access(as_roles("finance"), _resources("erp.main"), "read")
    assert finance["results"][0]["allowed"] is True


@pytest.mark.parametrize("right", ["write", "delete"])
def test_entries_are_never_written_or_deleted_by_a_person(make_map, right):
    svc = service_for(make_map(MAP))
    answer = svc.check_access(as_roles("finance"), _resources("wiki.main", "erp.main"), right)
    assert [r["allowed"] for r in answer["results"]] == [False, False]


def test_an_id_beyond_the_service_limit_is_not_allowed(make_map):
    svc = service_for(make_map(MAP))
    answer = svc.check_access(as_roles("staff"), _resources("x" * (MAX_ID_LEN + 1)), "read")
    assert answer["results"][0]["allowed"] is False


@pytest.mark.parametrize(
    ("name", "arguments", "problem"),
    [
        ("describe_access", {"unknown": True}, "describe_access takes no fields (got unknown)"),
        ("describe_access", [], "arguments must be an object"),
        ("check_access", {"resources": _resources("a"), "right": "read", "x": 1},
         "check_access does not take the fields x"),
        ("check_access", {"resources": _resources("a"), "right": "own"},
         "right must be one of read, write, delete"),
        ("check_access", {"resources": [], "right": "read"},
         "resources must be a list of 1 to 100 entries"),
        ("check_access", {"resources": _resources(*["a"] * 101), "right": "read"},
         "resources must be a list of 1 to 100 entries"),
        ("check_access", {"resources": [{"type": "source"}], "right": "read"},
         "resources[0] must have exactly the fields type and id"),
        ("check_access", {"resources": [{"type": "agent", "id": "a"}], "right": "read"},
         "resources[0].type must be one of source"),
        ("check_access", {"resources": _resources("a", "x" * 256), "right": "read"},
         "resources[1].id must be a string of 1 to 255 characters"),
        ("check_access", {"resources": [{"type": "source", "id": 7}], "right": "read"},
         "resources[0].id must be a string of 1 to 255 characters"),
    ],
)
def test_input_that_does_not_fit_is_named_without_its_values(name, arguments, problem):
    assert check_access_input(name, arguments) == problem


def test_fitting_input_passes():
    assert check_access_input("describe_access", {}) is None
    assert check_access_input(
        "check_access", {"resources": _resources(*["a"] * MAX_CHECK_RESOURCES), "right": "read"}
    ) is None


# ------------------------------------------------------------ over MCP, through the chain


@pytest.fixture
def issuer() -> FakeIssuer:
    return FakeIssuer()


@pytest.fixture
def client(tmp_path, make_map, issuer: FakeIssuer):
    make_map(MAP)
    allowlist = tmp_path / "azp-allowlist.json"
    allowlist.write_text(
        json.dumps({"version": 1, "audiences": {AUDIENCE: {CHAT: ["read"], STUDIO: ["read"]}}}),
        encoding="utf-8",
    )
    settings = replace(
        Settings(
            oidc_issuer_url=ISSUER, oidc_audience=AUDIENCE, authz_allowlist_file=str(allowlist)
        ),
        map_dir=str(tmp_path),
        telemetry_dir=str(tmp_path / "telemetry"),
    )
    authz = build_authz(settings, jwks=JwksFetcher(ISSUER, transport=issuer.transport()))
    with TestClient(create_app(settings, authz=authz)) as test_client:
        yield test_client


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
    handler = _Rows()
    audit = logging.getLogger(AUDIT_LOGGER)
    audit.addHandler(handler)
    yield handler
    audit.removeHandler(handler)


def _message(response) -> dict[str, Any]:
    if response.headers["content-type"].startswith("text/event-stream"):
        data = [line[5:] for line in response.text.splitlines() if line.startswith("data:")]
        return dict(json.loads(data[-1]))
    return dict(response.json())


class Session:
    """An MCP session of one person, as a module's client opens it."""

    def __init__(self, client: TestClient, token: str) -> None:
        self.client = client
        self.token = token
        self.ident = 0
        init = self.post("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1"},
        })
        self.session_id = init.headers["mcp-session-id"]
        self.client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                         headers=self.headers(new_correlation_id()))

    def headers(self, cid: str) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.token}",
                   "Accept": "application/json, text/event-stream", CORRELATION_HEADER: cid}
        if getattr(self, "session_id", None):
            headers["mcp-session-id"] = self.session_id
        return headers

    def post(self, method: str, params: dict[str, Any], cid: str | None = None):
        self.ident += 1
        body = {"jsonrpc": "2.0", "id": self.ident, "method": method, "params": params}
        return self.client.post("/mcp", json=body, headers=self.headers(cid or new_correlation_id()))

    def call(self, name: str, arguments: dict[str, Any], cid: str | None = None):
        cid = cid or new_correlation_id()
        params = {"name": name, "arguments": arguments, "_meta": {"correlation_id": cid}}
        return _message(self.post("tools/call", params, cid))


def test_tools_list_reports_exactly_the_nine_tools(client, issuer):
    session = Session(client, issuer.token(azp=STUDIO, roles=["staff"]))
    tools = {t["name"]: t for t in _message(session.post("tools/list", {}))["result"]["tools"]}
    assert set(tools) == TOOLS
    for name in ("describe_access", "check_access"):
        assert tools[name]["annotations"]["readOnlyHint"] is True
        assert isinstance(tools[name]["inputSchema"], dict)


def test_describe_access_over_mcp_answers_its_shape_only(client, issuer):
    session = Session(client, issuer.token(azp=STUDIO, roles=["staff"]))
    result = session.call("describe_access", {})["result"]
    assert result["isError"] is False
    answer = result["structuredContent"]
    assert set(answer) == {"scopes", "as_of"}
    assert answer["scopes"][0]["ids_or_pattern"] == ["agent.offers", "wiki.main"]


def test_list_candidates_over_mcp_is_trimmed_and_checks_the_class(client, issuer):
    session = Session(client, issuer.token(azp=STUDIO, roles=["staff"]))
    result = session.call("list_candidates", {"questions": ["escalation procedure"]})["result"]
    assert result["isError"] is False
    answer = result["structuredContent"]
    assert answer["class_checked"] is False
    assert "erp" not in [c["server_id"] for c in answer["candidates"]]
    bad = session.call("list_candidates", {"data_class": "secret"})["result"]
    assert bad["isError"] is True


def test_list_candidates_over_mcp_refuses_an_unknown_class_label(client, issuer):
    session = Session(client, issuer.token(azp=STUDIO, roles=["staff"]))
    result = session.call("list_candidates", {"data_class": "secret"})["result"]
    assert result["isError"] is True
    assert "data_class" in result["content"][0]["text"]


def test_check_access_over_mcp_answers_in_the_asked_order(client, issuer):
    session = Session(client, issuer.token(azp=STUDIO, roles=["staff"]))
    result = session.call("check_access", {
        "resources": _resources("erp.main", "wiki.main"), "right": "read"
    })["result"]
    assert result["structuredContent"] == {"results": [
        {"type": "source", "id": "erp.main", "allowed": False},
        {"type": "source", "id": "wiki.main", "allowed": True},
    ]}


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("describe_access", {"papaia_conformance_unknown_field": True}),
        ("check_access", {"resources": _resources(*["wiki.main"] * 101), "right": "read"}),
        ("check_access", {"resources": _resources("wiki.main"), "right": "read", "more": 1}),
        ("check_access", {"resources": _resources("wiki.main")}),
    ],
)
def test_input_that_does_not_fit_is_refused_with_the_envelope(client, issuer, name, arguments):
    session = Session(client, issuer.token(azp=STUDIO, roles=["staff"]))
    cid = new_correlation_id()
    message = session.call(name, arguments, cid)
    assert "result" not in message
    assert message["id"] == session.ident
    envelope = parse_envelope(message["error"]["data"])
    assert envelope.error_class.value == "invalid_input"
    assert envelope.correlation_id == cid
    assert "wiki.main" not in json.dumps(message)


def test_a_call_without_a_token_is_refused_before_the_guard(client, issuer):
    session = Session(client, issuer.token(azp=STUDIO, roles=["staff"]))
    cid = new_correlation_id()
    body = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
            "params": {"name": "describe_access", "arguments": {"unknown": True}}}
    headers = session.headers(cid)
    del headers["Authorization"]
    response = client.post("/mcp", json=body, headers=headers)
    assert response.status_code == 401
    envelope = parse_envelope(response.json())
    assert envelope.error_class.value == "unauthenticated"
    assert envelope.correlation_id == cid


def test_other_tools_pass_the_guard_unchanged(client, issuer):
    session = Session(client, issuer.token(azp=STUDIO, roles=["staff"]))
    result = session.call("list_topics", {})["result"]
    assert result["isError"] is False
    assert {s["source_id"] for s in result["structuredContent"]["sources"]} == {"wiki.main"}


def test_report_outcome_writes_one_allowed_audit_row(client, issuer, audit_rows):
    token = issuer.token(azp=STUDIO, roles=["staff"])
    session = Session(client, token)
    audit_rows.lines.clear()
    cid = new_correlation_id()
    result = session.call("report_outcome", {
        "need": "escalation procedure", "source_id": "wiki.main", "outcome": "answered"
    }, cid)["result"]
    assert result["structuredContent"] == {"recorded": True}
    own = [row for row in audit_rows.rows() if row.get("correlation_id") == cid]
    assert len(own) == 1
    row = own[0]
    assert {k: row[k] for k in ("event", "role", "result", "azp", "catalog_id", "operation",
                                "effect", "writer")} == {
        "event": "operation", "role": "server", "result": "allowed", "azp": STUDIO,
        "catalog_id": CATALOG_ID, "operation": "report_outcome", "effect": "write",
        "writer": AUDIENCE,
    }
    # The transport that delivers the rows assigns `source_seq`, as for the rows of the
    # check chain; everything else is papaia.audit/1 as written.
    assert "source_seq" not in row
    validate_event({**row, "source_seq": 1})
    assert token not in audit_rows.lines[0]


def test_reading_operations_write_no_operation_row(client, issuer, audit_rows):
    session = Session(client, issuer.token(azp=STUDIO, roles=["staff"]))
    audit_rows.lines.clear()
    cid = new_correlation_id()
    session.call("describe_access", {}, cid)
    session.call("check_access", {"resources": _resources("wiki.main"), "right": "read"}, cid)
    assert [row for row in audit_rows.rows() if row.get("operation") in
            ("describe_access", "check_access")] == []


def test_a_refused_field_name_cannot_forge_a_log_line(client, issuer, caplog):
    session = Session(client, issuer.token(azp=STUDIO, roles=["staff"]))
    with caplog.at_level("INFO", logger="mcp_app.guard"):
        session.call("describe_access", {"x\nINFO forged": 1, "y" * 5000: 1})
    (record,) = [r for r in caplog.records if r.name == "mcp_app.guard"]
    assert "\n" not in record.getMessage() and len(record.getMessage()) < 300


@pytest.fixture
def client_without_map(tmp_path, issuer: FakeIssuer):
    allowlist = tmp_path / "azp-allowlist.json"
    allowlist.write_text(
        json.dumps({"version": 1, "audiences": {AUDIENCE: {CHAT: ["read"], STUDIO: ["read"]}}}),
        encoding="utf-8",
    )
    settings = replace(
        Settings(
            oidc_issuer_url=ISSUER, oidc_audience=AUDIENCE, authz_allowlist_file=str(allowlist)
        ),
        map_dir=str(tmp_path / "no-such-map-dir"),
    )
    authz = build_authz(settings, jwks=JwksFetcher(ISSUER, transport=issuer.transport()))
    with TestClient(create_app(settings, authz=authz)) as test_client:
        yield test_client


def test_a_map_that_was_never_loaded_does_not_name_its_directory(client_without_map, issuer):
    session = Session(client_without_map, issuer.token(azp=STUDIO, roles=["staff"]))
    for tool in ("list_topics", "list_candidates", "describe_access"):
        message = session.call(tool, {})
        assert "no-such-map-dir" not in json.dumps(message), tool
    rest = client_without_map.get(
        "/api/v1/topics", headers={"Authorization": f"Bearer {issuer.token(azp=CHAT, roles=['staff'])}"}
    )
    assert rest.status_code == 503
    assert "no-such-map-dir" not in rest.text
