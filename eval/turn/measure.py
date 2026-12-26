"""Measures how well methods pick tool servers for an employee's question.

The scenario is synthetic (see README.md in this directory). Methods run on text variants, each
on the same candidate servers per question:

- wordsearch: the word search of the workplace (`search`), no model.
- model: the workplace's request and reply reader (`choice.request`, `choice.read`), sent to an
  OpenAI-compatible chat endpoint.
- map: this repository's routing engine ranks the entries of a map directory; ranked sources are
  turned into servers through their access path targets.
- map-embed: the same engine with its embedding scorer, embedding through a gateway as the
  product's `ApiEmbedder` does (every answer cached on disk).
- map-0.4.0: the engine and embedder of the 0.4.0 line before the word matcher (hashed bag-of-tokens fallback), run
  unchanged in a separate process from an export of that revision.
- map-embed>model: the map with embeddings picks up to three candidates, the workplace's model
  choice decides among them.

Variants: bare-de (German title, description, tool names), bare-en (the same in English) and
described (texts composed from the manifests of map/; for the map the directory map/).

From src/:

    uv run --frozen python ../eval/turn/measure.py --workplace-root <checkout of the workplace>

One objective, declared in advance and the same for every tuned arm: the mean of `need: exact`
(exact pick among questions that expect a server) and `no tool: alone` (nothing picked among
questions that expect none). The word search with a floor tunes only its floor (its own cut is
kept); the map tunes a floor and a cut. Parameters are tuned on the tune split (`dev`) only;
other splits are scored only when asked for with --report-split.
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import hashlib
import importlib.util
import io
import json
import math
import os
import random
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
SRC = HERE.parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import httpx  # noqa: E402
import yaml  # noqa: E402

from config import Settings  # noqa: E402
from mapstore.loader import MapStore  # noqa: E402
from mapstore.models import (  # noqa: E402
    KIND_MCP,
    KIND_REFERENCE,
    KIND_SOURCE,
    VIA_MCP,
    VIA_RAG,
    AccessPath,
    Source,
)
from routing.embedder import Embedder, build_embedder  # noqa: E402
from routing.engine import RoutingEngine  # noqa: E402
from routing.scoring import EmbeddingScorer  # noqa: E402

VARIANTS = ("bare-de", "bare-en", "described")
METHODS = (
    "wordsearch",
    "model",
    "map",
    "map-embed",
    "map-0.4.0",
    "map>model",
    "map-embed>model",
    "map-embed-prefixed",
    "map-embed-prefixed>model",
)
# Arms that run on a subset of the variants only (intersected with --variants).
ARM_VARIANTS = {
    "model": ("bare-de", "described"),
    "map-embed": ("described", "bare-de"),
    "map-0.4.0": ("described", "bare-de"),
    "map>model": ("described",),
    "map-embed>model": ("described",),
    "map-embed-prefixed": ("described", "bare-de"),
    "map-embed-prefixed>model": ("described",),
}
# Floors of the embedding arms: cosines of the embedding model lie high and close together.
EMBED_FLOOR_GRID = tuple(round(0.40 + 0.01 * i, 2) for i in range(56))  # 0.40 .. 0.95
# Pairs that are always printed (more with --compare).
DEFAULT_COMPARE = (
    "model/described:model/bare-de",
    "map-embed/described:map/described",
    "map/described:map-0.4.0/described",
    "map-embed>model/described:model/described",
    "map-embed-prefixed/described:map-embed/described",
    "model/described:wordsearch/bare-de",
    "map-embed-prefixed>model/described:map-embed>model/described",
    "map>model/described:model/described",
    "map+default/described:map-0.4.0/described",
)
QUERY_PREFIX = "search_query: "
DOCUMENT_PREFIX = "search_document: "
CACHE_ROOT = Path("/tmp/km-measure-cache")
# The 0.4.0 line before the word matcher. A commit, not the release branch: the branch moves on,
# and the arm would then compare this engine with itself.
OLD_REF = "6e1eedfd492e1e1e4efb81656d317934c148a2b8"
# Candidates the embedding map hands to the model in `map-embed>model`.
HANDOVER = 3  # the same as MAX_PICKS, which `MapArm.decide` cuts at
# Derived from the word search; they run with it.
WS_FLOOR = "wordsearch+floor"
WS_TOP1 = "wordsearch+top1"
# The workplace's own cut: a server is kept when it scores at least this share of the best one. The
# workplace's search does not expose it as a name (it is a literal in `search`), so it is stated
# here; a self-check in `main` compares our scores with `search` at floor 0 and this cut.
WS_CUT = 0.6
# Raw units of the workplace's search: the summed rarity of the words a server shares with the
# question. Same number of values as FLOOR_GRID: every tuned arm gets the same grid size.
WS_FLOOR_GRID = (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5, 6.0, 7.0, 8.0)
BOOTSTRAPS = 2000
MAP_DIRS = {"bare-de": "map-bare", "bare-en": "map-bare-en", "described": "map"}
# The one reference every arm is compared with: today's product behaviour.
REFERENCE_ARM = "wordsearch/bare-de"
OBJECTIVE = "mean of `need: exact` and `no tool: alone`"
# The text variant of the word search without the negative notes ("not here / instead").
NO_NEG = "described-no-neg"
DEFAULT_PROFILE = "employee"
# Same as the workplace: servers picked per question, earlier questions that go with the last.
MAX_PICKS = 3
EARLIER = 2
# What an installation gets out of the box: the engine's floors (with and without an embedder) and
# the number of results the service returns by default.
SHIPPED_FLOORS = (Settings.abstention_threshold, Settings.lexical_abstention_threshold)
SHIPPED_K = Settings.default_k
# The engine's default (config.Settings.ambiguity_margin); it only matters for the source-of-truth
# tiebreak among near-equal scores.
AMBIGUITY_MARGIN = 0.05
FLOOR_GRID = (0.0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.7, 0.8)
CUT_GRID = (0.0, 0.5, 0.6, 0.7, 0.8, 0.9)


# --------------------------------------------------------------------------- data


@dataclass(frozen=True)
class Server:
    key: str
    title: dict[str, str]
    description: dict[str, str]
    tools: tuple[str, ...]


@dataclass
class Scenario:
    servers: dict[str, Server]
    sources: list[dict[str, Any]]
    profiles: dict[str, frozenset[str]]

    def usable(self, profile: str) -> list[str]:
        """Servers with at least one source behind them that the profile's roles can see."""
        roles = self.profiles[profile]
        found: set[str] = set()
        for source in self.sources:
            needed = source.get("required_roles") or []
            if needed and not roles.intersection(needed):
                continue
            found.update(reach["server"] for reach in source.get("reach") or [])
        return [key for key in self.servers if key in found]

    def servers_of_sources(self, ids: list[str]) -> set[str]:
        found: set[str] = set()
        for source in self.sources:
            if source["id"] in ids:
                found.update(reach["server"] for reach in source.get("reach") or [])
        return found


def load_scenario(directory: Path) -> Scenario:
    data = yaml.safe_load((directory / "scenario.yaml").read_text(encoding="utf-8"))
    servers = {
        s["key"]: Server(
            key=s["key"],
            title={"de": s["title"], "en": s.get("title_en", s["title"])},
            description={"de": s["description"], "en": s.get("description_en", s["description"])},
            tools=tuple(t["name"] for t in s["tools"]),
        )
        for s in data["servers"]
    }
    profiles = {p["id"]: frozenset(p["roles"]) for p in data["roles"]}
    return Scenario(servers, data["sources"], profiles)


@dataclass
class Question:
    id: str
    category: str
    question: str
    earlier: list[str]
    locale: str
    profile: str
    expected: list[str]
    expected_sources: list[str]
    tempting: list[str]
    denied: bool
    split: str

    @property
    def asked(self) -> list[str]:
        """The person's own questions the methods get: the last one and the ones before it."""
        return [*self.earlier[-EARLIER:], self.question]


def load_questions(path: Path) -> list[Question]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        Question(
            id=str(q["id"]),
            category=q["category"],
            question=q["question"],
            earlier=list(q.get("earlier") or []),
            locale=q.get("locale") or "de",
            profile=q.get("profile") or DEFAULT_PROFILE,
            expected=list(q.get("expected") or []),
            expected_sources=list(q.get("expected_sources") or []),
            tempting=list(q.get("tempting") or []),
            denied=bool(q.get("denied")),
            split=q.get("split") or "unsplit",
        )
        for q in data["questions"]
    ]


def check_data(scn: Scenario, questions: list[Question]) -> list[str]:
    """Things in the data that look wrong. They are reported, never fixed."""
    notes: list[str] = []
    seen: set[str] = set()
    for q in questions:
        where = f"{q.id}"
        if q.id in seen:
            notes.append(f"{where}: duplicate id")
        seen.add(q.id)
        if q.split == "unsplit":
            notes.append(f"{where}: no split given")
        if q.profile not in scn.profiles:
            notes.append(f"{where}: unknown profile {q.profile!r}")
            continue
        usable = set(scn.usable(q.profile))
        for key in [*q.expected, *q.tempting]:
            if key not in scn.servers:
                notes.append(f"{where}: {key!r} is no server")
        for key in q.expected:
            if key in scn.servers and key not in usable:
                notes.append(
                    f"{where}: expected server {key!r} is not reachable for profile {q.profile!r}"
                    + (" (question is marked denied)" if q.denied else "")
                )
        for key in q.tempting:
            if key in scn.servers and key not in usable:
                notes.append(
                    f"{where}: tempting server {key!r} is not a candidate of {q.profile!r}"
                )
        if q.denied and q.expected:
            notes.append(f"{where}: marked denied but expects {q.expected}")
        known = {s["id"] for s in scn.sources}
        for sid in q.expected_sources:
            if sid not in known:
                notes.append(f"{where}: unknown expected source {sid!r}")
        if q.expected and q.expected_sources:
            behind = scn.servers_of_sources(q.expected_sources)
            if not set(q.expected) <= behind:
                notes.append(
                    f"{where}: expected servers {q.expected} are not all reached by "
                    f"the expected sources {q.expected_sources}"
                )
        if (
            not q.expected
            and q.category in ("base", "adjacent", "multi", "action", "follow_up")
            and (not q.expected_sources or scn.servers_of_sources(q.expected_sources))
        ):
            # Not a mistake when the expected sources are references no tool reaches.
            notes.append(f"{where}: category {q.category} expects no server")
    reachable = set().union(*(set(scn.usable(p)) for p in scn.profiles)) if scn.profiles else set()
    for key in scn.servers:
        if key not in reachable:
            notes.append(f"server {key!r} is reachable for no profile")
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for q in questions:
        counts[(q.split, q.category)] += 1
    for (split, category), count in sorted(counts.items()):
        if count < 5:
            notes.append(
                f"only {count} question(s) in {split}/{category}: category scores are noise"
            )
    return notes


# --------------------------------------------------------------------------- workplace


def load_workplace(root: Path) -> tuple[Any, Any, str | None]:
    """`search` and `choice` of the workplace, imported from a checkout at run time. The third
    value is the reason they are not available, or None."""
    script = root / "scripts" / "tool-choice" / "measure.py"
    package = root / "src" / "work-bff"
    if not script.is_file() or not (package / "work_bff").is_dir():
        return None, None, f"{root} has no scripts/tool-choice/measure.py or src/work-bff"
    sys.path.append(str(package))
    try:
        import work_bff.mcp.choice  # noqa: F401
    except ImportError:
        # The workplace's own dependencies: fall back to its virtual environment, after ours.
        for site in sorted(glob.glob(str(package / ".venv" / "lib" / "python*" / "site-packages"))):
            if site not in sys.path:
                sys.path.append(site)
    try:
        spec = importlib.util.spec_from_file_location("_workplace_tool_choice", script)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        from work_bff.mcp import choice
    except Exception as exc:  # noqa: BLE001 - any failure to import means the arms are skipped
        return None, None, f"import from {root} failed: {type(exc).__name__}: {exc}"
    return module.search, choice, None


# --------------------------------------------------------------------------- results


@dataclass
class Outcome:
    picks: list[str]
    seconds: float
    status: str = "ok"  # ok | timeout | error | unreadable
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    sources: list[str] | None = None
    degraded: bool = False
    detail: str = ""


@dataclass
class Row:
    arm: str
    q: Question
    outcome: Outcome
    exact: bool = False
    found: bool = False
    tools: int = 0
    tempted: bool | None = None
    src_found: bool | None = None

    def as_dict(self) -> dict[str, Any]:
        o = self.outcome
        return {
            "arm": self.arm,
            "id": self.q.id,
            "category": self.q.category,
            "split": self.q.split,
            "profile": self.q.profile,
            "picks": o.picks,
            "expected": self.q.expected,
            "ok": self.found,
            "exact": self.exact,
            "status": o.status,
            "seconds": round(o.seconds, 6),
            "tools": self.tools,
            "tempted": self.tempted,
            "tempting": self.q.tempting,
            "sources": o.sources,
            "expected_sources": self.q.expected_sources,
            "src_found": self.src_found,
            "prompt_tokens": o.prompt_tokens,
            "completion_tokens": o.completion_tokens,
            "degraded": o.degraded,
            "detail": o.detail,
        }


def score(arm: str, q: Question, outcome: Outcome, scn: Scenario, *, sources: bool) -> Row:
    """A question counts as found when every expected server is picked and as exact when nothing
    else is picked beside them; one that expects none counts when none is picked. A question the
    method failed on (timeout, error, unreadable reply) counts as missed either way."""
    expected, picks = set(q.expected), set(outcome.picks)
    ok = outcome.status == "ok"
    row = Row(arm, q, outcome)
    row.exact = ok and picks == expected
    row.found = ok and (expected <= picks if expected else not picks)
    row.tools = sum(len(scn.servers[k].tools) for k in picks if k in scn.servers)
    if q.tempting:
        row.tempted = bool(set(q.tempting) & picks)
    if sources and outcome.sources is not None and q.expected_sources:
        row.src_found = ok and set(q.expected_sources) <= set(outcome.sources)
    return row


# --------------------------------------------------------------------------- candidates


def cut_text(text: str, limit: int | None) -> str:
    """`text` cut at `limit` characters, at a word boundary."""
    if limit is None or len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:")


def _reaches(source: Source, roles: frozenset[str], key: str) -> list[AccessPath]:
    return [
        p for p in source.visible_access(roles) if p.via in (VIA_MCP, VIA_RAG) and p.target == key
    ]


def described_server(
    store: MapStore,
    roles: frozenset[str],
    key: str,
    limit: int | None,
    *,
    negatives: bool = True,
) -> tuple[str, tuple[str, ...]]:
    """The text and tool list a chooser outside the map gets for a server, built only from the
    sources the roles may see (as the map arm does), from the manifests of the described map.
    Fixed field order, all sources of one field before the next field, so that a cut loses the
    least important text: coverage, topics with synonyms, example queries, not-covered notes.
    Without `negatives` the not-covered lines are left out (a word search reads them as positive
    vocabulary)."""
    sources = [
        s
        for s in store.sources.values()
        if s.kind in (KIND_SOURCE, KIND_REFERENCE)
        and s.visible_to(roles)
        and _reaches(s, roles, key)
    ]
    lines = [f"{s.system}: {s.coverage}" for s in sources]
    for s in sources:
        if s.topics:
            lines.append(
                "Themen: "
                + "; ".join(
                    t.label + (f" ({', '.join(t.synonyms)})" if t.synonyms else "")
                    for t in s.topics
                )
            )
    for s in sources:
        if s.example_queries:
            lines.append("Beispiele: " + " | ".join(s.example_queries))
    for s in sources if negatives else []:
        for note in s.not_covered:
            lines.append(
                f"Nicht hier: {note.what}" + (f" (siehe {note.instead})" if note.instead else "")
            )
    tools: list[str] = []
    for s in sources:
        for entry in s.raw.get("access") or []:
            needed = entry.get("required_roles") or []
            if entry.get("target") != key or (needed and not roles.intersection(needed)):
                continue
            for name in [*(entry.get("key_tools") or []), *(entry.get("action_tools") or [])]:
                if name not in tools:
                    tools.append(name)
    return cut_text(" ".join(lines), limit), tuple(tools)


def candidates_for(
    variant: str,
    keys: list[str],
    scn: Scenario,
    choice: Any,
    locale: str,
    *,
    roles: frozenset[str] = frozenset(),
    store: MapStore | None = None,
    limit: int | None = None,
) -> list:
    out = []
    for key in keys:
        server = scn.servers[key]
        lang = "en" if variant == "bare-en" else "de"
        tools = server.tools
        if variant in ("described", NO_NEG):
            assert store is not None
            description, tools = described_server(
                store, roles, key, limit, negatives=variant == "described"
            )
        else:
            description = server.description[lang]
        out.append(choice.Candidate(key, key, server.title[lang], description, tools))
    return out


# --------------------------------------------------------------------------- map arm


class MemoEmbedder:
    """Remembers vectors per text so that the tuning grid embeds each text once."""

    def __init__(self, inner: Embedder) -> None:
        self._inner = inner
        self._seen: dict[str, list[float]] = {}

    async def embed(self, texts: list[str]) -> list[list[float]]:
        missing = [t for t in dict.fromkeys(texts) if t not in self._seen]
        if missing:
            for text, vector in zip(missing, await self._inner.embed(missing), strict=True):
                self._seen[text] = vector
        return [self._seen[t] for t in texts]


@dataclass
class Scored:
    """The engine's answer for one question at one floor, before the pick rule."""

    servers: list[tuple[str, float]]  # best score first; all usable paths of every ranked source
    sources: list[tuple[str, float]]
    first_servers: list[str]  # the servers of the first result
    top: float
    abstained: bool
    degraded: bool = False


@dataclass
class MapArm:
    variant: str
    store: MapStore
    engine: RoutingEngine
    scn: Scenario
    earlier: str
    _routable: dict[str, list[Source]] = field(default_factory=dict)
    _cache: dict[tuple[Any, ...], Scored] = field(default_factory=dict)

    def sources_for(self, profile: str, usable: list[str]) -> list[Source]:
        """What MapService does before ranking: the sources visible to the roles (a source with
        no required role is visible to all), routable kinds only (undeclared inventory entries
        are routed as in a deployment with `route_undeclared`). Then, so that every method gets
        the same candidates, sources whose servers are all outside the profile's candidate set
        are left out."""
        if profile in self._routable:
            return self._routable[profile]
        roles = self.scn.profiles[profile]
        allowed = set(usable)
        kept: list[Source] = []
        for source in self.store.sources.values():
            if not source.visible_to(roles):
                continue
            if not (
                source.kind in (KIND_SOURCE, KIND_REFERENCE)
                or (source.kind == KIND_MCP and source.undeclared)
            ):
                continue
            targets = self.targets(source, roles)
            if targets and not targets & allowed:
                continue
            kept.append(source)
        self._routable[profile] = kept
        return kept

    @staticmethod
    def targets(source: Source, roles: frozenset[str]) -> set[str]:
        return {
            p.target
            for p in source.visible_access(roles)
            if p.via in (VIA_MCP, VIA_RAG) and p.target
        }

    @staticmethod
    def servers_of(source: Source, roles: frozenset[str], allowed: set[str]) -> list[str]:
        """All servers the viewer may use for a ranked source: the targets of every visible access
        path, in path order (the service hands back all of them; no path is chosen here)."""
        found: list[str] = []
        for path in source.visible_access(roles):
            if (
                path.via in (VIA_MCP, VIA_RAG)
                and path.target in allowed
                and path.target not in found
            ):
                found.append(path.target)
        return found

    def reached_servers(self, profile: str, usable: list[str]) -> set[str]:
        roles = self.scn.profiles[profile]
        found: set[str] = set()
        for source in self.sources_for(profile, usable):
            found |= self.targets(source, roles)
        return found

    def set_floor(self, floor: float | None) -> None:
        """Sets the engine's floor; None restores the settings the engine ships with."""
        # The engine reads its floor from these two fields; one engine is reused across the
        # grid so that centroids are computed once.
        if floor is None:
            dense, lexical = SHIPPED_FLOORS
        else:
            dense = lexical = floor
        self.engine._abstention_threshold = dense  # noqa: SLF001
        self.engine._lexical_abstention_threshold = lexical  # noqa: SLF001

    async def _rank(
        self, need: str, profile: str, usable: list[str], floor: float | None
    ) -> Scored:
        key = (need, profile, floor)
        if key in self._cache:
            return self._cache[key]
        roles = self.scn.profiles[profile]
        sources = self.sources_for(profile, usable)
        ranked, abstained, degraded = await self._raw(need, sources, floor)
        allowed = set(usable)
        server_score: dict[str, float] = {}
        for source, value in ranked:
            for target in self.servers_of(source, roles, allowed):
                server_score[target] = max(value, server_score.get(target, value))
        scored = Scored(
            servers=sorted(server_score.items(), key=lambda kv: -kv[1]),
            sources=[(s.id, v) for s, v in ranked],
            first_servers=self.servers_of(ranked[0][0], roles, allowed) if ranked else [],
            top=ranked[0][1] if ranked else 0.0,
            abstained=abstained,
            degraded=degraded,
        )
        self._cache[key] = scored
        return scored

    async def _raw(
        self, need: str, sources: list[Source], floor: float | None
    ) -> tuple[list[tuple[Source, float]], bool, bool]:
        """The engine's ranking (best first), whether it abstained, whether it was degraded."""
        self.set_floor(floor)
        result = await self.engine.rank(need, sources, k=max(1, len(sources)))
        return [(e.source, e.score) for e in result.ranked], result.abstention, result.degraded

    async def scored(self, q: Question, usable: list[str], floor: float | None) -> Scored:
        """The engine's answer for the question's own words. `fallback` uses an earlier question
        only when the last one gives no usable answer (it abstains, or at floor 0 scores nothing;
        as the workplace's search does when the last question matches nothing); `joined` sends all
        questions as one need."""
        if self.earlier == "joined":
            return await self._rank("\n".join(q.asked), q.profile, usable, floor)
        last = None
        for text in reversed(q.asked):
            last = await self._rank(text, q.profile, usable, floor)
            if not last.abstained and last.top > 0:
                return last
        assert last is not None
        return last

    @staticmethod
    def decide(scored: Scored, floor: float, cut: float) -> tuple[list[str], list[str]]:
        """Servers (and sources) to pick: all that score above zero and reach the floor and `cut`
        times the top score, at most MAX_PICKS."""
        if scored.abstained:
            return [], []
        bar = max(floor, cut * scored.top)
        servers = [k for k, v in scored.servers if v > 0 and v >= bar][:MAX_PICKS]
        sources = [k for k, v in scored.sources if v > 0 and v >= bar][:MAX_PICKS]
        return servers, sources

    @staticmethod
    def decide_top1(scored: Scored) -> tuple[list[str], list[str]]:
        """The single best-scoring server if its score is above zero (ties: the server of the
        better ranked source, then path order). No parameter."""
        servers = [k for k, v in scored.servers[:1] if v > 0]
        sources = [k for k, v in scored.sources[:1] if v > 0]
        return servers, sources

    @staticmethod
    def decide_default(scored: Scored) -> tuple[list[str], list[str]]:
        """What an installation gets out of the box: the engine's own abstention at its shipped
        floor, else the servers of the first result (all usable paths)."""
        if scored.abstained:
            return [], []
        return scored.first_servers, [k for k, _ in scored.sources[:SHIPPED_K]]


def build_map_arm(
    variant: str, directory: Path, scn: Scenario, embedder: Embedder | None, earlier: str
) -> MapArm:
    store = MapStore(directory)
    engine = RoutingEngine(
        store,
        embedder,
        abstention_threshold=0.0,
        ambiguity_margin=AMBIGUITY_MARGIN,
        lexical_abstention_threshold=0.0,
    )
    return MapArm(variant, store, engine, scn, earlier)


@dataclass
class OldMapArm(MapArm):
    """The candidate handling of `MapArm`, with the ranking done by the engine of release 0.4.0
    in its own process, at that release's default floors. `store` is this checkout's, used only
    to trim sources by role as for every arm; the old engine reads the map with its own loader."""

    old: OldEngine | None = None

    async def _raw(
        self, need: str, sources: list[Source], floor: float | None
    ) -> tuple[list[tuple[Source, float]], bool, bool]:
        assert self.old is not None
        answer = self.old.rank(need, [s.id for s in sources], floor)
        by_id = {s.id: s for s in sources}
        ranked = [(by_id[i], float(v)) for i, v in answer["ranked"]]
        return ranked, bool(answer["abstention"]), bool(answer["degraded"])


@dataclass
class RawArm(MapArm):
    """The raw cosine of the need against each source's centroid, without the engine's negative
    knowledge, floor or grading (diagnostic: recall of the embedding alone)."""

    scorer: Any = None

    async def _raw(
        self, need: str, sources: list[Source], floor: float | None
    ) -> tuple[list[tuple[Source, float]], bool, bool]:
        scores = await self.scorer.scores(need, sources, frozenset())
        ranked = sorted(((s, scores[s.id]) for s in sources), key=lambda kv: -kv[1])
        return ranked, False, False


def balance(with_exact: int, with_n: int, none_ok: int, none_n: int) -> float:
    """The objective of every tuned arm, declared in advance: the mean of the share of needing
    questions answered exactly and the share of questions that need none that were left alone.
    Picking nothing scores only the second."""
    parts = []
    if with_n:
        parts.append(with_exact / with_n)
    if none_n:
        parts.append(none_ok / none_n)
    return sum(parts) / len(parts) if parts else 0.0


def score_picks(items: list[tuple[Question, list[str]]], scn: Scenario) -> dict[str, float]:
    """Dev scores of one parameter setting, for tuning."""
    with_n = with_exact = none_n = none_ok = tools = 0
    for q, picks in items:
        expected = set(q.expected)
        tools += sum(len(scn.servers[k].tools) for k in picks)
        if expected:
            with_n += 1
            with_exact += set(picks) == expected
        else:
            none_n += 1
            none_ok += not picks
    return {
        "obj": balance(with_exact, with_n, none_ok, none_n),
        "tools": tools / max(1, len(items)),
    }


def best_of(grid: list[dict[str, Any]]) -> dict[str, Any]:
    """The parameter setting with the best objective on the tune split. Ties go to fewer tools
    offered, then the higher floor, then the higher cut (the more cautious setting)."""
    return max(grid, key=lambda g: (g["obj"], -g["tools"], g["floor"], g["cut"]))


def tuned_entry(grid: list[dict[str, Any]], dev_n: int, split: str) -> dict[str, Any]:
    best = best_of(grid)
    return {
        "floor": best["floor"],
        "cut": best["cut"],
        "dev_obj": best["obj"],
        "dev_n": dev_n,
        "tune_split": split,
        "floors": sorted({g["floor"] for g in grid}),
        "cuts": sorted({g["cut"] for g in grid}),
        "grid": grid,
        "objective": OBJECTIVE,
    }


async def tune(
    arm: MapArm, dev: list[Question], scn: Scenario, floors, cuts, split: str
) -> dict[str, Any]:
    """The floor and cut that maximise the objective on the tune split (see `best_of`)."""
    grid: list[dict[str, Any]] = []
    degraded = 0
    for floor in floors:
        pairs = [(q, await arm.scored(q, scn.usable(q.profile), floor)) for q in dev]
        degraded += sum(scored.degraded for _, scored in pairs)
        for cut in cuts:
            picks = [(q, MapArm.decide(scored, floor, cut)[0]) for q, scored in pairs]
            grid.append({"floor": floor, "cut": cut, **score_picks(picks, scn)})
    entry = tuned_entry(grid, len(dev), split)
    entry["degraded_questions"] = degraded
    return entry


# --------------------------------------------------------------------------- word search


def ws_totals(namespace: dict[str, Any], cands: list, question: str) -> dict[str, float]:
    """The scores of the workplace's search for one question, computed with its own helpers
    (`search` only returns the picks); a self-check in `main` compares the two."""
    texts = {
        c.server_id: namespace["_words"](f"{c.title} {c.description} {' '.join(c.tools)}")
        for c in cands
    }
    total = dict.fromkeys(texts, 0.0)
    for word in namespace["_words"](question):
        having = [k for k, ws in texts.items() if any(namespace["_alike"](word, w) for w in ws)]
        for key in having:
            total[key] += math.log(len(texts) / len(having))
    return total


def ws_decide(totals: list[dict[str, float]], floor: float, cut: float) -> list[str]:
    """`totals` run from the last question to the earliest. As the workplace's search, the next
    earlier question is used only when the later one has no usable score; here a score needs to
    reach the floor. A server is kept when it scores above zero and reaches the floor and `cut`
    times the best score."""
    for total in totals:
        best = max(total.values(), default=0.0)
        if best > 0 and best >= floor:
            ranked = sorted(total, key=lambda k: -total[k])
            bar = max(floor, cut * best)
            return [k for k in ranked if total[k] > 0 and total[k] >= bar][:MAX_PICKS]
    return []


def ws_top1(totals: list[dict[str, float]]) -> list[str]:
    """The single best-scoring server of the first question (last to earliest) with a score above
    zero; ties go to the first candidate. No parameter."""
    for total in totals:
        if total and max(total.values()) > 0:
            return [max(total, key=lambda k: total[k])]
    return []


# --------------------------------------------------------------------------- gateway

TRANSIENT_STATUS = (429, 500, 502, 503, 504)


@dataclass
class GatewayStats:
    """Requests made, per label (an arm or "embedding"). `network_seconds` is the time spent
    waiting for the gateway; answers read from the cache cost nothing."""

    network: dict[str, int] = field(default_factory=dict)
    cached: dict[str, int] = field(default_factory=dict)
    retries: dict[str, int] = field(default_factory=dict)
    network_seconds: dict[str, float] = field(default_factory=dict)
    label: str = "other"

    def add(self, what: dict, amount: float = 1) -> None:
        what[self.label] = what.get(self.label, 0) + amount

    def as_dict(self) -> dict[str, Any]:
        labels = sorted({*self.network, *self.cached})
        return {
            label: {
                "network_calls": self.network.get(label, 0),
                "cache_hits": self.cached.get(label, 0),
                "retries": self.retries.get(label, 0),
                "network_seconds": round(self.network_seconds.get(label, 0.0), 2),
            }
            for label in labels
        }


class DiskCache:
    """Answers of the gateway on disk, one file per request, keyed by a hash of the kind, the
    model and the request. Nothing else goes into the key or the file: never a key or a header."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def key(kind: str, model: str, request: Any) -> str:
        text = json.dumps([kind, model, request], sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def get(self, key: str) -> dict[str, Any] | None:
        path = self.root / f"{key}.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def put(self, key: str, value: dict[str, Any]) -> None:
        path = self.root / f"{key}.json"
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)


def read_key(path: Path | None) -> str | None:
    """The gateway key from a file (never from a command line), else the environment."""
    if path is not None:
        return path.read_text(encoding="utf-8").strip() or None
    return os.environ.get("CHAT_API_KEY") or None


def embedding_key(chat_key: str | None, chat_url: str | None, embed_url: str | None) -> str | None:
    """The key for the embeddings: EMBED_API_KEY when set, else the chat key, which is only sent
    to the chat URL's own origin (or to `--embed-url` when there is no chat URL)."""
    own = os.environ.get("EMBED_API_KEY")
    if own:
        return own
    if chat_url and embed_url:
        chat, embed = urlsplit(chat_url), urlsplit(embed_url)
        if (chat.scheme, chat.netloc) != (embed.scheme, embed.netloc):
            return None
    return chat_key


class CachingTransport(httpx.AsyncBaseTransport):
    """Sits under the product's own `ApiEmbedder` client: answers of `/embeddings` are kept on
    disk by a hash of the request body (model and input), so the embedder's code runs
    unchanged and a rerun costs nothing. One retry on a transport error or a transient status,
    counted. The recorded latency of a cached answer is added to `replay_extra`, so that timings
    stay meaningful on reruns."""

    def __init__(self, cache: DiskCache, stats: GatewayStats) -> None:
        self._inner = httpx.AsyncHTTPTransport()
        self._cache = cache
        self._stats = stats
        self.replay_extra = 0.0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        model = ""
        try:
            model = str(json.loads(body).get("model", ""))
        except ValueError:
            pass
        key = DiskCache.key("embed", model, body.decode("utf-8", "replace"))
        started = time.perf_counter()
        hit = self._cache.get(key)
        if hit is not None:
            self._stats.add(self._stats.cached)
            self.replay_extra += max(0.0, hit["seconds"] - (time.perf_counter() - started))
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=hit["body"].encode("utf-8"),
                request=request,
            )
        for attempt in (0, 1):
            started = time.perf_counter()
            try:
                response = await self._inner.handle_async_request(request)
                content = await response.aread()
            except httpx.TransportError:
                if attempt:
                    raise
                self._stats.add(self._stats.retries)
                continue
            seconds = time.perf_counter() - started
            self._stats.add(self._stats.network)
            self._stats.add(self._stats.network_seconds, seconds)
            if response.status_code in TRANSIENT_STATUS and not attempt:
                self._stats.add(self._stats.retries)
                continue
            if response.status_code == 200:
                self._cache.put(key, {"body": content.decode("utf-8"), "seconds": seconds})
            return httpx.Response(
                response.status_code,
                headers={"content-type": response.headers.get("content-type", "")},
                content=content,
                request=request,
            )
        raise AssertionError("unreachable")  # pragma: no cover


def cached_embedder(
    url: str, model: str, key: str | None, cache: DiskCache, stats: GatewayStats
) -> tuple[Embedder, CachingTransport]:
    """The product's `ApiEmbedder` (built by its own factory), with a caching transport under
    its HTTP client. Texts go in as the product sends them: no task prefixes."""
    embedder = build_embedder(url, key, model)
    assert embedder is not None
    transport = CachingTransport(cache, stats)
    embedder._client = httpx.AsyncClient(timeout=30, transport=transport)  # noqa: SLF001
    return embedder, transport


class PrefixedEmbedder:
    """DIAGNOSTIC, not what the product does today: the task prefixes the embedding model's
    documentation asks for. Texts that are an entry's routing text get `search_document: `, every
    other text (the need) `search_query: `. Wraps the product's embedder from outside."""

    def __init__(self, inner: Embedder, documents: set[str]) -> None:
        self._inner = inner
        self._documents = documents

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await self._inner.embed(
            [(DOCUMENT_PREFIX if t in self._documents else QUERY_PREFIX) + t for t in texts]
        )


def median_of(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


@dataclass
class Reply:
    text: str
    prompt_tokens: int | None
    completion_tokens: int | None
    seconds: float
    finish: str | None
    retried: bool


class ChatGateway:
    """Chat requests to an OpenAI-compatible endpoint, strictly one after another, temperature 0,
    every answer cached on disk. The reply text is the message's `content` only, as the
    workplace reads it: the model's reasoning comes in a field of its own and is not part of it
    (the workplace's `read` also takes the last list, should a model reason inside `content`)."""

    def __init__(
        self,
        url: str,
        model: str,
        key: str | None,
        seconds: float,
        max_tokens: int,
        cache: DiskCache,
        stats: GatewayStats,
    ) -> None:
        url = url.rstrip("/")
        self.url = url if url.endswith("/chat/completions") else url + "/chat/completions"
        self.model = model
        self._key = key
        self.seconds = seconds
        self.max_tokens = max_tokens
        self._cache = cache
        self._stats = stats
        self._client = httpx.AsyncClient(timeout=seconds + 5)

    async def ask(self, messages: list[dict[str, str]]) -> Reply:
        request = {
            "messages": messages,
            "temperature": 0,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        key = DiskCache.key("chat", self.model, request)
        hit = self._cache.get(key)
        if hit is not None:
            self._stats.add(self._stats.cached)
            return Reply(**hit["reply"], retried=False)
        headers = {"Authorization": f"Bearer {self._key}"} if self._key else {}
        retried = False
        for attempt in (0, 1):
            started = time.perf_counter()
            try:
                async with asyncio.timeout(self.seconds):
                    response = await self._client.post(
                        self.url, headers=headers, json={"model": self.model, **request}
                    )
                seconds = time.perf_counter() - started
                self._stats.add(self._stats.network)
                self._stats.add(self._stats.network_seconds, seconds)
                if response.status_code in TRANSIENT_STATUS and not attempt:
                    raise httpx.TransportError(f"status {response.status_code}")
                response.raise_for_status()
            except (TimeoutError, httpx.TransportError):
                # Exactly one retry, and it is counted and reported with the question.
                if attempt:
                    raise
                retried = True
                self._stats.add(self._stats.retries)
                continue
            body = response.json()
            choice = body["choices"][0]
            text = (choice.get("message") or {}).get("content") or ""
            usage = body.get("usage") or {}
            reply = {
                "text": text,
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "seconds": seconds,
                "finish": choice.get("finish_reason"),
            }
            self._cache.put(key, {"reply": reply})
            return Reply(**reply, retried=retried)
        raise AssertionError("unreachable")  # pragma: no cover

    async def close(self) -> None:
        await self._client.aclose()


# --------------------------------------------------------------------------- model arm


async def run_model(
    client: ChatGateway, choice: Any, candidates: list, q: Question, base: float = 0.0
) -> Outcome:
    """The workplace's choice for one question: its own request text and its own reader. A
    request that times out or fails, and a reply without a readable list, count as failed
    (status), never as "nothing picked". `base` is time already spent before the request."""
    started = time.perf_counter()
    messages = choice.request(candidates, q.asked, q.locale)
    try:
        reply = await client.ask(messages)
    except (TimeoutError, httpx.TimeoutException):
        return Outcome([], base + time.perf_counter() - started, "timeout")
    except Exception as exc:  # noqa: BLE001 - a failed request is counted, never fatal
        code = getattr(getattr(exc, "response", None), "status_code", "")
        return Outcome(
            [],
            base + time.perf_counter() - started,
            "error",
            detail=f"{type(exc).__name__} {code}".strip(),
        )
    seconds = base + reply.seconds
    detail = ("retried; " if reply.retried else "") + (
        f"finish={reply.finish}" if reply.finish not in (None, "stop") else ""
    )
    picks = choice.read(reply.text, candidates)
    if picks is None:
        return Outcome(
            [], seconds, "unreadable", reply.prompt_tokens, reply.completion_tokens, detail=detail
        )
    return Outcome(
        picks[: choice.MAX_PICKS],
        seconds,
        "ok",
        reply.prompt_tokens,
        reply.completion_tokens,
        detail=detail,
    )


# --------------------------------------------------------------------------- release 0.4.0


def export_old_src(ref: str, target: Path) -> str:
    """`git archive <ref> src` unpacked below `target`; returns the commit. The old modules are
    never imported here: `old_engine_worker.py` loads them in a process of its own."""
    commit = subprocess.run(  # noqa: S603 - fixed git command
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],  # noqa: S607
        cwd=HERE,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    data = subprocess.run(  # noqa: S603
        ["git", "archive", commit, "src"],  # noqa: S607
        cwd=HERE.parent.parent,  # the repository's top directory
        capture_output=True,
        check=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(target, filter="data")  # noqa: S202 - our own git archive
    return commit


class OldEngine:
    """The engine of release 0.4.0 in a process of its own (`old_engine_worker.py`), asked one
    request at a time over a pipe."""

    def __init__(self, old_src: Path, map_dir: Path) -> None:
        self._proc = subprocess.Popen(  # noqa: S603
            [sys.executable, str(HERE / "old_engine_worker.py"), str(old_src), str(map_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.settings = self._read()

    def _read(self) -> dict[str, Any]:
        assert self._proc.stdout is not None
        line = self._proc.stdout.readline()
        if not line:
            raise RuntimeError("the release 0.4.0 worker ended (see its error output above)")
        answer = json.loads(line)
        if "error" in answer:
            raise RuntimeError(f"release 0.4.0 worker: {answer['error']}")
        return answer

    def rank(self, need: str, source_ids: list[str], floor: float | None) -> dict[str, Any]:
        """`floor` None: the release's own default; else the engine's abstention floor."""
        assert self._proc.stdin is not None
        request = {"need": need, "source_ids": source_ids, "floor": floor}
        self._proc.stdin.write(json.dumps(request) + "\n")
        self._proc.stdin.flush()
        return self._read()

    def close(self) -> None:
        if self._proc.stdin:
            self._proc.stdin.close()
        self._proc.wait(timeout=10)


# --------------------------------------------------------------------------- aggregation


def percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(share * (len(ordered) - 1))))
    return ordered[index]


def summarize(rows: list[Row]) -> dict[str, Any]:
    n = len(rows)
    done = [r for r in rows if r.outcome.status == "ok"]
    times = [r.outcome.seconds for r in done]
    tempting = [r for r in rows if r.tempted is not None]
    src = [r for r in rows if r.src_found is not None]
    prompt = [r.outcome.prompt_tokens for r in rows if r.outcome.prompt_tokens is not None]
    completion = [
        r.outcome.completion_tokens for r in rows if r.outcome.completion_tokens is not None
    ]
    needing = [r for r in rows if r.q.expected]
    leave = [r for r in rows if not r.q.expected]
    return {
        "n": n,
        "with_n": len(needing),
        "with_found": sum(r.found for r in needing),
        "with_exact": sum(r.exact for r in needing),
        "none_n": len(leave),
        "none_ok": sum(r.found for r in leave),
        "obj": balance(
            sum(r.exact for r in needing),
            len(needing),
            sum(r.found for r in leave),
            len(leave),
        )
        if rows
        else None,
        "exact": sum(r.exact for r in rows),
        "found": sum(r.found for r in rows),
        "mean_tools": sum(r.tools for r in rows) / n if n else None,
        "mean_picks": sum(len(r.outcome.picks) for r in rows) / n if n else None,
        "tempted": sum(bool(r.tempted) for r in tempting),
        "tempted_n": len(tempting),
        "src_found": sum(bool(r.src_found) for r in src),
        "src_n": len(src),
        "median_ms": None if not times else statistics.median(times) * 1000,
        "p95_ms": None if not times else percentile(times, 0.95) * 1000,
        "failed": sum(r.outcome.status != "ok" for r in rows),
        "timeouts": sum(r.outcome.status == "timeout" for r in rows),
        "errors": sum(r.outcome.status == "error" for r in rows),
        "unreadable": sum(r.outcome.status == "unreadable" for r in rows),
        "degraded": sum(r.outcome.degraded for r in rows),
        "mean_prompt_tokens": sum(prompt) / len(prompt) if prompt else None,
        "mean_completion_tokens": sum(completion) / len(completion) if completion else None,
        "token_reports": len(prompt),
    }


def groups_of(rows: list[Row], splits: list[str]) -> dict[str, dict[str, Any]]:
    """Scores per split and per split and category. Splits are never merged."""
    out: dict[str, dict[str, Any]] = {}
    for split in splits:
        in_split = [r for r in rows if r.q.split == split]
        out[split] = summarize(in_split)
        for category in sorted({r.q.category for r in in_split}):
            out[f"{split}/{category}"] = summarize(
                [r for r in in_split if r.q.category == category]
            )
    return out


# --------------------------------------------------------------------------- output


def _pct(a: int, b: int) -> str:
    return "-" if not b else f"{100 * a / b:.0f}% {a}/{b}"


def _num(value: float | None, digits: int = 1) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


COLUMNS = (
    "arm",
    "n",
    "need: found",
    "need: exact",
    "no tool: alone",
    "objective",
    "failed",
    "tools",
    "picks",
    "tempt",
    "src",
    "exact (all)",
    "p50 ms",
    "p95 ms",
    "notes",
)


def table_row(name: str, s: dict[str, Any]) -> list[str]:
    # Arms derived from the word search's scores (+floor, +top1) and the baseline are not timed.
    untimed = name.startswith(("baseline", "wordsearch+"))
    notes = []
    for key, label in (
        ("timeouts", "timeout"),
        ("errors", "error"),
        ("unreadable", "unreadable"),
        ("degraded", "degraded"),
    ):
        if s[key]:
            notes.append(f"{s[key]} {label}")
    if s["mean_prompt_tokens"] is not None:
        notes.append(
            f"tok {s['mean_prompt_tokens']:.0f}+{_num(s['mean_completion_tokens'], 0)}"
            f" ({s['token_reports']} rep.)"
        )
    return [
        name,
        str(s["n"]),
        _pct(s["with_found"], s["with_n"]),
        _pct(s["with_exact"], s["with_n"]),
        _pct(s["none_ok"], s["none_n"]),
        "-" if s["obj"] is None else f"{100 * s['obj']:.0f}%",
        str(s["failed"]),
        _num(s["mean_tools"]),
        _num(s["mean_picks"], 2),
        _pct(s["tempted"], s["tempted_n"]) if s["tempted_n"] else "-",
        _pct(s["src_found"], s["src_n"]) if s["src_n"] else "-",
        _pct(s["exact"], s["n"]),
        "-" if untimed else _num(s["median_ms"], 2),
        "-" if untimed else _num(s["p95_ms"], 2),
        ", ".join(notes),
    ]


def render(title: str, lines: list[list[str]]) -> str:
    if not lines:
        return ""
    table = [list(COLUMNS), *lines]
    widths = [max(len(r[i]) for r in table) for i in range(len(COLUMNS))]
    out = [f"\n{title}"]
    for index, row in enumerate(table):
        out.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
        if index == 0:
            out.append("  ".join("-" * w for w in widths))
    return "\n".join(out)


# --------------------------------------------------------------------------- comparison


def bootstrap(flags: list[bool], seed: int = 20260101) -> tuple[float, float] | None:
    """95 % percentile interval of the share of True among `flags`, resampling questions."""
    if not flags:
        return None
    rng = random.Random(seed)  # noqa: S311 - resampling, not security
    n = len(flags)
    shares = sorted(sum(flags[rng.randrange(n)] for _ in range(n)) / n for _ in range(BOOTSTRAPS))
    return shares[int(0.025 * BOOTSTRAPS)], shares[int(0.975 * BOOTSTRAPS) - 1]


def sign_test(only_a: int, only_b: int) -> float:
    """Two-sided exact p-value of the McNemar test from the discordant counts."""
    n = only_a + only_b
    if n == 0:
        return 1.0
    low = sum(math.comb(n, i) for i in range(min(only_a, only_b) + 1))
    return min(1.0, 2 * low / 2**n)


# Metric, whether it is scored on questions that expect a server, and the per-question outcome.
METRICS = (
    ("need: found", True, lambda r: r.found),
    ("need: exact", True, lambda r: r.exact),
    ("no tool: alone", False, lambda r: r.found),
)


def flags_of(arm_rows: list[Row], split: str, needing: bool, fn) -> dict[str, bool]:
    return {
        r.q.id: bool(fn(r))
        for r in arm_rows
        if r.q.split == split and bool(r.q.expected) is needing
    }


def intervals(rows: dict[str, list[Row]], split: str) -> str:
    lines = []
    for arm, arm_rows in rows.items():
        cells = []
        for label, needing, fn in METRICS:
            part = list(flags_of(arm_rows, split, needing, fn).values())
            ci = bootstrap(part)
            if ci:
                cells.append(
                    f"{label} {100 * sum(part) / len(part):.0f}% "
                    f"[{100 * ci[0]:.0f}, {100 * ci[1]:.0f}] n={len(part)}"
                )
        if cells:
            lines.append(f"  {arm:<36}" + "   ".join(cells))
    return "\n".join(lines)


def mcnemar(rows: dict[str, list[Row]], split: str, arm: str, other: str) -> list[dict[str, Any]]:
    """`arm` against `other` on the same questions of a split: exact McNemar for each metric."""
    out = []
    for label, needing, fn in METRICS:
        mine = flags_of(rows[arm], split, needing, fn)
        ref = flags_of(rows[other], split, needing, fn)
        ids = [i for i in mine if i in ref]
        if not ids:
            continue
        only_a = sum(mine[i] and not ref[i] for i in ids)
        only_b = sum(ref[i] and not mine[i] for i in ids)
        out.append(
            {
                "split": split,
                "arm": arm,
                "other": other,
                "metric": label,
                "n": len(ids),
                "arm_only_right": only_a,
                "other_only_right": only_b,
                "p": sign_test(only_a, only_b),
            }
        )
    return out


def mcnemar_text(items: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"  {c['arm']} vs {c['other']}, {c['metric']} (n={c['n']}): "
        f"first right/second wrong {c['arm_only_right']}, "
        f"first wrong/second right {c['other_only_right']}, p={c['p']:.3f}"
        for c in items
    )


def paired(rows: dict[str, list[Row]], split: str, reference: str) -> tuple[str, int]:
    """Every arm against the reference on the same questions: McNemar (exact) for each metric.
    Returns the text and the number of comparisons."""
    if reference not in rows:
        return "", 0
    items = [c for arm in rows if arm != reference for c in mcnemar(rows, split, arm, reference)]
    return mcnemar_text(items), len(items)


def parse_compare(texts: list[str]) -> list[tuple[str, str]]:
    """`--compare armA/variant:armB/variant`, repeatable."""
    pairs = []
    for text in texts:
        left, sep, right = text.partition(":")
        if not sep or not left or not right or ":" in right:
            raise SystemExit(f"--compare wants armA/variant:armB/variant, got {text!r}")
        pairs.append((left, right))
    return pairs


# --------------------------------------------------------------------------- inputs


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dir_sha256(directory: Path) -> str:
    """One hash over the relative paths and contents of all files below a directory."""
    digest = hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        digest.update(path.relative_to(directory).as_posix().encode())
        digest.update(file_sha256(path).encode())
    return digest.hexdigest()


def git_state(where: Path | None = None) -> str:
    """`git rev-parse --short HEAD` of `where` (default: this harness), plus "dirty" when the
    tree has changes."""

    def run(*cmd: str) -> str:
        return subprocess.run(  # noqa: S603 - fixed git commands
            ["git", *cmd],  # noqa: S607
            cwd=where or HERE,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    try:
        head = run("rev-parse", "--short", "HEAD")
        dirty = bool(run("status", "--porcelain"))
    except (OSError, subprocess.CalledProcessError):
        return "unknown (not a git checkout)"
    return head + (" dirty" if dirty else "")


# --------------------------------------------------------------------------- main


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument(
        "--workplace-root", type=Path, help="checkout of the workplace (wordsearch, model)"
    )
    p.add_argument(
        "--questions",
        type=Path,
        action="append",
        help="question file; may be given several times (default: questions.json)",
    )
    p.add_argument("--scenario-dir", type=Path, default=HERE)
    p.add_argument("--json", type=Path, dest="json_out", help="write all results here")
    p.add_argument("--methods", default=",".join(METHODS), help="comma separated subset of methods")
    p.add_argument(
        "--variants", default=",".join(VARIANTS), help="comma separated subset of variants"
    )
    p.add_argument(
        "--earlier",
        choices=("fallback", "joined"),
        default="fallback",
        help="map: use an earlier question only when the last one clears no floor (fallback, "
        "as the workplace's word search does), or send all questions as one need (joined)",
    )
    p.add_argument(
        "--chat-url", help="OpenAI-compatible endpoint, base URL or .../chat/completions"
    )
    p.add_argument("--chat-model", help="model name for the model arms")
    p.add_argument(
        "--api-key-file",
        type=Path,
        help="file holding the gateway key (never given on a command line; without it the "
        "environment variable CHAT_API_KEY is read). The key is never printed or written",
    )
    p.add_argument(
        "--chat-timeout",
        type=float,
        default=120.0,
        help="seconds per chat request; the workplace waits 15, which a model that reasons "
        "first does not keep (default: 120)",
    )
    p.add_argument(
        "--chat-max-tokens",
        type=int,
        default=8192,
        help="token limit of a chat answer, reasoning included (default: 8192)",
    )
    p.add_argument(
        "--embed-floor-grid",
        default=",".join(map(str, EMBED_FLOOR_GRID)),
        help="floors tuned for map-embed and map-embed-prefixed (default 0.40 to 0.95, step 0.01)",
    )
    p.add_argument(
        "--embed-url",
        help="OpenAI-compatible base URL of the embeddings (default: the chat URL's base)",
    )
    p.add_argument(
        "--embed-model", default="nomic-embed-text", help="embedding model (default: %(default)s)"
    )
    p.add_argument(
        "--cache-dir",
        type=Path,
        default=CACHE_ROOT,
        help="every answer of the gateway is kept here, keyed by a hash of model and request "
        "(default: %(default)s)",
    )
    p.add_argument(
        "--old-ref",
        default=OLD_REF,
        help="git revision of the release for map-0.4.0, exported with `git archive` "
        "(default: %(default)s)",
    )
    p.add_argument(
        "--old-src",
        type=Path,
        help="a ready export of that release (a directory holding src/) instead of --old-ref",
    )
    p.add_argument(
        "--compare",
        action="append",
        default=[],
        metavar="ARM/VARIANT:ARM/VARIANT",
        help="also compare these two arms by McNemar on the same questions (repeatable), e.g. "
        "model/described:map-embed/described",
    )
    p.add_argument(
        "--model-description-chars",
        type=int,
        default=None,
        help="the workplace cuts each description at 500 characters, which shortens the described "
        "texts; give a larger number to lift that for the model arm",
    )
    p.add_argument(
        "--tune-split",
        default="dev",
        help="the split the floors and cuts are tuned on and that is always scored (default: dev)",
    )
    p.add_argument(
        "--report-split",
        action="append",
        help="a further split to score and print with the tuned values; may be given several "
        "times. Without it only the tune split is scored and printed",
    )
    p.add_argument(
        "--described-chars",
        type=int,
        default=None,
        help="cut the described text of the word search at this many characters (default: uncut); "
        "the model arm always gets the text cut at --model-description-chars (default 500, the "
        "workplace's cut), composed in the same field order",
    )
    p.add_argument(
        "--floor-grid",
        default=",".join(map(str, FLOOR_GRID)),
        help="floors of the map; must have as many values as --ws-floor-grid",
    )
    p.add_argument("--cut-grid", default=",".join(map(str, CUT_GRID)), help="cuts of the map")
    p.add_argument(
        "--ws-floor-grid",
        default=",".join(map(str, WS_FLOOR_GRID)),
        help="floors of the word search, in its own score units",
    )
    return p.parse_args(argv)


def _floats(text: str) -> list[float]:
    return [float(x) for x in text.split(",") if x.strip()]


async def main(args: argparse.Namespace) -> int:
    floors, cuts, ws_floors = (
        _floats(args.floor_grid),
        _floats(args.cut_grid),
        _floats(args.ws_floor_grid),
    )
    if len(floors) != len(ws_floors):
        print(
            f"every tuned arm gets the same grid size: --floor-grid has {len(floors)} values, "
            f"--ws-floor-grid has {len(ws_floors)}",
            file=sys.stderr,
        )
        return 2
    question_files = args.questions or [HERE / "questions.json"]
    missing = [str(f) for f in question_files if not f.is_file()]
    if missing:
        print(f"no questions file at {', '.join(missing)}", file=sys.stderr)
        return 2
    tune_split = args.tune_split
    splits = [tune_split, *dict.fromkeys(x for x in args.report_split or [] if x != tune_split)]
    methods = [m for m in args.methods.split(",") if m]
    variants = [v for v in args.variants.split(",") if v]
    unknown = [m for m in methods if m not in METHODS] + [v for v in variants if v not in VARIANTS]
    if unknown:
        print(f"unknown method or variant: {', '.join(unknown)}", file=sys.stderr)
        return 2
    named = [*DEFAULT_COMPARE, *(c for c in args.compare if c not in DEFAULT_COMPARE)]
    pairs = parse_compare(named)
    embed_floors = _floats(args.embed_floor_grid)

    def variants_of(arm: str) -> list[str]:
        return [v for v in variants if v in ARM_VARIANTS.get(arm, VARIANTS)]

    # What was read, before anything is computed.
    inputs = {str(f): file_sha256(f) for f in question_files}
    inputs[str(args.scenario_dir / "scenario.yaml")] = file_sha256(
        args.scenario_dir / "scenario.yaml"
    )
    inputs[str(Path(__file__).resolve())] = file_sha256(Path(__file__).resolve())
    inputs[str(HERE / "old_engine_worker.py")] = file_sha256(HERE / "old_engine_worker.py")
    if methods:
        for variant in variants:
            directory = args.scenario_dir / MAP_DIRS[variant]
            inputs[f"{directory} (all files)"] = dir_sha256(directory)
    git_line = git_state()
    print(f"git: {git_line}")
    workplace_line = None
    if args.workplace_root is not None:
        workplace_line = git_state(args.workplace_root)
        print(f"workplace git: {workplace_line}")
    for name, digest in inputs.items():
        print(f"sha256 {digest}  {name}")

    scn = load_scenario(args.scenario_dir)
    loaded = [q for f in question_files for q in load_questions(f)]
    questions = [q for q in loaded if q.split in splits]
    if len(questions) < len(loaded):
        print(f"{len(loaded) - len(questions)} question(s) of other splits are not scored")
    skipped: list[str] = []
    notes = check_data(scn, questions)

    search = choice = None
    model_arms = {m for m in methods if m == "model" or m.endswith(">model")}
    if model_arms or "wordsearch" in methods:
        if args.workplace_root is None:
            skipped.append("wordsearch and model arms: no --workplace-root given")
        else:
            search, choice, why = load_workplace(args.workplace_root)
            if why:
                skipped.append(f"wordsearch and model arms: {why}")
    chat_ready = choice is not None and bool(args.chat_url and args.chat_model)
    if model_arms and choice is not None:
        if not (args.chat_url and args.chat_model):
            skipped.append("model arms: --chat-url and --chat-model are needed")
        elif args.model_description_chars:
            choice._DESCRIPTION_CHARS = args.model_description_chars  # noqa: SLF001
    key = read_key(args.api_key_file)
    cache = DiskCache(args.cache_dir)
    stats = GatewayStats()
    embed_url = args.embed_url or (
        args.chat_url.rstrip("/").removesuffix("/chat/completions") if args.chat_url else None
    )

    embed_key = embedding_key(key, args.chat_url, embed_url)

    rows: dict[str, list[Row]] = {}
    tuned: dict[str, Any] = {}
    dev = [q for q in questions if q.split == tune_split]
    arms_info: dict[str, str] = {}
    if not dev:
        skipped.append(f"tuned arms: no questions in the tune split {tune_split!r}")

    # Yardstick: a method that never picks a server. What a method has to beat on the questions
    # that need no tool.
    rows["baseline/none"] = [
        score("baseline/none", q, Outcome([], 0.0), scn, sources=False) for q in questions
    ]

    described_store = MapStore(args.scenario_dir / MAP_DIRS["described"])

    def cands_of(variant: str, q: Question, limit: int | None) -> list:
        return candidates_for(
            variant,
            scn.usable(q.profile),
            scn,
            choice,
            q.locale,
            roles=scn.profiles[q.profile],
            store=described_store,
            limit=limit,
        )

    arms_info["described text"] = (
        "composed from the manifests of the described map per profile (only the sources the "
        "profile may see); word search "
        + (f"cut at {args.described_chars} characters" if args.described_chars else "uncut")
        + f"; model arm cut at {args.model_description_chars or 500} characters"
    )

    if "wordsearch" in methods and search is not None:
        namespace = search.__globals__
        kinds = [k for v in variants for k in ([v, NO_NEG] if v == "described" else [v])]
        for kind in kinds:
            arm = f"wordsearch/{kind}"
            totals: dict[str, list[dict[str, float]]] = {}
            out: list[Row] = []
            for q in questions:
                cands = cands_of(kind, q, args.described_chars)
                started = time.perf_counter()
                picks = search(cands, q.asked)
                seconds = time.perf_counter() - started
                out.append(score(arm, q, Outcome(list(picks), seconds), scn, sources=False))
                totals[q.id] = [ws_totals(namespace, cands, t) for t in reversed(q.asked)]
                if ws_decide(totals[q.id], 0.0, WS_CUT) != list(picks):
                    notes.append(f"{arm}: {q.id}: own score computation differs from `search`")
            if kind != NO_NEG:
                rows[arm] = out
            rows[f"{WS_TOP1}/{kind}"] = [
                score(
                    f"{WS_TOP1}/{kind}", q, Outcome(ws_top1(totals[q.id]), 0.0), scn, sources=False
                )
                for q in questions
            ]
            if kind == "described":
                continue  # the floor arm gets the text without negative notes, see below
            name = f"{WS_FLOOR}/{'described' if kind == NO_NEG else kind}"
            if dev:
                grid = [
                    {
                        "floor": f,
                        "cut": WS_CUT,
                        **score_picks([(q, ws_decide(totals[q.id], f, WS_CUT)) for q in dev], scn),
                    }
                    for f in ws_floors
                ]
                tuned[name] = tuned_entry(grid, len(dev), tune_split)
                best = tuned[name]["floor"]
                rows[name] = [
                    score(
                        name,
                        q,
                        Outcome(ws_decide(totals[q.id], best, WS_CUT), 0.0),
                        scn,
                        sources=False,
                    )
                    for q in questions
                ]
        arms_info["word search texts"] = (
            "wordsearch/bare-de, wordsearch/bare-en and their +floor, +top1 arms: title, "
            "description and tool names of the server; wordsearch/described and "
            f"{WS_TOP1}/described: the described text including the 'Nicht hier' lines; "
            f"{WS_FLOOR}/described and {WS_TOP1}/{NO_NEG}: the described text without the "
            "'Nicht hier' lines (a word search reads them as positive vocabulary)"
        )
        arms_info["word search cut"] = (
            f"{WS_FLOOR} keeps the workplace's own cut ({WS_CUT}); only the floor is tuned"
        )

    # How many of the described texts the model gets still hold a not-covered line after the cut.
    cut = args.model_description_chars or 500
    held = total = 0
    for profile, roles in scn.profiles.items():
        for server in scn.usable(profile):
            text, _ = described_server(described_store, roles, server, cut)
            total += 1
            held += "Nicht hier" in text
    not_here = f"{held} of {total} (profile, server) texts hold such a line"
    arms_info["model texts"] = f"described texts cut at {cut} characters: {not_here}"

    chat: ChatGateway | None = None
    if chat_ready:
        chat = ChatGateway(
            args.chat_url,
            args.chat_model,
            key,
            args.chat_timeout,
            args.chat_max_tokens,
            cache,
            stats,
        )
        arms_info["chat"] = (
            f"model {args.chat_model}, one request at a time, temperature 0, max_tokens "
            f"{args.chat_max_tokens}, timeout {args.chat_timeout:g} s, one retry on a transport "
            "error or transient status (counted); the answer is the message content, the "
            "model's separate reasoning field is not read; the workplace's request text and "
            "reader are used as they are"
        )
    if "model" in methods and chat is not None:
        assert choice is not None
        for variant in variants_of("model"):
            arm = f"model/{variant}"
            stats.label = arm
            out = []
            for q in questions:
                cands = cands_of(variant, q, args.model_description_chars or 500)
                out.append(
                    score(arm, q, await run_model(chat, choice, cands, q), scn, sources=False)
                )
            rows[arm] = out
        arms_info["model"] = (
            "the workplace's own choice on bare-de and described; the candidate texts are cut "
            "at 500 characters (the product's cut); the not-covered ('Nicht hier') lines come last "
            "in the described text and fall beyond the cut: " + not_here
        )

    recalls: list[dict[str, Any]] = []

    async def add_recall(label: str, arm: MapArm, floor: float | None) -> None:
        """Top-1 and top-3 recall of the expected servers on the dev questions that need one:
        pooled over the expected servers (`top1`, `top3`) and as the share of questions whose
        expected servers are all within the top k (`all1`, `all3`). Ranks as the arm ranks, at the
        given floor (0: nothing abstains); tied servers keep the engine's order."""
        needing = [q for q in dev if q.expected]
        if not needing:
            return
        total = hit1 = hit3 = all1 = all3 = 0
        for q in needing:
            scored = await arm.scored(q, scn.usable(q.profile), floor)
            ranked = [k for k, _ in scored.servers]
            expected = set(q.expected)
            a, b = len(expected & set(ranked[:1])), len(expected & set(ranked[:3]))
            total += len(expected)
            hit1, hit3 = hit1 + a, hit3 + b
            all1, all3 = all1 + (a == len(expected)), all3 + (b == len(expected))
        recalls.append(
            {
                "family": label,
                "n": len(needing),
                "top1": hit1 / total,
                "top3": hit3 / total,
                "all1": all1 / len(needing),
                "all3": all3 / len(needing),
            }
        )

    async def run_arm(
        name: str, variant: str, floor: float | None, decide, build, extra=None
    ) -> MapArm:
        # A fresh engine and an embedder that does not remember needs: the timed pass costs what
        # a request costs (the map's own texts are embedded once, before timing). `extra` gives
        # the recorded latency of cached answers, added so that reruns time like first runs.
        fresh = build()
        await warm(fresh, scn, floor)
        out = []
        for q in questions:
            usable = scn.usable(q.profile)
            before = extra() if extra else 0.0
            started = time.perf_counter()
            scored = await fresh.scored(q, usable, floor)
            picks, sources = decide(scored)
            seconds_taken = time.perf_counter() - started + ((extra() - before) if extra else 0.0)
            outcome = Outcome(picks, seconds_taken, sources=sources, degraded=scored.degraded)
            out.append(score(name, q, outcome, scn, sources=variant == "described"))
        rows[name] = out
        return fresh

    async def run_family(
        prefix: str,
        inner: Embedder | None,
        family_variants: list[str],
        *,
        top1: bool,
        extra=None,
        grid: list[float] | None = None,
        wrap=None,
    ) -> dict[str, tuple[dict[str, Any], MapArm]]:
        """The tuned arm, optionally +top1, and +default of the map engine over an embedder (None:
        the word matcher alone)."""
        made: dict[str, tuple[dict[str, Any], MapArm]] = {}
        for variant in family_variants:
            directory = args.scenario_dir / MAP_DIRS[variant]
            stats.label = f"{prefix}/{variant}"
            emb = wrap(inner, directory) if wrap else inner

            def build(variant=variant, directory=directory, emb=emb) -> MapArm:
                return build_map_arm(variant, directory, scn, emb, args.earlier)

            if dev:
                memo = MemoEmbedder(emb) if emb is not None else None
                probe = build_map_arm(variant, directory, scn, memo, args.earlier)
                params = await tune(probe, dev, scn, grid or floors, cuts, tune_split)
                # The engine's top score per dev question (no floor): how compressed are scores?
                tops = {True: [], False: []}
                for q in dev:
                    sc = await probe.scored(q, scn.usable(q.profile), 0.0)
                    tops[bool(q.expected)].append(sc.top)
                params["top_score"] = {
                    "need_median": median_of(tops[True]),
                    "need_n": len(tops[True]),
                    "none_median": median_of(tops[False]),
                    "none_n": len(tops[False]),
                    "all_min": min(tops[True] + tops[False], default=None),
                    "all_max": max(tops[True] + tops[False], default=None),
                }
                name = f"{prefix}/{variant}"
                tuned[name] = params
                floor, cut = params["floor"], params["cut"]
                if params["degraded_questions"]:
                    notes.append(
                        f"{name}: tuning: {params['degraded_questions']} ranking(s) fell back to "
                        "the word matcher because the embedding request failed"
                    )
                fresh = await run_arm(
                    name,
                    variant,
                    floor,
                    lambda sc, f=floor, c=cut: MapArm.decide(sc, f, c),
                    build,
                    extra,
                )
                made[variant] = (params, fresh)
                if variant == "described" and prefix == "map":
                    for profile in scn.profiles:
                        usable = set(scn.usable(profile))
                        reached = fresh.reached_servers(profile, sorted(usable))
                        if reached != usable:
                            notes.append(
                                f"map/described: servers reached through the map for profile "
                                f"{profile} differ from the scenario's: "
                                f"{sorted(reached ^ usable)}"
                            )
            if top1:
                await run_arm(
                    f"{prefix}+top1/{variant}", variant, 0.0, MapArm.decide_top1, build, extra
                )
            await run_arm(
                f"{prefix}+default/{variant}", variant, None, MapArm.decide_default, build, extra
            )
        return made

    made_family: dict[str, dict[str, tuple[dict[str, Any], MapArm]]] = {}
    if "map" in methods or "map>model" in methods:  # the model arm replays this family
        api_url = os.environ.get("KM_EMBEDDING_API_URL")
        api_model = os.environ.get("KM_EMBEDDING_MODEL")
        if api_url and api_model:
            inner = build_embedder(api_url, os.environ.get("KM_EMBEDDING_API_KEY"), api_model)
            label = f"embedding endpoint, model {api_model}"
        else:
            inner = None
            label = "none (word matcher only, no model)"
        arms_info["map"] = f"embedder: {label}; earlier questions: {args.earlier}"
        arms_info["map arms"] = (
            f"map/<variant>: floor and cut tuned; map+top1/<variant>: best server above zero; "
            f"map+default/<variant>: the engine at its shipped floors {SHIPPED_FLOORS} "
            "(abstention as the engine decides, else the servers of the first result)"
        )
        made_family["map"] = await run_family("map", inner, variants, top1=True)
        for variant, (_, arm) in made_family["map"].items():
            ranking = "word matcher" if inner is None else "embedding endpoint"
            await add_recall(f"map, {ranking}/{variant}", arm, 0.0)

    made_embed = made_family
    transport: CachingTransport | None = None
    family_of = {"map-embed": "map-embed", "map-embed>model": "map-embed"}
    family_of |= {"map-embed-prefixed": "map-embed-prefixed"}
    family_of |= {"map-embed-prefixed>model": "map-embed-prefixed"}
    wants = {family_of[m] for m in methods if m in family_of}
    if wants and not (embed_url and embed_key):
        skipped.append(
            "map-embed*: --chat-url (or --embed-url) and a key are needed; an --embed-url on "
            "another host than --chat-url takes its key from EMBED_API_KEY"
        )
    elif wants:
        assert embed_url is not None
        embedder, transport = cached_embedder(embed_url, args.embed_model, embed_key, cache, stats)
        replay = lambda: transport.replay_extra  # noqa: E731
        arms_info["map-embed"] = (
            f"the engine's embedding scorer through the product's ApiEmbedder, model "
            f"{args.embed_model} at {embed_url}: texts exactly as the product sends them (the "
            "centroid text of a source is its routing_text, the need as asked), no task "
            f"prefixes; answers cached on disk, timings replay the recorded latency; floor "
            f"tuned on a grid of {len(embed_floors)} values from {embed_floors[0]} to "
            f"{embed_floors[-1]}, cut as for map; map-embed+default: the shipped floors"
        )
        arms_info["map-embed-prefixed"] = (
            "DIAGNOSTIC, not what the product does today: as map-embed, but entry texts are "
            f"sent with the prefix {DOCUMENT_PREFIX!r} and needs with {QUERY_PREFIX!r}, "
            "added by this script around the product's embedder"
        )

        def add_prefixes(inner, directory):
            docs = {src.routing_text() for src in MapStore(directory).sources.values()}
            return PrefixedEmbedder(inner, docs)

        for family, wrap in (("map-embed", None), ("map-embed-prefixed", add_prefixes)):
            if family not in wants:
                continue
            keep = set(rows)
            made_embed[family] = await run_family(
                family,
                embedder,
                variants_of(family),
                top1=True,
                extra=replay,
                grid=embed_floors,
                wrap=wrap,
            )
            if family not in methods:  # only needed by the combined arm
                for name in set(rows) - keep:
                    del rows[name]
            engine_label = "engine" if family == "map-embed" else "engine, prefixed"
            for variant, (_, arm) in made_embed[family].items():
                await add_recall(f"{family} ({engine_label})/{variant}", arm, 0.0)
        for variant in variants_of("map-embed") if "map-embed" in wants else []:
            directory = args.scenario_dir / MAP_DIRS[variant]
            raw = RawArm(
                variant,
                MapStore(directory),
                None,  # type: ignore[arg-type] - no engine
                scn,
                args.earlier,
                scorer=EmbeddingScorer(embedder),
            )
            await add_recall(f"map-embed (raw cosine)/{variant}", raw, 0.0)

    if "map-0.4.0" in methods:
        old_root: Path | None = None
        commit = "given export"
        tmp = tempfile.TemporaryDirectory(prefix="km-old-src-")
        if args.old_src:
            old_root = args.old_src
        else:
            try:
                commit = export_old_src(args.old_ref, Path(tmp.name))
                old_root = Path(tmp.name)
            except (subprocess.CalledProcessError, OSError) as exc:
                skipped.append(
                    f"map-0.4.0: cannot export {args.old_ref} "
                    f"({type(exc).__name__}: {getattr(exc, 'stderr', b'')!r}); "
                    "fetch the revision or give --old-src"
                )
        for variant in variants_of("map-0.4.0") if old_root else []:
            directory = args.scenario_dir / MAP_DIRS[variant]
            stats.label = f"map-0.4.0/{variant}"
            engine = OldEngine(old_root, directory)
            try:
                arms_info["map-0.4.0"] = (
                    f"engine and embedder of release {args.old_ref} ({commit[:12]}) unchanged in "
                    f"a separate process; no embedding endpoint, so its own {engine.settings}; "
                    "default thresholds, nothing tuned (the engine's floor for an embedder that "
                    "does not fail is its abstention_threshold)"
                )
                def build_old(variant=variant, directory=directory, engine=engine) -> MapArm:
                    return OldMapArm(
                        variant,
                        MapStore(directory),
                        None,  # type: ignore[arg-type] - the ranking is the worker's
                        scn,
                        args.earlier,
                        old=engine,
                    )

                old_arm = await run_arm(
                    f"map-0.4.0/{variant}", variant, None, MapArm.decide_default, build_old
                )
                await add_recall(f"map-0.4.0, its floor/{variant}", old_arm, None)
                await add_recall(f"map-0.4.0, floor 0/{variant}", old_arm, 0.0)
            finally:
                engine.close()
        tmp.cleanup()

    for family in ("map", "map-embed", "map-embed-prefixed"):
        if f"{family}>model" not in methods:
            continue
        arm = f"{family}>model/described"
        if chat is None or choice is None:
            skipped.append(f"{arm}: needs the workplace and --chat-url/--chat-model")
            continue
        if "described" not in made_family.get(family, {}) or (
            family != "map" and transport is None
        ):
            skipped.append(f"{arm}: no tuned {family}/described (not run, or no dev questions)")
            continue
        _, fresh = made_family[family]["described"]
        stats.label = arm
        fresh._cache.clear()  # noqa: SLF001

        def replayed(family=family) -> float:
            return transport.replay_extra if transport is not None and family != "map" else 0.0

        out = []
        for q in questions:
            before = replayed()
            started = time.perf_counter()
            # No floor: the map's top candidates whatever they score; the model decides. The
            # questions are ranked joined (earlier turns and the last), as the model sees them.
            scored = await fresh._rank(  # noqa: SLF001
                "\n".join(q.asked), q.profile, scn.usable(q.profile), 0.0
            )
            picks = [k for k, _ in scored.servers[:HANDOVER]]
            sources = [k for k, _ in scored.sources[:HANDOVER]]
            spent = time.perf_counter() - started + (replayed() - before)
            if picks:
                cands = [
                    c
                    for c in cands_of("described", q, args.model_description_chars or 500)
                    if c.server_id in picks
                ]
                outcome = await run_model(chat, choice, cands, q, base=spent)
            else:
                outcome = Outcome([], spent)
            outcome.sources = sources
            outcome.degraded = scored.degraded
            out.append(score(arm, q, outcome, scn, sources=True))
        rows[arm] = out
        arms_info[f"{family}>model"] = (
            f"{family}/described ranks the questions joined (the earlier ones and the last, as "
            f"the model sees them) and hands the model its top {HANDOVER} visible servers "
            "whatever they score (no floor, no abstention); the workplace's model choice, on "
            f"the described text cut at {args.model_description_chars or 500} characters, "
            "decides whether any of them is needed"
        )

    if chat is not None:
        await chat.close()

    return report(
        args,
        scn,
        questions,
        rows,
        tuned,
        arms_info,
        skipped,
        notes,
        {
            "splits": splits,
            "tune_split": tune_split,
            "inputs": inputs,
            "git": git_line,
            "workplace_git": workplace_line,
            "gateway": stats.as_dict(),
            "pairs": pairs,
            "recall": recalls,
        },
    )


async def warm(arm: MapArm, scn: Scenario, floor: float | None) -> None:
    for profile in scn.profiles:
        await arm._rank("warm up", profile, scn.usable(profile), floor)  # noqa: SLF001
    arm._cache.clear()  # noqa: SLF001


def report(args, scn, questions, rows, tuned, arms_info, skipped, notes, meta) -> int:
    splits, tune_split = meta["splits"], meta["tune_split"]
    counts: dict[str, int] = defaultdict(int)
    for q in questions:
        counts[q.split] += 1
    print(
        f"\n{len(scn.servers)} servers, {sum(len(s.tools) for s in scn.servers.values())} tools, "
        f"{len(questions)} questions ({', '.join(f'{k} {v}' for k, v in sorted(counts.items()))}), "
        f"{len(scn.profiles)} profiles"
    )
    print(f"objective of every tuned arm, declared in advance: {OBJECTIVE}")
    for name, text in arms_info.items():
        print(f"{name}: {text}")
    for name, params in tuned.items():
        cut_text = (
            f"cut fixed at {params['cuts'][0]}"
            if len(params["cuts"]) == 1
            else f"cut grid ({len(params['cuts'])}): {params['cuts']}, chosen {params['cut']}"
        )
        print(
            f"{name}: tuned on {params['dev_n']} {params['tune_split']} questions; floor grid "
            f"({len(params['floors'])}): {params['floors']}, chosen {params['floor']}; {cut_text}; "
            f"objective on the tune split {100 * params['dev_obj']:.0f}% (keep a server that "
            f"scores above zero and reaches both the floor and cut x top score; at most "
            f"{MAX_PICKS})"
        )
    for name, params in tuned.items():
        top = params.get("top_score")
        if top:
            fmt = lambda v: "-" if v is None else f"{v:.3f}"  # noqa: E731
            print(
                f"{name}: engine top score on {params['tune_split']}: "
                f"median {fmt(top['need_median'])} for {top['need_n']} questions that need a "
                f"server, {fmt(top['none_median'])} for "
                f"{top['none_n']} that need none (all questions: {fmt(top['all_min'])} to "
                f"{fmt(top['all_max'])})"
            )
    for line in skipped:
        print(f"SKIPPED {line}")
    groups = {arm: groups_of(r, splits) for arm, r in rows.items()}
    comparisons: list[dict[str, Any]] = []
    for split in splits:
        if not counts.get(split):
            print(f"\nno questions in split {split!r}")
            continue
        title = split + (" (tune split: tuned arms are in-sample)" if split == tune_split else "")
        print(render(title, [table_row(a, g[split]) for a, g in groups.items()]))
    for split in splits:
        for category in sorted({q.category for q in questions if q.split == split}):
            print(
                render(
                    f"category {category}, split {split}",
                    [table_row(a, g[f"{split}/{category}"]) for a, g in groups.items()],
                )
            )
    for split in splits:
        if not counts.get(split):
            continue
        print(f"\n95% bootstrap intervals, {split} (percent; {BOOTSTRAPS} resamples of questions)")
        print(intervals(rows, split))
        text, count = paired(rows, split, REFERENCE_ARM)
        if text:
            print(
                f"\nEvery arm against {REFERENCE_ARM} (today's product behaviour), {split} "
                "(McNemar, exact, same questions)"
            )
            print(text)
            print(
                f"Note: {count} comparisons are made here; with several comparisons a single "
                "p-value near 0.05 is not evidence."
            )
    if meta["recall"]:
        print(
            f"\nRecall of the expected servers on the {tune_split} questions that need a server "
            "(ranked without a floor; top-k: share of expected servers within the k best; "
            "all-k: share of questions with every expected server within the k best)"
        )
        print(f"  {'family/variant':<44} {'n':>3}  top-1  top-3  all-1  all-3")
        for r in meta["recall"]:
            print(
                f"  {r['family']:<44} {r['n']:>3}  {100 * r['top1']:4.0f}%  {100 * r['top3']:4.0f}%"
                f"  {100 * r['all1']:4.0f}%  {100 * r['all3']:4.0f}%"
            )
    if meta["pairs"]:
        names = set(rows)
        for first, second in meta["pairs"]:
            missing = [n for n in (first, second) if n not in names]
            if missing:
                print(f"\nSKIPPED --compare {first}:{second}: no such arm {missing}")
        for split in splits:
            if not counts.get(split):
                continue
            items = [
                c
                for first, second in meta["pairs"]
                if first in names and second in names
                for c in mcnemar(rows, split, first, second)
            ]
            comparisons.extend(items)
            if items:
                print(f"\nNamed comparisons, {split} (McNemar, exact, same questions)")
                print(mcnemar_text(items))
    if meta["gateway"]:
        print("\nGateway requests (network = answered by the gateway, cached = read from disk)")
        for label, g in meta["gateway"].items():
            print(
                f"  {label:<32} network {g['network_calls']:>5}  cached {g['cache_hits']:>5}  "
                f"retries {g['retries']:>3}  waited {g['network_seconds']:>8.1f} s"
            )
        total = sum(g["network_calls"] for g in meta["gateway"].values())
        waited = sum(g["network_seconds"] for g in meta["gateway"].values())
        print(f"  total network requests {total}, {waited:.1f} s waiting")
    if notes:
        print("\nData notes")
        for line in notes:
            print(f"  {line}")
    if args.json_out:
        payload = {
            "meta": {
                "questions": [str(f) for f in args.questions or [HERE / "questions.json"]],
                "counts": dict(counts),
                "tune_split": tune_split,
                "splits": splits,
                "objective": OBJECTIVE,
                "earlier": args.earlier,
                "arms": arms_info,
                "skipped": skipped,
                "floor_grid": args.floor_grid,
                "cut_grid": args.cut_grid,
                "ws_floor_grid": args.ws_floor_grid,
                "ws_cut": WS_CUT,
                "git": meta["git"],
                "workplace_git": meta["workplace_git"],
                "input_sha256": meta["inputs"],
            },
            "gateway": meta["gateway"],
            "recall": meta["recall"],
            "comparisons": comparisons,
            "tuned": tuned,
            "data_notes": notes,
            "groups": groups,
            "rows": [r.as_dict() for arm_rows in rows.values() for r in arm_rows],
        }
        args.json_out.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
        print(f"\nwritten: {args.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(parse_args())))
