"""Which tool servers a person may be offered for a conversation.

The map says which servers may be offered for a person and for the class of a
conversation; each server still checks the person's token itself. The caller's
own model decides which of the offered servers a question needs. This module
answers the first half:

* `candidates`: one entry per server the person may be offered, with the text
  that model reads to choose among them (role-trimmed exactly as `describe`
  trims), the tools that remain for the conversation's class and the lowest
  class limit among them.
* `excluded`: servers left out, each with its reason: `class_too_high` (no tool
  of the server may receive the conversation's data class) or `no_access`
  (the person lacks the role; only the servers `describe` acknowledges to this
  person as existing, never more).

Servers hidden from the person appear in neither list: they stay as
indistinguishable from unknown ones as in `describe`.

The questions the caller may send never filter anything. They only order the
candidates (word matcher over the entries the person may see, never an
embedding call), so that a caller that must cut the list can cut at a sensible
place. Without questions the order is the server id.

Class comparison (kit data-classes contract): `data_class_max` of an operation
is the highest class it can carry, and a value above that limit is refused as
`class_exceeded`. Every operation counts, whatever its effect. With a
conversation class given, a tool whose limit is below it is not listed, and a
server is excluded as `class_too_high` only when no tool is left. `max_class`
of a candidate is the LOWEST limit among its remaining tools: the class up to
which everything listed is usable. A tool without a known limit is kept (the
platform treats an undeclared class as the highest) but its entry says
`class_checked: false`; what to do with such entries is for the caller to
decide.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime

from papaia_kit import data_classes
from papaia_kit.data_classes import UnknownDataClassError

from auth.models import Caller
from mapstore.loader import MapStore, Snapshot
from mapstore.models import (
    KIND_MCP,
    KIND_REFERENCE,
    KIND_SOURCE,
    VIA_MCP,
    VIA_RAG,
    AccessPath,
    Source,
    first_server,
    tools_of,
)
from rbac import disclosable_ids, split_by_visibility, visible_not_covered
from routing.words import WordMatcher

# Questions per request, newest last. A turn needs the last few, not the history.
MAX_QUESTIONS = 3

# Length budget of one candidate's `text`, in characters, the newline between
# lines included. Space is given in this order: coverage (every source of the
# server gets a share; at most COVERAGE_SHARE of the budget), then the "not
# covered" notes (one line per distinct target server first, long notes
# clipped before any is dropped), then topics, then the example questions. A
# server of very many sources can still exceed what its notes need; then the
# notes of the last sources are the ones that give way, never the examples
# before them.
TEXT_BUDGET = 1600
COVERAGE_SHARE = 0.4
TOPICS_SHARE = 0.5  # of what is left after coverage and the "not covered" notes
UNIT_LIMIT = 240
MIN_CLIP = 24
MIN_COVERAGE_UNIT = 40
MAX_SYNONYMS = 8

REASON_CLASS_TOO_HIGH = "class_too_high"
REASON_NO_ACCESS = "no_access"
ABSTAIN_NO_VISIBLE = "no_visible_sources"

# Weight of an older question against the newest: the newest counts fully.
_QUESTION_DECAY = 0.75


class UnknownClassError(ValueError):
    """The data class of the request is not a class of the platform scale."""


@dataclass
class _Server:
    id: str
    sources: list[Source] = field(default_factory=list)
    paths: list[AccessPath] = field(default_factory=list)
    inventory: Source | None = None


@dataclass(frozen=True)
class _Tool:
    name: str
    effect: str
    limit: str | None  # class id, None when unknown


@dataclass(frozen=True)
class _Note:
    what: str
    pointer: str
    targets: frozenset[str]


def parse_class(value: object) -> str | None:
    """The class id of a request value; None when none was sent."""
    if value is None:
        return None
    try:
        return data_classes.parse(value).id
    except UnknownDataClassError as exc:
        raise UnknownClassError("data_class is not a class of the platform scale") from exc


def _limit(value: object) -> str | None:
    try:
        return data_classes.parse(value).id
    except UnknownDataClassError:
        return None


def tools_of_server(server: Source | None) -> list[_Tool]:
    """Every operation of an inventoried server, whatever its effect, with its
    class limit (None when the value is not a class of the scale)."""
    if server is None:
        return []
    operations = server.raw.get("operations")
    if not isinstance(operations, list):
        return []
    tools = [
        _Tool(str(op["name"]), str(op.get("effect", "")), _limit(op.get("data_class_max")))
        for op in operations
        if isinstance(op, dict) and op.get("name")
    ]
    return sorted(tools, key=lambda t: t.name)


def _targets(paths: Iterable[AccessPath]) -> dict[str, list[AccessPath]]:
    """Servers reached over `paths` (MCP and search-index paths), with the
    paths that reach each."""
    reached: dict[str, list[AccessPath]] = {}
    for path in paths:
        if path.via in (VIA_MCP, VIA_RAG) and path.target:
            reached.setdefault(path.target, []).append(path)
    return reached


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: max(limit - 1, 0)]
    if " " in cut[limit // 2 :]:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:.") + "…"


def _line(label: str, units: Sequence[str], room: int, sep: str, *, force: bool = False) -> str:
    """`label: unit<sep>unit…` with as many whole units as fit in `room`
    characters (the newline counts). With `force`, a first unit that does not
    fit is cut instead of dropped."""
    head = f"{label}: "
    kept: list[str] = []
    used = len(head) + 1
    for unit in units:
        extra = len(unit) + (len(sep) if kept else 0)
        if used + extra > room:
            break
        kept.append(unit)
        used += extra
    if not kept and force and units:
        space = room - len(head) - 1
        if space >= 20:
            kept = [_clip(units[0], space)]
    return head + sep.join(kept) if kept else ""


def _notes_line(notes: Sequence[_Note], room: int, sep: str = "; ") -> str:
    """The "Not covered" line. A note whose target server no other chosen note
    names comes first; a note that does not fit whole is clipped (its pointer
    stays) before it is dropped."""
    head = "Not covered: "
    if not notes or room <= len(head) + 1 + MIN_CLIP:
        return ""
    seen: set[str] = set()
    first: list[int] = []
    rest: list[int] = []
    for index, note in enumerate(notes):
        fresh = note.targets - seen
        seen |= note.targets
        (first if fresh or not note.targets else rest).append(index)
    chosen: dict[int, str] = {}
    used = len(head) + 1
    # Notes that name a server of their own share the room evenly when they do
    # not all fit whole, so that the first ones do not use it up.
    whole = sum(len(_clip(n.what, UNIT_LIMIT)) + len(n.pointer) + len(sep) for n in notes)
    cap = UNIT_LIMIT
    if used + whole > room and first:
        pointers = sum(len(notes[i].pointer) + len(sep) for i in first)
        cap = max(MIN_CLIP, min(UNIT_LIMIT, (room - used - pointers) // len(first)))

    def take(index: int) -> None:
        nonlocal used
        note = notes[index]
        unit = _clip(note.what, cap if index in first else UNIT_LIMIT) + note.pointer
        glue = len(sep) if chosen else 0
        if used + glue + len(unit) > room:
            space = room - used - glue - len(note.pointer)
            if space < MIN_CLIP:
                return
            unit = _clip(note.what, space) + note.pointer
        chosen[index] = unit
        used += glue + len(unit)

    for index in first + rest:
        take(index)
    return head + sep.join(chosen[i] for i in sorted(chosen)) if chosen else ""


def render_text(
    covers: Sequence[str],
    topics: Sequence[str],
    notes: Sequence[_Note],
    examples: Sequence[str],
    budget: int = TEXT_BUDGET,
) -> str:
    """The text a caller's model reads for one server, at most `budget`
    characters. Lines, in reading order: coverage, topics with synonyms, what
    is not covered, example questions. Space is given in another order:
    coverage (at most COVERAGE_SHARE; every source gets a share), then the
    "not covered" notes, then topics, then the examples."""
    cover_room = int(budget * COVERAGE_SHARE)
    if len(covers) > 1:
        share = max(MIN_COVERAGE_UNIT, (cover_room - 10) // len(covers) - 3)
        covers = [_clip(c, share) for c in covers]
    cover_line = _line("Covers", covers, cover_room, " | ", force=True)
    left = budget - (len(cover_line) + 1 if cover_line else 0)
    not_line = _notes_line(notes, left)
    left -= len(not_line) + 1 if not_line else 0
    topic_line = _line("Topics", topics, int(left * TOPICS_SHARE), "; ")
    left -= len(topic_line) + 1 if topic_line else 0
    example_line = _line("Example questions", examples, left, " | ")
    return "\n".join(ln for ln in (cover_line, topic_line, not_line, example_line) if ln)


def _round_robin(lists: Sequence[Sequence[str]]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for index in range(max((len(items) for items in lists), default=0)):
        for items in lists:
            if index < len(items):
                text = _clip(items[index], UNIT_LIMIT)
                if text and text.lower() not in seen:
                    seen.add(text.lower())
                    merged.append(text)
    return merged


class Candidates:
    """Builds the candidate list; holds the word matcher's cache."""

    def __init__(self) -> None:
        self._words = WordMatcher()

    def build(
        self,
        store: MapStore,
        caller: Caller | None,
        *,
        questions: Sequence[str] = (),
        data_class: str | None = None,
        format_as_of: Callable[[datetime | None], str],
    ) -> dict:
        # One read of the map: entries, limits state and load time agree.
        store = store.snapshot()
        roles = None if caller is None else caller.roles
        visible, acknowledged = split_by_visibility(store, caller)
        visible = sorted(visible, key=lambda s: s.id)
        disclosable = disclosable_ids(visible, acknowledged)

        # Catalog ids of the whole inventory: an entry with one of these ids
        # declares that server even without an access path naming it.
        catalog_ids = _catalog_ids(store)
        servers = self._servers(visible, roles, catalog_ids)
        excluded: list[dict] = []

        # Exactly what `describe` acknowledges: entries that exist for this
        # person as a stub. A server is named only through such a stub of its
        # own inventory entry, never through the paths of other entries.
        for stub in acknowledged:
            target = first_server(stub.access) if stub.kind == KIND_MCP else None
            if target and target not in servers:
                excluded.append({"server_id": target, "reason": REASON_NO_ACCESS})

        scores = self._scores(questions, servers, visible)
        plans: dict[str, tuple[list[_Tool], int]] = {}
        blocked: set[str] = set()
        for server in servers.values():
            kept, withheld = self._tools_for(server, data_class)
            if withheld and not kept:
                excluded.append({"server_id": server.id, "reason": REASON_CLASS_TOO_HIGH})
                blocked.add(server.id)
            else:
                plans[server.id] = (kept, withheld)
        offered: list[tuple[float, str, dict]] = []
        for server in servers.values():
            if server.id in blocked:
                continue
            kept, withheld = plans[server.id]
            entry = self._entry(
                server, kept, withheld, data_class, store, roles, disclosable, blocked, catalog_ids
            )
            offered.append((scores.get(server.id, 0.0), server.id, entry))
        offered.sort(key=lambda item: (-item[0], item[1]))
        excluded = sorted(
            {(e["reason"], e["server_id"]) for e in excluded}
        )
        entries = [entry for _, _, entry in offered]

        result: dict = {
            "candidates": entries,
            "excluded": [{"server_id": sid, "reason": reason} for reason, sid in excluded],
            "class_checked": data_class is not None and all(e["class_checked"] for e in entries),
            # Where the tool limits come from: "catalog", "none" (no catalog
            # configured), "invalid" (configured, but no valid version read) or
            # "stale" (the last valid version, the file is broken or gone since).
            "limits": store.limits,
            "map_hash": _map_hash(visible),
            "as_of": format_as_of(store.as_of),
        }
        if not entries and not excluded:
            result["abstention_code"] = ABSTAIN_NO_VISIBLE
        return result

    # ------------------------------------------------------------- servers
    @staticmethod
    def _servers(
        visible: list[Source], roles: frozenset[str] | None, catalog_ids: frozenset[str]
    ) -> dict[str, _Server]:
        servers: dict[str, _Server] = {}
        for source in visible:
            if source.kind == KIND_SOURCE:
                targets = _targets(source.visible_access(roles))
                if source.id in catalog_ids:
                    targets.setdefault(source.id, [])  # a shared id, no path needed
                for target, paths in targets.items():
                    server = servers.setdefault(target, _Server(target))
                    server.sources.append(source)
                    server.paths.extend(paths)
            elif source.kind == KIND_MCP:
                target = first_server(source.visible_access(roles))
                if target:
                    server = servers.setdefault(target, _Server(target))
                    if server.inventory is None:
                        server.inventory = source
        # A server is offered because a visible entry describes it or because
        # the inventory knows it and nothing declared reaches it. One that is
        # reached only through entries this person cannot see is not there.
        return {
            sid: server
            for sid, server in servers.items()
            if server.sources or (server.inventory is not None and server.inventory.undeclared)
        }

    # --------------------------------------------------------------- tools
    @staticmethod
    def _tools_for(server: _Server, data_class: str | None) -> tuple[list[_Tool], int]:
        """The tools that remain for the conversation's class, and how many
        were dropped for it."""
        tools = tools_of_server(server.inventory)
        if not data_class:
            return tools, 0
        kept = [
            t for t in tools if t.limit is None or not data_classes.exceeds(data_class, t.limit)
        ]
        return kept, len(tools) - len(kept)

    # --------------------------------------------------------------- order
    def _scores(
        self, questions: Sequence[str], servers: dict[str, _Server], visible: list[Source]
    ) -> dict[str, float]:
        if not questions:
            return {}
        scored: dict[str, Source] = {}
        for server in servers.values():
            for source in server.sources:
                scored[source.id] = source
            if server.inventory is not None and server.inventory.undeclared:
                scored[server.inventory.id] = server.inventory
        # Word rarity is counted over the entries this person may see only, so
        # that entries they cannot see never move the order.
        population = [
            s
            for s in visible
            if s.kind in (KIND_SOURCE, KIND_REFERENCE) or (s.kind == KIND_MCP and s.undeclared)
        ]
        ordered = [scored[key] for key in sorted(scored)]
        by_source: dict[str, float] = {key: 0.0 for key in scored}
        for position, question in enumerate(questions):
            weight = _QUESTION_DECAY ** (len(questions) - 1 - position)
            result = self._words.scores(question, ordered, population=population)
            for key, value in result.items():
                by_source[key] = max(by_source[key], weight * value)
        scores: dict[str, float] = {}
        for server in servers.values():
            ids = [s.id for s in server.sources]
            if server.inventory is not None and server.inventory.id in by_source:
                ids.append(server.inventory.id)
            scores[server.id] = round(max((by_source[i] for i in ids), default=0.0), 6)
        return scores

    # --------------------------------------------------------------- entry
    def _entry(
        self,
        server: _Server,
        tools: list[_Tool],
        withheld: int,
        data_class: str | None,
        store: Snapshot,
        roles: frozenset[str] | None,
        disclosable: set[str],
        blocked: set[str],
        catalog_ids: frozenset[str],
    ) -> dict:
        inventory = server.inventory
        remaining = {t.name for t in tools}
        # An entry whose recommended tools on this server are all withheld for the
        # class no longer describes the server for this conversation.
        described = [
            source
            for source in server.sources
            if not (
                withheld
                and (named := _tool_names(source, server.id, roles))
                and not remaining.intersection(named)
            )
        ]
        if described:
            names = list(tools_of(path for s in described for path in _paths(s, server.id, roles)))
        else:
            names = list(tools_of(inventory.visible_access(roles))) if inventory else []
        if tools:
            names = [n for n in names if n in remaining]
        limits = [t.limit for t in tools if t.limit is not None]
        entry: dict = {
            "server_id": server.id,
            "source_ids": [s.id for s in described],
            "system": inventory.system if inventory is not None else server.id,
            "text": self._text(
                replace(server, sources=described),
                names or [t.name for t in tools],
                store,
                roles,
                disclosable,
                blocked,
                catalog_ids,
                entries_withheld=bool(server.sources) and not described,
            ),
            "key_tools": names,
            "tools": [
                {"name": t.name, "effect": t.effect, **({"max_class": t.limit} if t.limit else {})}
                for t in tools
            ],
            "tools_withheld": withheld,
            # Checked only when a class was given and every tool has a known limit.
            "class_checked": bool(data_class) and bool(tools) and len(limits) == len(tools),
        }
        if limits:
            entry["max_class"] = min(limits, key=lambda c: data_classes.parse(c).rank)
        # Also when entries reach the server but all of them are about tools
        # withheld for the class: for this conversation nothing describes what
        # is left, and a caller that holds back unverified servers must see it.
        if not described:
            entry["unverified"] = True
        return entry

    def _text(
        self,
        server: _Server,
        names: list[str],
        store: Snapshot,
        roles: frozenset[str] | None,
        disclosable: set[str],
        blocked: set[str],
        catalog_ids: frozenset[str],
        *,
        entries_withheld: bool,
    ) -> str:
        described = server.sources
        if not described:
            inventory = server.inventory
            if inventory is None:  # pragma: no cover - a server has a source or an entry
                return ""
            unit = f"{inventory.system}: {inventory.coverage}".rstrip(": ")
            if names:
                unit += f". Tools: {', '.join(names)}"
            if entries_withheld:
                unit += (
                    ". What the map says about this server concerns tools withheld for this "
                    "conversation's class; judge it by its name and remaining tools."
                )
            else:
                unit += ". The map does not describe this server; judge it by its name and tools."
            return render_text([_clip(unit, UNIT_LIMIT * 2)], [], [], [])

        several = len(described) > 1
        covers = [
            _clip(
                f"{s.system}: {s.coverage}" if several and s.coverage else (s.coverage or s.system),
                UNIT_LIMIT * 2,
            )
            for s in described
        ]
        topics: list[str] = []
        seen_topics: set[str] = set()
        for s in described:
            for topic in s.topics:
                key = topic.label.lower()
                if not topic.label or key in seen_topics:
                    continue
                seen_topics.add(key)
                synonyms = ", ".join(topic.synonyms[:MAX_SYNONYMS])
                label = f"{topic.label} ({synonyms})" if synonyms else topic.label
                topics.append(_clip(label, UNIT_LIMIT))
        notes: list[_Note] = []
        seen_notes: set[str] = set()
        for s in described:
            for note in visible_not_covered(s, disclosable):
                what = " ".join(str(note["what"]).split())
                if not what:
                    continue
                pointer, targets = self._pointer(
                    note["instead"], store, roles, blocked, catalog_ids
                )
                if targets == frozenset({server.id}):
                    continue  # it points back here: nothing to redirect
                unit = what + pointer
                if unit.lower() not in seen_notes:
                    seen_notes.add(unit.lower())
                    notes.append(_Note(what, pointer, targets))
        examples = _round_robin([s.example_queries for s in described])
        return render_text(covers, topics, notes, examples)

    @staticmethod
    def _pointer(
        instead: str | None,
        store: Snapshot,
        roles: frozenset[str] | None,
        blocked: set[str],
        catalog_ids: frozenset[str],
    ) -> tuple[str, frozenset[str]]:
        """Where to look instead, named only when the person may know the
        target exists (the pointer is already trimmed by `visible_not_covered`)
        and its servers are not left out for this conversation's class."""
        target = store.get(instead) if instead else None
        if target is None:
            return "", frozenset()
        if roles is not None and not target.visible_to(roles):
            return f" -> {target.system} (needs another role)", frozenset()
        servers = set(_targets(target.visible_access(roles)))
        if target.kind == KIND_SOURCE and target.id in catalog_ids:
            servers.add(target.id)
        reached = sorted(servers)
        if reached and set(reached) <= blocked:
            return "", frozenset()  # it lives only on servers left out for the class
        reached = [r for r in reached if r not in blocked]
        where = f" [server: {', '.join(reached)}]" if reached else ""
        return f" -> {target.system}{where}", frozenset(reached)


def _catalog_ids(store: Snapshot) -> frozenset[str]:
    """The catalog ids of the inventoried servers."""
    return frozenset(
        target
        for source in store.sources.values()
        if source.kind == KIND_MCP and (target := first_server(source.access))
    )


def _paths(source: Source, server_id: str, roles: frozenset[str] | None) -> list[AccessPath]:
    return _targets(source.visible_access(roles)).get(server_id, [])


def _tool_names(source: Source, server_id: str, roles: frozenset[str] | None) -> set[str]:
    return {tool for path in _paths(source, server_id, roles) for tool in path.key_tools}


def _map_hash(visible: Sequence[Source]) -> str:
    """Hash over the entries this person may see (id and content hash): it
    changes when what a caller offered earlier may have changed. Entries the
    person cannot see do not enter it."""
    digest = hashlib.sha256()
    for source in sorted(visible, key=lambda s: s.id):
        digest.update(f"{source.id}\x1f{source.content_hash}\x1e".encode())
    return "sha256:" + digest.hexdigest()
