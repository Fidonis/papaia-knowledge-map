"""MapService: entry kinds, multiple access paths, abstention codes, agents,
outcome feedback — the behaviour every surface (MCP, REST, admin) shares."""

from __future__ import annotations

from dataclasses import replace

import pytest

from config import Settings
from mapstore.loader import MapError, parse_source
from mapstore.models import VIA_MCP, VIA_NONE, VIA_RAG
from routing.engine import RoutingEngine
from service import ABSTAIN_NO_MATCH, ABSTAIN_NO_VISIBLE, ABSTAIN_UNMAPPED, MapService, Viewer
from telemetry import Telemetry
from tests.conftest import source_dict

WIKI = source_dict(
    "wiki.main",
    system="Company Wiki",
    coverage="Process documentation, checklists, error code knowledge",
    topics=[{"id": "org.processes", "label": "processes", "synonyms": ["procedure"]}],
    example_queries=["what is the escalation procedure", "error code E102 meaning"],
    access=[
        {
            "via": "mcp",
            "target": "MediaWiki",
            "key_tools": ["search_pages", "get_page"],
            "best_for": "current pages, exact titles",
            "freshness": "live",
        },
        {
            "via": "rag",
            "target": "Qdrant",
            "collection": "wiki",
            "key_tools": ["search_collection_by_text"],
            "best_for": "semantic search across all pages",
            "freshness": "nightly snapshot",
            "required_roles": ["staff"],
        },
    ],
)
ERP = source_dict(
    "erp.main",
    system="ERP",
    coverage="Products, prices, invoices, revenue reports",
    topics=[{"id": "finance.invoices", "label": "invoices"}],
    example_queries=["what does product Z cost", "unpaid invoices this month"],
    required_roles=["finance"],
)
ARCHIVE = source_dict(
    "files.archive",
    kind="reference",
    system="File share",
    coverage="Signed maintenance protocols and logbooks as PDF files",
    topics=[{"id": "files.protocols", "label": "maintenance protocols"}],
    example_queries=["where is the signed maintenance protocol"],
    location="Nextcloud, folder 04_Anlagen",
    access=None,
)
CALENDAR = {
    "id": "mcp.calendar",
    "kind": "mcp",
    "system": "Team calendar",
    "undeclared": True,
    "coverage": "Tools: list_events, create_event",
    "access": [{"via": "mcp", "target": "Calendar", "key_tools": ["list_events", "create_event"]}],
}
OFFER_AGENT = {
    "id": "agent.offers",
    "kind": "agent",
    "system": "Offer assistant",
    "coverage": "Prepares customer offers: checks customer status, fetches prices",
    "delegate_when": "the user wants an offer or quotation drafted",
    "uses": ["CRM", "ERP"],
    "required_roles": ["sales"],
    "access": [
        {
            "via": "a2a",
            "target": "https://agents.example.test/offers/agent-card.json",
            "skills": ["draft_offer"],
        }
    ],
}


def _settings(**kw) -> Settings:
    return replace(
        Settings(oidc_issuer_url="https://kc.test/realms/test", oidc_audience="mcp-knowledge-map"),
        abstention_threshold=0.2,
        lexical_abstention_threshold=0.2,
        **kw,
    )


def service_for(store, tmp_path=None, **kw) -> MapService:
    settings = _settings(**kw)
    engine = RoutingEngine(
        store,
        None,
        abstention_threshold=0.2,
        ambiguity_margin=0.05,
        lexical_abstention_threshold=0.2,
    )
    telemetry = Telemetry(str(tmp_path) if tmp_path else None)
    return MapService(settings, store, engine, telemetry)


def as_roles(*roles: str) -> Viewer:
    return Viewer(roles=frozenset(roles))


# ------------------------------------------------------------ parsing
def test_list_access_paths_parse_with_their_own_roles():
    source = parse_source(WIKI)
    assert [p.via for p in source.access] == [VIA_MCP, VIA_RAG]
    assert source.mcp_server == "MediaWiki"  # v0.1 view: first reachable path
    assert source.key_tools == ("search_pages", "get_page", "search_collection_by_text")
    assert [p.via for p in source.visible_access(frozenset())] == [VIA_MCP]
    assert [p.via for p in source.visible_access(frozenset({"staff"}))] == [VIA_MCP, VIA_RAG]


def test_legacy_single_path_still_parses():
    source = parse_source(source_dict("crm.main"))
    assert len(source.access) == 1 and source.access[0].via == VIA_MCP
    assert source.mcp_server == "crm"


def test_reference_without_access_gets_an_explicit_none_path():
    source = parse_source(ARCHIVE)
    assert source.kind == "reference"
    assert source.access[0].via == VIA_NONE
    assert source.access[0].location == "Nextcloud, folder 04_Anlagen"
    assert not source.reachable


@pytest.mark.parametrize("bad", [{"kind": "oracle"}, {"access": [{"via": "telepathy"}]}])
def test_unknown_kind_or_path_type_is_a_map_error(bad):
    with pytest.raises(MapError):
        parse_source(source_dict("x.y", **bad))


# ------------------------------------------------------------ routing
async def test_both_access_paths_come_back_trimmed_to_roles(make_map):
    svc = service_for(make_map([WIKI, ERP]))
    staff = await svc.route(as_roles("staff"), "escalation procedure for incidents")
    guest = await svc.route(as_roles(), "escalation procedure for incidents")
    assert [p["via"] for p in staff["results"][0]["access"]] == ["mcp", "rag"]
    assert staff["results"][0]["access"][1]["best_for"].startswith("semantic")
    assert [p["via"] for p in guest["results"][0]["access"]] == ["mcp"]


async def test_reference_route_says_not_to_call_a_tool(make_map):
    svc = service_for(make_map([WIKI, ARCHIVE]))
    result = await svc.route(as_roles(), "signed maintenance protocol pdf")
    top = result["results"][0]
    assert top["source_id"] == "files.archive"
    assert top["kind"] == "reference"
    assert "do not call any tool" in top["instruction"]
    assert top["access"] == [{"via": "none", "location": "Nextcloud, folder 04_Anlagen"}]


async def test_agents_are_never_routed_as_sources(make_map):
    svc = service_for(make_map([WIKI, OFFER_AGENT]))
    result = await svc.route(as_roles("sales"), "draft an offer for the customer")
    assert all(r["kind"] != "agent" for r in result["results"])


async def test_find_agent_ranks_delegation_targets_by_role(make_map):
    svc = service_for(make_map([WIKI, OFFER_AGENT]))
    sales = await svc.find_agent(as_roles("sales"), "draft an offer quotation for a customer")
    other = await svc.find_agent(as_roles("service"), "draft an offer quotation for a customer")
    assert sales["agents"][0]["agent_id"] == "agent.offers"
    assert sales["agents"][0]["access"][0]["via"] == "a2a"
    assert other["agents"] == []


async def test_plain_no_match_is_final(make_map):
    svc = service_for(make_map([WIKI, ERP]))
    result = await svc.route(as_roles("finance"), "weather forecast for tomorrow in Lisbon")
    assert result["abstention"] is True
    assert result["abstention_code"] == ABSTAIN_NO_MATCH
    assert "unmapped_servers" not in result


async def test_no_match_with_undeclared_servers_names_them(make_map):
    svc = service_for(make_map([WIKI, CALENDAR]), route_undeclared=False)
    result = await svc.route(as_roles(), "weather forecast for tomorrow in Lisbon")
    assert result["abstention_code"] == ABSTAIN_UNMAPPED
    assert result["unmapped_servers"][0]["system"] == "Team calendar"


async def test_undeclared_server_is_routable_but_marked(make_map):
    svc = service_for(make_map([WIKI, CALENDAR]))
    result = await svc.route(as_roles(), "list events team calendar next week")
    top = result["results"][0]
    assert top["source_id"] == "mcp.calendar"
    assert top["unverified"] is True


async def test_no_visible_sources_is_its_own_code(make_map):
    svc = service_for(make_map([ERP]))
    result = await svc.route(as_roles(), "unpaid invoices")
    assert result["abstention_code"] == ABSTAIN_NO_VISIBLE
    # the hidden ERP must not leak through the reason or any list
    assert "erp" not in str(result).lower()


async def test_plan_lookup_collects_paths_to_enable(make_map):
    svc = service_for(make_map([WIKI, ERP]))
    plan = await svc.plan(
        as_roles("finance", "staff"), ["escalation procedure", "unpaid invoices this month"]
    )
    assert len(plan["steps"]) == 2
    targets = {(p["via"], p.get("target")) for p in plan["enable"]}
    assert ("mcp", "MediaWiki") in targets and ("mcp", "erp") in targets


async def test_plan_routes_every_accepted_need(make_map):
    # More needs than max_k: none of them may be dropped silently.
    svc = service_for(make_map([WIKI]))
    needs = [f"escalation procedure step {i}" for i in range(svc.settings.max_k + 4)]
    plan = await svc.plan(as_roles("staff"), needs)
    assert [step["need"] for step in plan["steps"]] == needs


# ------------------------------------------------------------ feedback
async def test_outcome_for_hidden_source_is_dropped_silently(make_map, tmp_path):
    svc = service_for(make_map([WIKI, ERP]), tmp_path / "t")
    assert svc.record_outcome(as_roles(), "invoices", "erp.main", "answered") == {"recorded": True}
    assert list(svc.telemetry.events()) == []
    svc.record_outcome(as_roles("finance"), "invoices", "erp.main", "answered")
    events = list(svc.telemetry.events())
    assert [e["source_id"] for e in events] == ["erp.main"]


async def test_outcome_better_source_is_trimmed_to_disclosable(make_map, tmp_path):
    svc = service_for(make_map([WIKI, ERP]), tmp_path / "t")
    svc.record_outcome(as_roles(), "invoices", "wiki.main", "wrong_source", "erp.main")
    (event,) = list(svc.telemetry.events())
    assert event["better_source_id"] is None


def test_unknown_outcome_is_refused(make_map):
    svc = service_for(make_map([WIKI]))
    assert svc.record_outcome(as_roles(), "x", "wiki.main", "great")["error"] == "unknown_outcome"


# ------------------------------------------------------------ directory
def test_describe_trims_access_paths_by_role(make_map):
    svc = service_for(make_map([WIKI]))
    guest = svc.describe(as_roles(), "wiki.main")
    staff = svc.describe(as_roles("staff"), "wiki.main")
    assert [p["via"] for p in guest["access"]] == ["mcp"]
    assert [p["via"] for p in staff["access"]] == ["mcp", "rag"]


def test_index_text_is_compact_and_trimmed(make_map):
    svc = service_for(make_map([WIKI, ERP, ARCHIVE, CALENDAR, OFFER_AGENT]))
    text = svc.index_text(as_roles())
    assert "Company Wiki" in text and "File share" in text
    assert "ERP" not in text and "Offer assistant" not in text
    assert "Team calendar" in text  # unmapped, but connected for everyone
    assert len(text) < 2000


def test_admin_view_sees_everything(make_map):
    svc = service_for(make_map([WIKI, ERP, OFFER_AGENT]))
    topics = svc.topics(Viewer(roles=None))
    assert {s["source_id"] for s in topics["sources"]} == {"wiki.main", "erp.main"}
    assert [a["agent_id"] for a in topics["agents"]] == ["agent.offers"]


async def test_route_says_how_it_was_ranked(make_map):
    svc = service_for(make_map([WIKI]))
    result = await svc.route(as_roles("staff"), "escalation procedure for incidents")
    assert result["mode"] == "lexical"
    assert "degraded" not in result


async def test_probe_scores_an_unchanged_entry_like_the_live_map(make_map):
    other = source_dict("erp.main", system="ERP", coverage="Products, prices, invoices")
    svc = service_for(make_map([WIKI, other]))
    need = "escalation procedure for service incidents"
    live = await svc.route(as_roles("staff"), need, record=False)
    probed = await svc.probe(WIKI, [need])
    assert probed["mode"] == "lexical"
    live_score = next(r["confidence"] for r in live["results"] if r["source_id"] == WIKI["id"])
    preview = next(
        r["confidence"] for r in probed["results"][0]["ranked"] if r["source_id"] == WIKI["id"]
    )
    assert preview == live_score
