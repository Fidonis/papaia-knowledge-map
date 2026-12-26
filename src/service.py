"""The map's behaviour, independent of the surface that exposes it.

MCP tools, the REST API and the admin API all call into MapService, so the
access rules hold identically everywhere:

* Every response is trimmed to the caller's realm roles before any ranking or
  serialisation happens — the model never sees an entry the caller may not
  know about. `roles=None` is the administrator's unrestricted view; only the
  token-guarded admin API ever passes it.
* An entry whose roles the caller lacks is invisible by default. Entries
  declaring `on_denied: acknowledge` may surface as an "exists, requires role
  X" stub instead.
* Stale entries stay in the map but say so.
* The map orders sources, and `candidates` says which servers may be offered
  for a person and a conversation's class; each server still checks the
  person's token itself. An abstention is only final when its code is
  `no_match`: `no_match_unmapped` names connected servers the map knows
  nothing about, which the caller may use if it offers them (see
  `candidates`).

The map answers with references, never with content.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from auth.models import Caller
from candidates import MAX_QUESTIONS, Candidates, UnknownClassError, parse_class
from config import Settings
from mapstore.loader import MapError, MapStore, parse_source
from mapstore.models import (
    KIND_AGENT,
    KIND_MCP,
    KIND_REFERENCE,
    KIND_SOURCE,
    ON_DENIED_ACKNOWLEDGE,
    VIA_NONE,
    Source,
    first_server,
    tools_of,
)
from rbac import (
    denied_stub,
    disclosable_ids,
    mentions,
    sanitize_manifest,
    split_by_visibility,
    visible_depends_on,
    visible_not_covered,
)
from routing.engine import RankedSource, RoutingEngine
from telemetry import OUTCOMES, Telemetry

logger = logging.getLogger(__name__)

# Input caps, identical on every surface (MCP tools, REST, admin simulate).
# A need is a distilled description, not a document: anything longer is a
# misuse and would also bloat telemetry.
MAX_TEXT_LEN = 500
MAX_ID_LEN = 200
MAX_NEEDS = 20
# A draft probe tests a handful of example questions, not a gold set.
MAX_PROBE_QUESTIONS = 10

# The standard operations of kit exposes.v1 ("Rights check"): what a person may do here,
# and whether they may do it on given entries. Rights come from the role trimming of
# rbac.py alone; the map is maintained through the admin API only, so a person never
# writes or deletes an entry, and anyone signed in may report outcomes.
ACCESS_RIGHTS = ("read", "write", "delete")
ACCESS_RESOURCE_TYPES = ("source",)
MAX_CHECK_RESOURCES = 100
# The id limit of the operation's schema; MAX_ID_LEN of the service is the tighter one.
MAX_CHECK_ID_LEN = 255


class InputError(ValueError):
    """A caller-supplied argument is missing, of the wrong type or too long."""


class UnprocessableInput(InputError):
    """The argument is well-formed but names something that does not exist (an
    unknown data class); REST answers 422 instead of 400."""


def check_text(
    name: str, value: object, *, required: bool = True, limit: int = MAX_TEXT_LEN
) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise InputError(f"{name} must be a string")
    if required and not value.strip():
        raise InputError(f"{name} is required")
    if len(value) > limit:
        raise InputError(f"{name} must be at most {limit} characters")
    return value


def check_k(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError("k must be an integer")
    return value


def check_access_input(name: str, arguments: object) -> str | None:
    """Why `arguments` do not fit the input schema of the standard operation `name`
    (describe_access, check_access), or None. Shared by the tools and the guard in front
    of the MCP path, which answers a misfit with the error envelope; the message names
    fields and limits, never a value."""
    if not isinstance(arguments, dict):
        return "arguments must be an object"
    if name == "describe_access":
        unknown = sorted(str(key) for key in arguments)
        return f"describe_access takes no fields (got {', '.join(unknown)})" if unknown else None
    unknown = sorted(str(key) for key in set(arguments) - {"resources", "right"})
    if unknown:
        return f"check_access does not take the fields {', '.join(unknown)}"
    if arguments.get("right") not in ACCESS_RIGHTS:
        return f"right must be one of {', '.join(ACCESS_RIGHTS)}"
    resources = arguments.get("resources")
    if not isinstance(resources, list) or not 1 <= len(resources) <= MAX_CHECK_RESOURCES:
        return f"resources must be a list of 1 to {MAX_CHECK_RESOURCES} entries"
    for index, resource in enumerate(resources):
        if not isinstance(resource, dict) or set(resource) != {"type", "id"}:
            return f"resources[{index}] must have exactly the fields type and id"
        if resource["type"] not in ACCESS_RESOURCE_TYPES:
            return f"resources[{index}].type must be one of {', '.join(ACCESS_RESOURCE_TYPES)}"
        ident = resource["id"]
        if not isinstance(ident, str) or not 1 <= len(ident) <= MAX_CHECK_ID_LEN:
            return f"resources[{index}].id must be a string of 1 to {MAX_CHECK_ID_LEN} characters"
    return None


def _rfc3339(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


ABSTAIN_NO_MATCH = "no_match"
ABSTAIN_UNMAPPED = "no_match_unmapped"
ABSTAIN_NO_VISIBLE = "no_visible_sources"

_REASONS = {
    ABSTAIN_NO_MATCH: (
        "no mapped source covers this need; treat the information as not "
        "available in the connected systems instead of guessing"
    ),
    ABSTAIN_UNMAPPED: (
        "no mapped source covers this need, but connected servers exist that "
        "do not describe their knowledge — use one only if the caller offers it "
        "for this conversation, and say that it is undescribed"
    ),
    ABSTAIN_NO_VISIBLE: "no knowledge sources are available to this account",
}

NAVIGATOR_PROMPT = """You answer questions from the company's own systems. Work in this order:

1. Distill what information is missing into one short need (not the user's
   raw words). For questions spanning several subjects, form one need per
   part and use plan_lookup.
2. Call find_knowledge_source per need. Use only the access paths and
   key_tools it returns; prefer the top match grade. When a source has several
   access paths, pick by `best_for` (e.g. live system for current state,
   search index for "where is this written").
3. A result of kind `reference` has no tool: name its location and stop.
4. Judge what a source returned: good — use it; thin or mixed — add the next
   listed source and merge; empty — escalate once to the remaining listed
   sources. At most three attempts per need, never repeat a failed source.
5. Abstention: with `no_match` say plainly that the information is not
   available in the connected systems — never guess. With `no_match_unmapped`
   connected servers exist that describe nothing: use one only if the caller
   offers it for this conversation, say that it is undescribed, and never
   before a described source. If the map reports two sources as ambiguous,
   ask the user or query both.
6. After answering, call report_outcome once per used source (answered,
   partial, empty or wrong_source). It improves the map for everyone.
7. Every answer names its source (system and page/record). A result marked
   stale is quoted with that reservation.
8. A result's `handling` label (classification, personal data) tells how
   sensitive the content is: mention it where it matters to the user.
9. The map says which servers may be offered for this person and this
   conversation's data class. Where the caller offers servers from
   `list_candidates`, use only those and only the tools listed, never a server
   under `excluded` (`class_too_high`: the conversation holds data no tool of
   the server may receive; `no_access`: the account lacks the role). An entry
   with `class_checked: false` has tools whose class limit is unknown.
   Choose among the offered servers by their `text`, and read its "Not
   covered" lines before you pick: they name the server to use instead.
   A server marked `unverified` is described by nothing but its name and
   tools: use it last, and say so. Each server still checks the person's
   token itself.
"""


@dataclass(frozen=True)
class Viewer:
    """Who is asking: a validated caller, or the administrator (None roles)."""

    roles: frozenset[str] | None

    @classmethod
    def of(cls, caller: Caller | None) -> Viewer:
        return cls(roles=None if caller is None else caller.roles)

    @property
    def caller(self) -> Caller | None:
        return None if self.roles is None else Caller(sub="", roles=self.roles)


class MapService:
    def __init__(
        self,
        settings: Settings,
        store: MapStore,
        engine: RoutingEngine,
        telemetry: Telemetry,
    ) -> None:
        self.settings = settings
        self.store = store
        self.engine = engine
        self.telemetry = telemetry
        self._candidates = Candidates()

    # ------------------------------------------------------------ visibility
    def _split(self, viewer: Viewer) -> tuple[list[Source], list[Source], set[str]]:
        visible, acknowledged = split_by_visibility(self.store, viewer.caller)
        return visible, acknowledged, disclosable_ids(visible, acknowledged)

    def _routable(self, visible: list[Source]) -> list[Source]:
        return [
            s
            for s in visible
            if s.kind in (KIND_SOURCE, KIND_REFERENCE)
            or (s.kind == KIND_MCP and s.undeclared and self.settings.route_undeclared)
        ]

    @staticmethod
    def _unmapped(visible: list[Source]) -> list[Source]:
        return [s for s in visible if s.kind == KIND_MCP and s.undeclared]

    def _clamp_k(self, k: int | None) -> int:
        # Clamp k instead of trusting it: a model-supplied 0 or negative value
        # would otherwise slice from the wrong end and return an empty,
        # non-abstaining result the agent reads as "not available".
        requested = self.settings.default_k if k is None else k
        return max(1, min(requested, self.settings.max_k))

    # --------------------------------------------------------------- routing
    def _entry(self, ranked: RankedSource, viewer: Viewer, disclosable: set[str]) -> dict:
        source = ranked.source
        paths = source.visible_access(viewer.roles)
        access = [p.to_dict() for p in paths]
        item: dict = {
            "source_id": source.id,
            "system": source.system,
            "kind": source.kind,
            "match": ranked.match,
            "confidence": round(ranked.score, 3),
            "why": "; ".join(ranked.why),
            "coverage": source.coverage,
            # Cross-references are trimmed to sources the caller may know
            # exist — an `instead` pointer at a hidden source would leak its
            # existence and content class.
            "not_covered": visible_not_covered(source, disclosable),
            "access": access,
            # v0.1 fields, derived from the caller's paths only: a path's own
            # required_roles hide its server and tools here as well.
            "mcp_server": first_server(paths),
            "key_tools": list(tools_of(paths)),
            "depends_on": visible_depends_on(source, disclosable),
            "last_verified": source.generated_at.isoformat() if source.generated_at else None,
            "stale": source.stale(),
            # Transparency label only (classification, personal data): it
            # informs the caller, it neither grants nor restricts anything.
            "handling": source.handling.to_dict() if source.handling else None,
        }
        if source.kind == KIND_REFERENCE or (access and all(p["via"] == VIA_NONE for p in access)):
            item["instruction"] = (
                "no tool reaches this source: name its location to the user and "
                "do not call any tool for it"
            )
        if source.undeclared:
            item["unverified"] = True
            item["instruction"] = (
                "this connected server does not describe its knowledge; its "
                "relevance is guessed from its name and tools only"
            )
        return item

    async def route(
        self,
        viewer: Viewer,
        need: str,
        domain: str | None = None,
        k: int | None = None,
        *,
        record: bool = True,
        channel: str = "mcp",
        ephemeral: frozenset[str] = frozenset(),
    ) -> dict:
        """`ephemeral`: ids of entries that are not part of the rendered map
        (a counter-check's patched entry); they are scored without being
        cached.
        Internal only — no surface passes it."""
        check_text("need", need)
        check_text("domain", domain, required=False)
        k = check_k(k)
        visible, acknowledged, disclosable = self._split(viewer)
        query = need if not domain else f"{need}\nDomain: {domain}"
        result = await self.engine.rank(
            query, self._routable(visible), k=self._clamp_k(k), ephemeral=ephemeral
        )

        code = result.abstention_code if result.abstention else None
        unmapped = self._unmapped(visible)
        if code == ABSTAIN_NO_MATCH and unmapped:
            code = ABSTAIN_UNMAPPED
        if code == ABSTAIN_NO_VISIBLE and unmapped:
            # Nothing declared is visible, yet servers are connected.
            code = ABSTAIN_UNMAPPED

        if record:
            self.telemetry.record(
                need=need,
                domain=domain,
                roles=viewer.roles or frozenset(),
                shortlist=[(e.source.id, e.score) for e in result.ranked],
                abstention=result.abstention,
                ambiguous=result.ambiguous,
                degraded=result.degraded,
                abstention_code=code,
                channel=channel,
            )

        payload: dict = {
            "results": [self._entry(entry, viewer, disclosable) for entry in result.ranked],
            "abstention": result.abstention,
            # How this request was ranked: "embedding", or "lexical" when the
            # word matcher alone did (no endpoint configured, or it failed).
            "mode": result.mode,
        }
        if code:
            payload["abstention_code"] = code
            payload["abstention_reason"] = _REASONS[code]
            if code == ABSTAIN_UNMAPPED:
                payload["unmapped_servers"] = [
                    {
                        "source_id": s.id,
                        "system": s.system,
                        "key_tools": list(tools_of(s.visible_access(viewer.roles))),
                    }
                    for s in unmapped
                ]
        if result.degraded:
            payload["degraded"] = True
            payload["degradation_note"] = (
                "embedding backend unavailable; this request was ranked by the "
                "word matcher alone — treat relevance scores as coarse"
            )
        if result.ambiguous:
            payload["ambiguous"] = result.ambiguous
            payload["ambiguity_hint"] = (
                "the top candidates are too close to call — ask the user, or query both and merge"
            )
        denied = [denied_stub(s) for s in acknowledged if mentions(query, s)]
        if denied:
            payload["denied_sources"] = denied
        return payload

    async def find_agent(self, viewer: Viewer, task: str, k: int | None = None) -> dict:
        """Agents fit to take over a task. Agents bundle access and
        instructions; they are delegation targets, never knowledge sources,
        so they are ranked apart from the sources."""
        check_text("task", task)
        k = check_k(k)
        visible, _, _ = self._split(viewer)
        agents = [s for s in visible if s.kind == KIND_AGENT]
        reachable = _reachable_names(visible, viewer.roles)
        result = await self.engine.rank(task, agents, k=self._clamp_k(k))
        return {
            "agents": [
                {
                    "agent_id": entry.source.id,
                    "name": entry.source.system,
                    "match": entry.match,
                    "confidence": round(entry.score, 3),
                    "description": entry.source.coverage,
                    "delegate_when": entry.source.delegate_when,
                    # Only servers and entries the caller may know exist: an
                    # agent bundling a hidden source must not name it.
                    "uses": [u for u in entry.source.uses if u in reachable],
                    "access": [p.to_dict() for p in entry.source.visible_access(viewer.roles)],
                }
                for entry in result.ranked
            ],
            "abstention": result.abstention,
            "hint": (
                "delegate only when the task is separable and the agent's result "
                "can be checked; otherwise answer yourself with find_knowledge_source"
            ),
        }

    async def probe(self, declaration: object, questions: object, replaces: object = None) -> dict:
        """Where would each question land if `declaration` were part of the
        map? For the administrator's entry editor, before anything is saved.

        The draft takes the place of the entry with its id (an edit) and of
        the entries in `replaces` (e.g. the undeclared server it describes).
        Each question is ranked against the draft *without that question* in
        its example queries, so the result says whether the description
        carries the question, not whether the question finds itself. Ranked
        as the administrator (every entry), never recorded."""
        if not isinstance(declaration, dict):
            raise InputError("entry must be a mapping")
        if not isinstance(questions, list) or not questions:
            raise InputError("questions must be a non-empty list")
        if len(questions) > MAX_PROBE_QUESTIONS:
            raise InputError(f"at most {MAX_PROBE_QUESTIONS} questions")
        for question in questions:
            check_text("question", question)
        if replaces is None:
            replaces = []
        if not isinstance(replaces, list) or not all(
            isinstance(r, str) and 0 < len(r) <= MAX_ID_LEN for r in replaces
        ):
            raise InputError("replaces must be a list of entry ids")
        try:
            draft = parse_source({**declaration, "content_hash": "", "undeclared": False})
        except MapError as exc:
            raise InputError(str(exc)) from exc
        except (TypeError, ValueError, AttributeError) as exc:
            # parse_source relies on the renderer's types; a hand-edited draft
            # (a number where a list belongs, a malformed timestamp) is the
            # caller's error, not the server's.
            raise InputError(f"entry is malformed: {exc}") from exc
        if draft.kind not in (KIND_SOURCE, KIND_REFERENCE):
            return {"routable": False, "mode": self.engine.mode, "results": []}
        hidden = {draft.id, *replaces}
        visible, _ack, _disc = self._split(Viewer(roles=None))
        others = [s for s in self._routable(visible) if s.id not in hidden]
        results = []
        degraded = False
        mode = self.engine.mode
        for question in questions:
            examples = tuple(q for q in draft.example_queries if q.strip() != question.strip())
            candidate = replace(draft, example_queries=examples)
            result = await self.engine.rank(
                question,
                [*others, candidate],
                k=3,
                ephemeral=frozenset({draft.id}),
                exclude=frozenset(hidden),
            )
            ranked = [
                {
                    "source_id": r.source.id,
                    "system": r.source.system,
                    "confidence": round(r.score, 3),
                    "match": r.match,
                }
                for r in result.ranked
            ]
            degraded = degraded or result.degraded
            if result.mode == "lexical":
                mode = "lexical"
            place = next((i for i, r in enumerate(result.ranked) if r.source.id == draft.id), None)
            margin = None
            if len(result.ranked) > 1:
                margin = round(result.ranked[0].score - result.ranked[1].score, 3)
            results.append(
                {
                    "question": question,
                    "abstention": result.abstention,
                    "abstention_code": result.abstention_code if result.abstention else None,
                    "draft_place": place,
                    "margin": margin,
                    "ranked": ranked,
                }
            )
        return {"routable": True, "degraded": degraded, "mode": mode, "results": results}

    async def plan(self, viewer: Viewer, needs: list[str], *, channel: str = "mcp") -> dict:
        """Route several sub-needs of one question at once and say which
        access paths to enable for the whole plan."""
        if not isinstance(needs, list) or not needs:
            raise InputError("needs must be a non-empty list of strings")
        if len(needs) > MAX_NEEDS:
            raise InputError(f"needs must hold at most {MAX_NEEDS} entries")
        for need in needs:
            check_text("needs[]", need)
        steps = []
        enable: list[dict] = []
        seen: set[tuple[str, str]] = set()
        # Every accepted need is routed: MAX_NEEDS is the one cap, so a plan
        # never drops parts of the question without saying so.
        for need in needs:
            routed = await self.route(viewer, need, k=3, channel=channel)
            steps.append({"need": need, **routed})
            if routed["results"]:
                for path in routed["results"][0]["access"]:
                    key = (path["via"], str(path.get("target")))
                    if path["via"] != VIA_NONE and key not in seen:
                        seen.add(key)
                        enable.append(path)
        return {"steps": steps, "enable": enable}

    def record_outcome(
        self,
        viewer: Viewer,
        need: str,
        source_id: str,
        outcome: str,
        better_source_id: str | None = None,
    ) -> dict:
        check_text("need", need)
        check_text("source_id", source_id, limit=MAX_ID_LEN)
        check_text("outcome", outcome, limit=MAX_ID_LEN)
        check_text("better_source_id", better_source_id, required=False, limit=MAX_ID_LEN)
        if outcome not in OUTCOMES:
            return {"error": "unknown_outcome", "allowed": list(OUTCOMES)}
        visible, acknowledged, disclosable = self._split(viewer)
        # Feedback about sources the caller cannot know is dropped silently
        # and answered like any other: the response must not confirm their
        # existence.
        if source_id in {s.id for s in visible}:
            better = better_source_id if better_source_id in disclosable else None
            self.telemetry.record_outcome(
                need=need,
                roles=viewer.roles or frozenset(),
                source_id=source_id,
                outcome=outcome,
                better_source_id=better,
            )
        return {"recorded": True}

    # -------------------------------------------------------------- directory
    def describe(self, viewer: Viewer, source_id: str) -> dict:
        check_text("source_id", source_id, limit=MAX_ID_LEN)
        source = self.store.get(source_id)
        roles = viewer.roles
        if source is None or (
            roles is not None
            and not source.visible_to(roles)
            and source.on_denied != ON_DENIED_ACKNOWLEDGE
        ):
            # Unknown and hidden are deliberately indistinguishable: the
            # existence of a hidden source is itself protected information.
            return {"error": "unknown_source", "source_id": source_id}
        if roles is not None and not source.visible_to(roles):
            return denied_stub(source)
        visible, _, disclosable = self._split(viewer)
        data = sanitize_manifest(source, disclosable, roles)
        if roles is not None and "uses" in data:
            # The same trimming find_agent applies: an agent bundling a hidden
            # source must not name it in its manifest either.
            reachable = _reachable_names(visible, roles)
            data["uses"] = [u for u in source.uses if u in reachable]
        data["stale"] = source.stale()
        return data

    def candidates(
        self, viewer: Viewer, questions: object = None, data_class: object = None
    ) -> dict:
        """The tool servers that may be offered to this person for a conversation
        of the given data class, the texts a caller's model chooses among them
        by, and the servers left out with their reason (see `candidates.py`).

        `questions` (up to MAX_QUESTIONS, newest last) never filter: they only
        order the candidates, by the word matcher, so that a caller that must
        cut the list can cut sensibly. No embedding call is made, and nothing
        is recorded in the telemetry — not the questions either."""
        if questions is None:
            asked: list[str] = []
        elif not isinstance(questions, list):
            raise InputError("questions must be a list of strings")
        elif len(questions) > MAX_QUESTIONS:
            raise InputError(f"questions must hold at most {MAX_QUESTIONS} entries")
        else:
            asked = [str(check_text("questions[]", q)) for q in questions]
        try:
            conversation_class = parse_class(data_class)
        except UnknownClassError as exc:
            raise UnprocessableInput(str(exc)) from exc
        as_of = self.store.as_of or datetime.now(UTC)
        return self._candidates.build(
            self.store,
            viewer.caller,
            questions=asked,
            data_class=conversation_class,
            as_of=_rfc3339(as_of),
        )

    def topics(self, viewer: Viewer) -> dict:
        visible, _, disclosable = self._split(viewer)
        return {
            "sources": [
                {
                    "source_id": source.id,
                    "system": source.system,
                    "kind": source.kind,
                    "coverage": source.coverage.split("\n")[0][:200],
                    "topics": [topic.label for topic in source.topics],
                    "access": sorted({p.via for p in source.visible_access(viewer.roles)}),
                    "not_covered_hint": (
                        visible_not_covered(source, disclosable)[0] if source.not_covered else None
                    ),
                    "stale": source.stale(),
                }
                for source in sorted(visible, key=lambda s: s.id)
                if source.kind in (KIND_SOURCE, KIND_REFERENCE)
            ],
            "agents": [
                {"agent_id": s.id, "name": s.system, "description": s.coverage}
                for s in sorted(visible, key=lambda s: s.id)
                if s.kind == KIND_AGENT
            ],
            "unmapped_servers": [s.system for s in self._unmapped(visible)],
        }

    # ---------------------------------------------------------------- access
    def describe_access(self, viewer: Viewer) -> dict:
        """The standard operation describe_access: the entries this account may read and
        that it may report outcomes; ids only, no titles or descriptions (kit V-05).

        Entries the account may only learn exist (`on_denied: acknowledge`) are not
        readable and stay out; the scope of the entries is there even when it is empty."""
        visible, _, _ = self._split(viewer)
        as_of = self.store.as_of or datetime.now(UTC)
        return {
            "scopes": [
                {
                    "resource_type": "source",
                    "ids_or_pattern": sorted(source.id for source in visible),
                    "rights": ["read"],
                },
                {"resource_type": "outcome_report", "ids_or_pattern": "*", "rights": ["write"]},
            ],
            "as_of": _rfc3339(as_of),
        }

    def check_access(self, viewer: Viewer, resources: object, right: object) -> dict:
        """The standard operation check_access: per asked entry, in the asked order,
        whether this account has `right` on it. Unknown, hidden and acknowledged entries
        are all `false`, indistinguishably; write and delete are never granted."""
        problem = check_access_input("check_access", {"resources": resources, "right": right})
        if problem is not None or not isinstance(resources, list):
            raise InputError(problem or "resources must be a list")
        readable: set[str] = set()
        if right == "read":
            visible, _, _ = self._split(viewer)
            readable = {source.id for source in visible}
        return {
            "results": [
                {
                    "type": resource["type"],
                    "id": resource["id"],
                    "allowed": len(resource["id"]) <= MAX_ID_LEN and resource["id"] in readable,
                }
                for resource in resources
            ]
        }

    def index_text(self, viewer: Viewer) -> str:
        """The compact topic index as plain text, small enough for a system
        prompt (layer 1 of the map)."""
        data = self.topics(viewer)
        lines = ["Knowledge sources available to you (ask find_knowledge_source for routes):"]
        for src in data["sources"]:
            topics = ", ".join(src["topics"][:5])
            line = f"- {src['system']} [{src['source_id']}]: {src['coverage']}"
            if topics:
                line += f" Topics: {topics}."
            hint = src["not_covered_hint"]
            if hint and hint.get("what"):
                line += f" Not here: {hint['what']}."
            if src["kind"] == KIND_REFERENCE:
                line += " No tool reaches it; name the location."
            lines.append(line)
        if data["agents"]:
            lines.append(
                "Agents to delegate to (find_agent): "
                + ", ".join(a["name"] for a in data["agents"])
            )
        if data["unmapped_servers"]:
            lines.append(
                "Connected but undescribed servers: " + ", ".join(data["unmapped_servers"])
            )
        return "\n".join(lines)


def _reachable_names(visible: list[Source], roles: frozenset[str] | None) -> set[str]:
    """Server names and entry ids a caller may learn exist: visible entries
    and the targets of the access paths they may use. An inventoried server
    carries the roles of the sources behind it, so a server that only serves
    hidden sources is not in here either."""
    names: set[str] = set()
    for source in visible:
        names.add(source.id)
        if source.kind == KIND_MCP:
            names.add(source.system)
        for path in source.visible_access(roles):
            if path.target:
                names.add(path.target)
    return names
