"""Data model of the knowledge map, as rendered by the platform.

The map is read-only input to this server: the renderer (or any other
generator) writes `index.yaml` plus one manifest per entry under
`manifests/`. Manual edits are overrides applied at render time — the server
never writes to the map directory.

An entry has a *kind*:

source     a knowledge source — where information lives (the default)
reference  a place where information lives that no assistant can reach (a
           file share without a connector, a paper archive): routing to it
           tells the caller to name the location instead of calling a tool
mcp        a connected MCP server — an access path, inventoried from the platform
           catalog (`mapstore.catalog`). Only routable while no source declares it
           (`undeclared`): then it is the only hint that something might know
agent      an agent — a delegation target bundling access paths and
           instructions, reachable in the chat client or over Agent2Agent

One source can be reachable over several access paths at once (the wiki live
over its MCP server AND as a snapshot in the RAG index): each path says what
it is best for, so the caller picks the right one per need instead of the map
duplicating the source.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

# How an entry behaves for callers whose roles do not grant it.
# hidden      — the entry does not exist in any response (default: the mere
#               existence of a source can be sensitive information).
# acknowledge — responses may say that a source exists and which role it
#               requires, without any content description. For sources whose
#               existence is common knowledge this beats a confusing miss.
ON_DENIED_HIDDEN = "hidden"
ON_DENIED_ACKNOWLEDGE = "acknowledge"

KIND_SOURCE = "source"
KIND_REFERENCE = "reference"
KIND_MCP = "mcp"
KIND_AGENT = "agent"
KINDS = (KIND_SOURCE, KIND_REFERENCE, KIND_MCP, KIND_AGENT)

# Access path types. `none` is what a reference carries: the location exists,
# no tool reaches it.
VIA_MCP = "mcp"
VIA_RAG = "rag"
VIA_A2A = "a2a"
VIA_NONE = "none"
VIAS = (VIA_MCP, VIA_RAG, VIA_A2A, VIA_NONE)

# Handling label: the only governance data the renderer passes into a
# manifest. It is a transparency label for callers — informational, never an
# access decision; enforcement lives in the target systems. Anything outside
# these enums is dropped, so a manifest cannot smuggle free text (or
# instructions) to the model through this field.
CLASSIFICATIONS = ("public", "internal", "confidential", "strictly_confidential", "unclassified")
PERSONAL_DATA = ("none", "ordinary", "special", "criminal", "unknown")

# Manifest keys that carry governance data. Governance metadata lives in the
# operator's governance file and never reaches this server's responses; should
# a manifest carry it anyway, these keys — and any key starting with
# `governance` — are stripped from every serialised view. `handling` is
# rebuilt from its validated form. `chat_menu`, `static_credentials` and
# `model` are wiring facts the renderer keeps for its own findings.
GOVERNANCE_KEYS = frozenset(
    {
        "handling",
        "classification",
        "personal_data",
        "data_subjects",
        "ropa_ref",
        "exceptions",
        "chat_menu",
        "static_credentials",
        "model",
    }
)


def is_governance_key(key: object) -> bool:
    return isinstance(key, str) and (key in GOVERNANCE_KEYS or key.startswith("governance"))


@dataclass(frozen=True)
class Handling:
    classification: str
    personal_data: str

    def to_dict(self) -> dict[str, str]:
        return {"classification": self.classification, "personal_data": self.personal_data}


def parse_handling(value: Any) -> Handling | None:
    """A handling label only when both fields are present and enum-valid;
    anything else (free text, nested data, extra keys) yields no label."""
    if not isinstance(value, dict):
        return None
    classification = value.get("classification")
    personal_data = value.get("personal_data")
    if classification not in CLASSIFICATIONS or personal_data not in PERSONAL_DATA:
        return None
    return Handling(classification=classification, personal_data=personal_data)


@dataclass(frozen=True)
class NotCovered:
    what: str
    instead: str | None = None


@dataclass(frozen=True)
class Topic:
    id: str
    label: str
    synonyms: tuple[str, ...] = ()


@dataclass(frozen=True)
class AccessPath:
    """One way to reach a source.

    `target` names what the caller connects to: the MCP server name for `mcp`
    and `rag` (a RAG index is reached through its search server), the Agent
    Card URL or agent id for `a2a`. Paths may narrow visibility further with
    their own `required_roles` — a snapshot index readable by more roles than
    the live system is a common, deliberate setup."""

    via: str
    target: str | None = None
    key_tools: tuple[str, ...] = ()
    collection: str | None = None
    skills: tuple[str, ...] = ()
    best_for: str = ""
    freshness: str = ""
    location: str = ""
    note: str = ""
    required_roles: tuple[str, ...] = ()

    def visible_to(self, roles: frozenset[str]) -> bool:
        return not self.required_roles or bool(roles.intersection(self.required_roles))

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"via": self.via}
        for key in ("target", "collection", "best_for", "freshness", "location", "note"):
            value = getattr(self, key)
            if value:
                data[key] = value
        if self.key_tools:
            data["key_tools"] = list(self.key_tools)
        if self.skills:
            data["skills"] = list(self.skills)
        return data


def first_server(paths: Iterable[AccessPath]) -> str | None:
    """First MCP-reachable target among `paths` — the v0.1 single-path view.

    Callers pass the paths a viewer may use, not all of an entry's paths: a
    path's own `required_roles` must hide its target and tools as well."""
    for path in paths:
        if path.via in (VIA_MCP, VIA_RAG) and path.target:
            return path.target
    return None


def tools_of(paths: Iterable[AccessPath]) -> tuple[str, ...]:
    """The key tools of `paths`, in order, without duplicates."""
    tools: list[str] = []
    for path in paths:
        tools.extend(t for t in path.key_tools if t not in tools)
    return tuple(tools)


@dataclass(frozen=True)
class Source:
    id: str
    system: str
    kind: str = KIND_SOURCE
    coverage: str = ""
    description_human: str = ""
    topics: tuple[Topic, ...] = ()
    not_covered: tuple[NotCovered, ...] = ()
    example_queries: tuple[str, ...] = ()
    counter_examples: tuple[str, ...] = ()
    access: tuple[AccessPath, ...] = ()
    required_roles: tuple[str, ...] = ()
    # Inventoried servers only: one entry per declared entry that reaches the
    # server, each a tuple of role sets that must ALL be satisfied (the entry's
    # and the path's). The server is visible when any one of them is.
    # `required_roles` then holds the union of the names, for display.
    role_grants: tuple[tuple[tuple[str, ...], ...], ...] = ()
    on_denied: str = ON_DENIED_HIDDEN
    source_of_truth_for: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    owner: str = ""
    # Inventoried MCP servers no source declares; routable as a last hint.
    undeclared: bool = False
    # Agents: the access paths (MCP server names) they bundle, and when a
    # caller should delegate to them instead of answering itself.
    uses: tuple[str, ...] = ()
    delegate_when: str = ""
    handling: Handling | None = None
    content_hash: str = ""
    generated_at: datetime | None = None
    valid_until: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def mcp_server(self) -> str | None:
        """First MCP-reachable target over ALL paths, unrestricted — for the
        renderer-facing and admin views only. Caller-facing responses use
        `first_server(source.visible_access(roles))`."""
        return first_server(self.access)

    @property
    def key_tools(self) -> tuple[str, ...]:
        """Key tools over ALL paths, unrestricted — see `mcp_server`."""
        return tools_of(self.access)

    @property
    def reachable(self) -> bool:
        return any(path.via != VIA_NONE for path in self.access) or self.kind in (
            KIND_MCP,
            KIND_AGENT,
        )

    def stale(self, now: datetime | None = None) -> bool:
        if self.valid_until is None:
            return False
        return (now or datetime.now(UTC)) > self.valid_until

    def visible_to(self, roles: frozenset[str]) -> bool:
        if self.role_grants:
            return any(
                all(roles.intersection(role_set) for role_set in grant)
                for grant in self.role_grants
            )
        if not self.required_roles:
            return True
        return bool(roles.intersection(self.required_roles))

    def visible_access(self, roles: frozenset[str] | None) -> list[AccessPath]:
        """Access paths this caller may use; None means unrestricted (admin
        views)."""
        if roles is None:
            return list(self.access)
        return [path for path in self.access if path.visible_to(roles)]

    def routing_text(self) -> str:
        """The enriched document the router scores against — a plain
        concatenation: weighted embedding mixes have not earned their
        complexity over this in evaluations."""
        parts: list[str] = [self.system, self.coverage, self.description_human]
        for topic in self.topics:
            parts.append(topic.label)
            parts.extend(topic.synonyms)
        parts.extend(self.example_queries)
        if self.kind == KIND_AGENT:
            parts.append(self.delegate_when)
        if self.undeclared:
            # An undeclared server has nothing but its tool names to go on.
            parts.extend(self.key_tools)
        return "\n".join(p for p in parts if p)
