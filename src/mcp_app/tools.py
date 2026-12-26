"""The MCP surface: tools, the index resource and the navigator prompt.

Thin adapters over MapService — the access rules live there (see service.py)
and hold identically for the REST and admin surfaces. Read-only tools carry
the readOnlyHint annotation; report_outcome writes only telemetry, and one
audit row per recorded outcome. describe_access and check_access are the
standard operations of kit exposes.v1; their input is checked once more in
front of the MCP path (guard.py), which answers a misfit with the error
envelope.
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal, TypedDict

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from pydantic import Field

from auth.authz import log_audit_row, operation_row
from auth.models import Caller
from service import (
    MAX_CHECK_ID_LEN,
    MAX_CHECK_RESOURCES,
    NAVIGATOR_PROMPT,
    InputError,
    MapService,
    Viewer,
)

from .middleware import STATE_CALLER, STATE_PRINCIPAL

logger = logging.getLogger(__name__)

_READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}


def _viewer() -> Viewer:
    request = get_http_request()
    caller: Caller | None = getattr(request.state, STATE_CALLER, None)
    if caller is None:  # pragma: no cover — middleware guarantees this
        raise RuntimeError("request reached tools without an authenticated caller")
    return Viewer.of(caller)


class AccessResource(TypedDict):
    type: Literal["source"]
    id: Annotated[str, Field(min_length=1, max_length=MAX_CHECK_ID_LEN)]


def _audit_operation(operation: str, effect: str) -> None:
    """One allowed audit row of this call (kit audit-per-write)."""
    principal = getattr(get_http_request().state, STATE_PRINCIPAL, None)
    if principal is None:  # pragma: no cover - middleware guarantees this
        raise RuntimeError("request reached tools without a verified principal")
    log_audit_row(operation_row(principal, operation=operation, effect=effect))


def _checked(call):
    """Run a service call; input validation errors become tool errors with
    the validation message (the same limits the REST API answers with 400)."""
    try:
        return call()
    except InputError as exc:
        raise ToolError(str(exc)) from exc


async def _checked_async(call):
    try:
        return await call()
    except InputError as exc:
        raise ToolError(str(exc)) from exc


def register_tools(mcp: FastMCP, service: MapService) -> None:
    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Look up WHERE knowledge lives before reaching for other tools. "
            "Pass `need` as a short, distilled description of the information "
            "you are missing (not the user's raw message), optionally with "
            "`domain` naming the business area. Returns a ranked list of "
            "knowledge sources, each with its access paths (MCP server, search "
            "index, agent) and what each path is best for — references only, "
            "never content. Call it again with a reformulated need if the "
            "results do not fit. On abstention read `abstention_code`: "
            "`no_match` means not available in the connected systems (do not "
            "guess); `no_match_unmapped` lists connected servers to try first."
        ),
    )
    async def find_knowledge_source(
        need: str, domain: str | None = None, k: int | None = None
    ) -> dict:
        return await _checked_async(lambda: service.route(_viewer(), need, domain, k))

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Route a question that spans several subjects in one call: pass "
            "one distilled need per part. Returns the routing per need plus "
            "`enable`, the combined list of access paths the whole answer "
            "needs."
        ),
    )
    async def plan_lookup(needs: list[str]) -> dict:
        return await _checked_async(lambda: service.plan(_viewer(), needs))

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Find an agent to delegate a whole task to (e.g. preparing an "
            "offer). Agents bundle access paths and instructions; delegate "
            "only when the task is separable and its result can be checked — "
            "otherwise answer yourself via find_knowledge_source."
        ),
    )
    async def find_agent(task: str, k: int | None = None) -> dict:
        return await _checked_async(lambda: service.find_agent(_viewer(), task, k))

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Full manifest of one map entry (by source_id from "
            "find_knowledge_source or list_topics): coverage, explicit "
            "non-coverage, example queries, access paths and freshness."
        ),
    )
    async def describe_source(source_id: str) -> dict:
        return _checked(lambda: service.describe(_viewer(), source_id))

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "The tool servers this account may be offered for a conversation, "
            "with the text a model reads to choose among them (coverage, topics, "
            "what each is NOT for and where to look instead, example questions), "
            "plus `excluded` servers with their reason: `class_too_high` (the "
            "conversation's `data_class` exceeds what the server may receive) or "
            "`no_access` (role missing). Offer only `candidates`. `questions` "
            "(up to 3, newest last) never filter; they only order the list. "
            "A server without a known class limit stays on offer for every class; "
            "its entry then says `class_checked: false` and `limits` says whether "
            "the catalog was read (catalog), absent (none), unusable (invalid) or "
            "broken since the last read with the last valid one still in use "
            "(stale; limits may be out of date). "
            "Servers hidden from the account appear nowhere."
        ),
    )
    async def list_candidates(
        questions: list[str] | None = None, data_class: str | None = None
    ) -> dict:
        return _checked(lambda: service.candidates(_viewer(), questions, data_class))

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Compact index of all knowledge sources and agents this account "
            "may use: system, one-line coverage, topics, access path types "
            "and the most important not-covered hint. Cheap; suited for "
            "orientation before a find_knowledge_source call."
        ),
    )
    async def list_topics() -> dict:
        return service.topics(_viewer())

    @mcp.tool(
        annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        description=(
            "After using a source the map suggested, report how it went: "
            "outcome is answered, partial, empty or wrong_source (then name "
            "better_source_id if you found the right one). Improves the map "
            "for everyone; never contains content, only the distilled need."
        ),
    )
    async def report_outcome(
        need: str,
        source_id: str,
        outcome: str,
        better_source_id: str | None = None,
    ) -> dict:
        result = _checked(
            lambda: service.record_outcome(
                _viewer(), need, source_id, outcome, better_source_id
            )
        )
        if result.get("recorded") is True:
            _audit_operation("report_outcome", "write")
        return result

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Which knowledge-map entries this account may read (their ids) and that it "
            "may report outcomes. Ids only, no titles or content."
        ),
    )
    async def describe_access() -> dict:
        return service.describe_access(_viewer())

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Whether this account has `right` (read, write or delete) on each given "
            f"knowledge-map entry, at most {MAX_CHECK_RESOURCES} per call, answered in the "
            "given order. Unknown entries are not allowed; no titles or content."
        ),
    )
    async def check_access(
        resources: Annotated[
            list[AccessResource], Field(min_length=1, max_length=MAX_CHECK_RESOURCES)
        ],
        right: Literal["read", "write", "delete"],
    ) -> dict:
        return _checked(
            lambda: service.check_access(_viewer(), [dict(r) for r in resources], right)
        )

    @mcp.resource(
        "knowledge-map://index",
        name="knowledge-map-index",
        description=(
            "Role-trimmed topic index of the knowledge sources, as compact text "
            "for a system prompt."
        ),
        mime_type="text/plain",
    )
    async def index_resource() -> str:
        return service.index_text(_viewer())

    @mcp.prompt(
        name="navigator",
        description=(
            "Working rules for an assistant that answers from company systems "
            "through the knowledge map."
        ),
    )
    def navigator_prompt() -> str:
        return NAVIGATOR_PROMPT
