"""The MCP surface registers the full tool set, the index resource and the
navigator prompt — what a team assistant discovers on connect."""

from __future__ import annotations

from dataclasses import replace

from fastmcp import Client

from config import Settings
from mcp_app.server import create_mcp, create_service
from tests.test_service import WIKI


async def test_surface_lists_tools_resource_and_prompt(make_map):
    settings = replace(Settings(oidc_issuer_url="https://kc.test/realms/test", oidc_audience="mcp-knowledge-map"))
    mcp = create_mcp(create_service(settings, make_map([WIKI])))
    async with Client(mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
        resources = [str(r.uri) for r in await client.list_resources()]
        prompts = [p.name for p in await client.list_prompts()]
        navigator = await client.get_prompt("navigator")
    assert set(tools) == {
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
    assert tools["find_knowledge_source"].annotations.readOnlyHint is True
    assert tools["report_outcome"].annotations.readOnlyHint is False
    assert tools["describe_access"].annotations.readOnlyHint is True
    assert tools["check_access"].annotations.readOnlyHint is True
    assert resources == ["knowledge-map://index"]
    assert prompts == ["navigator"]
    assert "report_outcome" in navigator.messages[0].content.text
