"""Hardening: agents name only what the caller may know, inputs are capped
on every surface, telemetry hashes are keyed per installation, rare needs
from few profiles stay hidden, and weak admin tokens disable the admin API."""

from __future__ import annotations

import json
import logging
import os
import stat
from datetime import UTC, datetime

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

import mcp_app.tools as tools_module
from config import MIN_ADMIN_TOKEN_LEN, Settings, admin_token_problem
from mcp_app.server import create_mcp, create_service
from service import MAX_NEEDS, MAX_TEXT_LEN, InputError, Viewer
from telemetry import SALT_FILE, Telemetry, roles_hash
from tests.conftest import source_dict
from tests.test_http_api import ADMIN, app_client, bearer  # noqa: F401 — fixture
from tests.test_service import WIKI, as_roles, service_for

# ------------------------------------------------- S1: agents and inventory
CRM = source_dict(
    "crm.main",
    system="CRM",
    coverage="Customers, contacts, deals",
    access=[{"via": "mcp", "target": "CRM", "key_tools": ["search_contacts"]}],
)
PAYROLL = source_dict(
    "hr.payroll",
    system="Payroll",
    coverage="Salaries and payslips",
    required_roles=["hr"],
    access=[{"via": "mcp", "target": "Payroll", "key_tools": ["get_payslip"]}],
)
# As the renderer writes it: the inventoried server inherits the roles of the
# declared source it serves.
PAYROLL_SERVER = {
    "id": "mcp.payroll",
    "kind": "mcp",
    "system": "Payroll",
    "required_roles": ["hr"],
    "coverage": "Tools: get_payslip",
    "access": [{"via": "mcp", "target": "Payroll", "key_tools": ["get_payslip"]}],
}
HR_AGENT = {
    "id": "agent.staff",
    "kind": "agent",
    "system": "Staff assistant",
    "coverage": "Answers staff questions about customers and payslips",
    "delegate_when": "the user asks about customers or payslips",
    "uses": ["CRM", "Payroll", "Unknown server"],
    "access": [{"via": "a2a", "target": "https://agents.example.test/staff.json"}],
}


async def test_find_agent_names_only_servers_the_caller_may_know(make_map):
    svc = service_for(make_map([CRM, PAYROLL, PAYROLL_SERVER, HR_AGENT]))
    task = "answer staff questions about customers and payslips"
    (agent,) = (await svc.find_agent(as_roles("staff"), task))["agents"]
    assert agent["uses"] == ["CRM"]
    (agent,) = (await svc.find_agent(as_roles("staff", "hr"), task))["agents"]
    assert agent["uses"] == ["CRM", "Payroll"]
    (agent,) = (await svc.find_agent(as_roles(), task))["agents"]
    assert "Payroll" not in json.dumps(agent)


async def test_describe_of_an_inventory_entry_respects_its_roles(make_map):
    svc = service_for(make_map([CRM, PAYROLL, PAYROLL_SERVER]))
    hidden = svc.describe(as_roles("staff"), "mcp.payroll")
    assert hidden == {"error": "unknown_source", "source_id": "mcp.payroll"}
    assert svc.describe(as_roles("staff"), "hr.payroll") == {
        "error": "unknown_source",
        "source_id": "hr.payroll",
    }
    assert svc.describe(as_roles("hr"), "mcp.payroll")["id"] == "mcp.payroll"
    topics = svc.topics(as_roles("staff"))
    assert "Payroll" not in json.dumps(topics)


async def test_describe_of_an_agent_names_only_servers_the_caller_may_know(make_map):
    svc = service_for(make_map([CRM, PAYROLL, PAYROLL_SERVER, HR_AGENT]))
    staff = svc.describe(as_roles("staff"), "agent.staff")
    assert staff["uses"] == ["CRM"]
    assert "Payroll" not in json.dumps(staff, default=str)
    assert svc.describe(as_roles("staff", "hr"), "agent.staff")["uses"] == ["CRM", "Payroll"]
    # The administrator's view stays unrestricted.
    admin = svc.describe(Viewer(roles=None), "agent.staff")
    assert admin["uses"] == ["CRM", "Payroll", "Unknown server"]


# A live path only HR may use, listed before a snapshot everyone may search.
LIVE_FIRST = source_dict(
    "hr.handbook",
    system="HR handbook",
    coverage="Vacation rules, sick leave, travel expenses",
    example_queries=["how many vacation days do I have"],
    access=[
        {
            "via": "mcp",
            "target": "PayrollLive",
            "key_tools": ["get_salary_of_employee"],
            "required_roles": ["hr"],
        },
        {
            "via": "rag",
            "target": "Qdrant",
            "collection": "hr-public",
            "key_tools": ["search_collection_by_text"],
        },
    ],
)
RESTRICTED_PATH_NAMES = ("PayrollLive", "get_salary_of_employee")


async def test_v01_fields_follow_the_paths_the_caller_may_use(make_map):
    svc = service_for(make_map([LIVE_FIRST]))
    need = "how many vacation days"
    staff = await svc.route(as_roles("staff"), need, record=False)
    (top,) = staff["results"]
    assert top["mcp_server"] == "Qdrant"
    assert top["key_tools"] == ["search_collection_by_text"]
    plan = await svc.plan(as_roles("staff"), [need])
    for payload in (staff, plan):
        dumped = json.dumps(payload)
        assert not any(name in dumped for name in RESTRICTED_PATH_NAMES)
    (hr_top,) = (await svc.route(as_roles("hr"), need, record=False))["results"]
    assert hr_top["mcp_server"] == "PayrollLive"
    assert hr_top["key_tools"] == ["get_salary_of_employee", "search_collection_by_text"]


UNDECLARED_FILES = {
    "id": "mcp.files",
    "kind": "mcp",
    "system": "File server",
    "undeclared": True,
    "coverage": "Inventoried file server",
    "access": [
        {"via": "mcp", "target": "Files", "key_tools": ["list_files"]},
        {
            "via": "mcp",
            "target": "Files",
            "key_tools": ["read_salary_sheet"],
            "required_roles": ["hr"],
        },
    ],
}


async def test_unmapped_servers_list_only_the_tools_the_caller_may_use(make_map):
    svc = service_for(make_map([WIKI, UNDECLARED_FILES]), route_undeclared=False)
    need = "canteen lunch menu"
    staff = await svc.route(as_roles("staff"), need, record=False)
    assert staff["abstention_code"] == "no_match_unmapped"
    (server,) = staff["unmapped_servers"]
    assert server["key_tools"] == ["list_files"]
    (hr_server,) = (await svc.route(as_roles("hr"), need, record=False))["unmapped_servers"]
    assert hr_server["key_tools"] == ["list_files", "read_salary_sheet"]


# ------------------------------------------------------------ S2: input caps
LONG = "x" * (MAX_TEXT_LEN + 1)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"need": LONG},
        {"need": ""},
        {"need": 42},
        {"need": "ok", "domain": LONG},
        {"need": "ok", "domain": ["finance"]},
        {"need": "ok", "k": "3"},
        {"need": "ok", "k": True},
    ],
)
async def test_route_rejects_bad_arguments(make_map, kwargs):
    svc = service_for(make_map([WIKI]))
    need = kwargs.pop("need")
    with pytest.raises(InputError):
        await svc.route(as_roles("staff"), need, **kwargs)


async def test_need_at_the_limit_is_accepted(make_map):
    svc = service_for(make_map([WIKI]))
    await svc.route(as_roles("staff"), "y" * MAX_TEXT_LEN, record=False)


async def test_plan_task_outcome_and_describe_are_capped(make_map):
    svc = service_for(make_map([WIKI]))
    viewer = as_roles("staff")
    with pytest.raises(InputError):
        await svc.plan(viewer, ["a"] * (MAX_NEEDS + 1))
    with pytest.raises(InputError):
        await svc.plan(viewer, ["fine", LONG])
    with pytest.raises(InputError):
        await svc.find_agent(viewer, LONG)
    with pytest.raises(InputError):
        svc.record_outcome(viewer, LONG, "wiki.main", "answered")
    with pytest.raises(InputError):
        svc.describe(viewer, "w" * 201)


def test_rest_caps_text_types_and_body(app_client):  # noqa: F811
    make, _ = app_client
    user = bearer("user-token")
    with make() as client:
        assert client.post("/api/v1/route", json={"need": LONG}, headers=user).status_code == 400
        assert (
            client.post("/api/v1/route", json={"need": "x", "domain": 3}, headers=user).status_code
            == 400
        )
        assert (
            client.post("/api/v1/route", json={"need": "x", "k": "2"}, headers=user).status_code
            == 400
        )
        assert client.post("/api/v1/agents", json={"task": LONG}, headers=user).status_code == 400
        assert (
            client.post("/api/v1/plan", json={"needs": ["a"] * 21}, headers=user).status_code == 400
        )
        big = json.dumps({"need": "x", "pad": "p" * 17_000})
        res = client.post(
            "/api/v1/route", content=big, headers={**user, "content-type": "application/json"}
        )
        assert res.status_code == 413
        ok = client.post(
            "/api/v1/route", json={"need": "escalation procedure", "k": 2}, headers=user
        )
        assert ok.status_code == 200


def test_admin_simulate_validates_roles_and_k(app_client):  # noqa: F811
    make, _ = app_client
    with make(admin_token=ADMIN) as client:

        def sim(body):
            return client.post("/admin/api/simulate", headers=bearer(ADMIN), json=body)

        assert sim({"need": "x", "roles": "finance"}).status_code == 400
        assert sim({"need": "x", "roles": ["finance", 3]}).status_code == 400
        assert sim({"need": "x", "roles": [""]}).status_code == 400
        assert sim({"need": "x", "roles": ["finance"], "k": "many"}).status_code == 400
        assert sim({"need": LONG, "roles": None}).status_code == 400
        assert sim({"need": "invoices", "roles": ["finance"], "k": 2}).status_code == 200


async def test_mcp_tools_answer_bad_input_with_a_tool_error(make_map, monkeypatch):
    settings = Settings(oidc_issuer_url="https://kc.test/realms/test", oidc_audience="mcp-knowledge-map")
    mcp = create_mcp(create_service(settings, make_map([WIKI])))
    monkeypatch.setattr(tools_module, "_viewer", lambda: as_roles("staff"))
    async with Client(mcp) as client:
        with pytest.raises(ToolError, match="at most 500"):
            await client.call_tool("find_knowledge_source", {"need": LONG})
        with pytest.raises(ToolError):
            await client.call_tool("find_agent", {"task": LONG})
        with pytest.raises(ToolError):
            await client.call_tool(
                "report_outcome", {"need": LONG, "source_id": "wiki.main", "outcome": "answered"}
            )
        result = await client.call_tool("find_knowledge_source", {"need": "escalation"})
    assert "abstention" in result.data


# ---------------------------------------------------------------- S3: telemetry
def _route_lines(directory) -> list[dict]:
    return [
        json.loads(line)
        for path in sorted(directory.glob("routing-*.jsonl"))
        for line in path.read_text().splitlines()
    ]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("off", None), ("aggregate", "billing for <mail>"), ("full", "billing for a@example.com")],
)
def test_domain_follows_the_learning_mode(tmp_path, mode, expected):
    telemetry = Telemetry(str(tmp_path), learning_mode=mode)
    telemetry.record(
        need="n",
        domain="billing for a@example.com",
        roles=frozenset(),
        shortlist=[],
        abstention=False,
        ambiguous=[],
    )
    (line,) = _route_lines(tmp_path)
    assert line["domain"] == expected


def test_role_hash_is_keyed_with_a_private_installation_salt(tmp_path):
    roles = frozenset({"finance", "user"})
    first = Telemetry(str(tmp_path / "a"))
    hashed = first.roles_hash(roles)
    salt = tmp_path / "a" / SALT_FILE
    if os.name != "nt":  # Windows has no POSIX modes; os.open's 0o600 is not observable
        assert stat.S_IMODE(salt.stat().st_mode) == 0o600
    # stable across restarts of the same installation …
    assert Telemetry(str(tmp_path / "a")).roles_hash(roles) == hashed
    # … but not linkable across installations, nor to an unkeyed hash
    assert Telemetry(str(tmp_path / "b")).roles_hash(roles) != hashed
    assert roles_hash(roles) != hashed
    first.record(need="n", domain=None, roles=roles, shortlist=[], abstention=False, ambiguous=[])
    (line,) = _route_lines(tmp_path / "a")
    assert line["roles_hash"] == hashed


def test_salt_file_is_not_treated_as_telemetry(tmp_path):
    telemetry = Telemetry(str(tmp_path))
    telemetry.record(
        need="n", domain=None, roles=frozenset(), shortlist=[], abstention=False, ambiguous=[]
    )
    assert len(list(telemetry.events())) == 1
    assert (tmp_path / SALT_FILE).exists()


def test_unmatched_needs_require_enough_profiles(app_client):  # noqa: F811
    make, tmp_path = app_client
    tel = tmp_path / "telemetry"
    tel.mkdir()
    day = datetime.now(UTC).strftime("%Y-%m-%d")

    def rows(need, profiles, each):
        return [
            {
                "event": "route",
                "ts": day,
                "need": need,
                "abstention": True,
                "abstention_code": "no_match",
                "roles_hash": f"p{p}",
            }
            for p in range(profiles)
            for _ in range(each)
        ]

    lines = rows("one team asks this a lot", 2, 5) + rows("many teams ask this", 3, 1)
    (tel / f"routing-{day}.jsonl").write_text("\n".join(json.dumps(r) for r in lines) + "\n")
    with make(
        admin_token=ADMIN,
        refine_min_profiles=3,
        learning_mode="aggregate",
        telemetry_retention_days=14,
    ) as client:
        stats = client.get("/admin/api/stats?days=7", headers=bearer(ADMIN)).json()
        sugg = client.get("/admin/api/suggestions", headers=bearer(ADMIN)).json()
        settings = client.get("/admin/api/map", headers=bearer(ADMIN)).json()["settings"]
    assert [u["need"] for u in stats["unmatched"]] == ["many teams ask this"]
    expected = {
        "enabled": True,
        "learning_mode": "aggregate",
        "retention_days": 14,
        "min_profiles": 3,
        "min_occurrences": 2,
    }
    assert stats["telemetry"] == expected
    assert sugg["telemetry"] == expected
    assert settings["refine_min_profiles"] == 3
    assert settings["telemetry_retention_days"] == 14
    assert settings["learning_mode"] == "aggregate"


# -------------------------------------------------------------- S4: admin token
@pytest.mark.parametrize(
    "token",
    [
        None,
        "",
        "   ",
        "short-token",
        "CHANGE_ME",
        "change-me-change-me-change-me",
        "GENERATE_A_LONG_RANDOM_TOKEN_HERE",
        "<your-admin-token-goes-here>",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "replace-me-with-something-random",
    ],
)
def test_weak_admin_tokens_are_refused(token):
    assert admin_token_problem(token) is not None


def test_a_random_admin_token_is_accepted():
    assert admin_token_problem(ADMIN) is None
    assert len(ADMIN) >= MIN_ADMIN_TOKEN_LEN


@pytest.mark.parametrize("token", ["CHANGE_ME", "too-short-token"])
def test_weak_token_disables_the_admin_api_with_a_log_line(app_client, caplog, token):  # noqa: F811
    make, _ = app_client
    with caplog.at_level(logging.WARNING), make(admin_token=token) as client:
        res = client.get("/admin/api/map", headers=bearer(token))
    assert res.status_code == 404
    assert any("admin API disabled" in r.getMessage() for r in caplog.records)
