"""Data model of the knowledge map, as rendered by the platform.

The map is read-only input to this server: the renderer (or any other
generator) writes `index.yaml` plus one manifest per source under
`manifests/`. Manual edits are overrides applied at render time — the server
never writes to the map directory.
"""

from __future__ import annotations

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
class Source:
    id: str
    system: str
    coverage: str = ""
    description_human: str = ""
    topics: tuple[Topic, ...] = ()
    not_covered: tuple[NotCovered, ...] = ()
    example_queries: tuple[str, ...] = ()
    counter_examples: tuple[str, ...] = ()
    key_tools: tuple[str, ...] = ()
    mcp_server: str | None = None
    required_roles: tuple[str, ...] = ()
    on_denied: str = ON_DENIED_HIDDEN
    source_of_truth_for: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    owner: str = ""
    content_hash: str = ""
    generated_at: datetime | None = None
    valid_until: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def stale(self, now: datetime | None = None) -> bool:
        if self.valid_until is None:
            return False
        return (now or datetime.now(UTC)) > self.valid_until

    def visible_to(self, roles: frozenset[str]) -> bool:
        if not self.required_roles:
            return True
        return bool(roles.intersection(self.required_roles))

    def routing_text(self) -> str:
        """The enriched document the router scores against — a plain
        concatenation: weighted embedding mixes have not earned their
        complexity over this in evaluations."""
        parts: list[str] = [self.system, self.coverage, self.description_human]
        for topic in self.topics:
            parts.append(topic.label)
            parts.extend(topic.synonyms)
        parts.extend(self.example_queries)
        return "\n".join(p for p in parts if p)
