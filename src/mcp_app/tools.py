"""The three map tools: find_knowledge_source, describe_source, list_topics.

Access rules, enforced here and nowhere later:

* Every response is trimmed to the caller's realm roles before any ranking or
  serialisation happens — the model never sees an entry the caller may not
  know about. The language model is a consumer of the trimmed map, never the
  policy enforcer.
* An entry whose roles the caller lacks is invisible by default. Entries
  declaring `on_denied: acknowledge` may instead surface as an explicit
  "exists, requires role X" stub — for sources whose existence is common
  knowledge, where a silent miss would only confuse.
* Stale entries stay in the map but say so: a marked-stale answer beats both a
  silently wrong one and a silently missing one.

The map answers with references, never with content — it is a directory, not
a search engine.
"""

from __future__ import annotations

import logging

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request

from auth.models import Caller
from config import Settings
from mapstore.loader import MapStore
from mapstore.models import ON_DENIED_ACKNOWLEDGE
from rbac import (
    denied_stub,
    disclosable_ids,
    mentions,
    sanitize_manifest,
    split_by_visibility,
    visible_depends_on,
    visible_not_covered,
)
from routing.engine import RoutingEngine
from telemetry import Telemetry

from .middleware import STATE_CALLER

logger = logging.getLogger(__name__)


def _caller() -> Caller:
    request = get_http_request()
    caller = getattr(request.state, STATE_CALLER, None)
    if caller is None:  # pragma: no cover — middleware guarantees this
        raise RuntimeError("request reached tools without an authenticated caller")
    return caller


def register_tools(
    mcp: FastMCP,
    settings: Settings,
    store: MapStore,
    engine: RoutingEngine,
    telemetry: Telemetry,
) -> None:
    @mcp.tool(
        description=(
            "Look up WHERE knowledge lives before reaching for other tools. "
            "Pass `need` as a short, distilled description of the information "
            "you are missing (not the user's raw message), optionally with "
            "`domain` naming the business area. Returns a ranked list of "
            "knowledge sources with the tools to reach them — references "
            "only, never content. Call it again with a reformulated need if "
            "the results do not fit; on a declared abstention treat the "
            "information as not available in the mapped sources instead of "
            "guessing."
        )
    )
    async def find_knowledge_source(
        need: str, domain: str | None = None, k: int | None = None
    ) -> dict:
        caller = _caller()
        visible, acknowledged = split_by_visibility(store, caller)
        disclosable = disclosable_ids(visible, acknowledged)
        # Clamp k instead of trusting it: a model-supplied 0 or negative value
        # would otherwise slice from the wrong end and return an empty,
        # non-abstaining result the agent reads as "not available".
        requested = settings.default_k if k is None else k
        top_k = max(1, min(requested, settings.max_k))
        query = need if not domain else f"{need}\nDomain: {domain}"

        result = await engine.rank(query, visible, k=top_k)

        telemetry.record(
            need=need,
            domain=domain,
            roles=caller.roles,
            shortlist=[(e.source.id, e.score) for e in result.ranked],
            abstention=result.abstention,
            ambiguous=result.ambiguous,
            degraded=result.degraded,
        )

        payload: dict = {
            "results": [
                {
                    "source_id": entry.source.id,
                    "system": entry.source.system,
                    "match": entry.match,
                    "confidence": round(entry.score, 3),
                    "why": "; ".join(entry.why),
                    "coverage": entry.source.coverage,
                    # Cross-references are trimmed to sources the caller may
                    # know exist — an `instead` pointer at a hidden source
                    # would leak its existence and content class.
                    "not_covered": visible_not_covered(entry.source, disclosable),
                    "mcp_server": entry.source.mcp_server,
                    "key_tools": list(entry.source.key_tools),
                    "depends_on": visible_depends_on(entry.source, disclosable),
                    "last_verified": (
                        entry.source.generated_at.isoformat()
                        if entry.source.generated_at
                        else None
                    ),
                    "stale": entry.source.stale(),
                }
                for entry in result.ranked
            ],
            "abstention": result.abstention,
        }
        if result.abstention_reason:
            payload["abstention_reason"] = result.abstention_reason
        if result.degraded:
            payload["degraded"] = True
            payload["degradation_note"] = (
                "embedding backend unavailable; this request was ranked by a "
                "lexical fallback — treat relevance scores as coarse"
            )
        if result.ambiguous:
            payload["ambiguous"] = result.ambiguous
            payload["ambiguity_hint"] = (
                "the top candidates are too close to call — ask the user, or "
                "query both and merge"
            )
        denied = [
            denied_stub(source)
            for source in acknowledged
            if mentions(query, source)
        ]
        if denied:
            payload["denied_sources"] = denied
        return payload

    @mcp.tool(
        description=(
            "Full manifest of one knowledge source (by source_id from "
            "find_knowledge_source or list_topics): coverage, explicit "
            "non-coverage, example queries, access path and freshness."
        )
    )
    async def describe_source(source_id: str) -> dict:
        caller = _caller()
        source = store.get(source_id)
        if source is None or (
            not source.visible_to(caller.roles)
            and source.on_denied != ON_DENIED_ACKNOWLEDGE
        ):
            # Unknown and hidden are deliberately indistinguishable: the
            # existence of a hidden source is itself protected information.
            return {"error": "unknown_source", "source_id": source_id}
        if not source.visible_to(caller.roles):
            return denied_stub(source)
        visible, acknowledged = split_by_visibility(store, caller)
        data = sanitize_manifest(source, disclosable_ids(visible, acknowledged))
        data["stale"] = source.stale()
        return data

    @mcp.tool(
        description=(
            "Compact index of all knowledge sources this account may use: "
            "system, one-line coverage, topics, and the most important "
            "not-covered hint per source. Cheap; suited for orientation "
            "before a find_knowledge_source call."
        )
    )
    async def list_topics() -> dict:
        caller = _caller()
        visible, acknowledged = split_by_visibility(store, caller)
        disclosable = disclosable_ids(visible, acknowledged)
        return {
            "sources": [
                {
                    "source_id": source.id,
                    "system": source.system,
                    "coverage": source.coverage.split("\n")[0][:200],
                    "topics": [topic.label for topic in source.topics],
                    "not_covered_hint": (
                        visible_not_covered(source, disclosable)[0]
                        if source.not_covered
                        else None
                    ),
                    "stale": source.stale(),
                }
                for source in sorted(visible, key=lambda s: s.id)
            ]
        }
