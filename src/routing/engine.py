"""The routing engine: rank visible sources for a distilled information need.

Shape of the decision, in order:

1. Deterministic RBAC trimming happened before this module is called — the
   engine only ever sees sources the caller may know about.
2. A score per source from a `Scorer`: embedding cosine against one centroid
   per source when an embedding endpoint is configured, otherwise the word
   matcher over the structured fields of the source (no model needed).
3. Negative knowledge: a need that matches a source's `not_covered` terms
   demotes that source and boosts the declared `instead` target. Thematically
   adjacent-but-wrong sources are the dominant real-world failure mode, and
   this is the one signal a tool description cannot carry.
4. Graded matches instead of a binary pick, an explicit ambiguity report when
   the top candidates are too close to call, and calibrated abstention when
   nothing clears the relevance floor: an honest "no source" beats a
   confident wrong route.

All thresholds are configuration, meant to be calibrated against the
deployment's gold set (eval/), not tuned in code.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import httpx

from mapstore.loader import MapStore
from mapstore.models import KIND_AGENT, KIND_MCP, KIND_REFERENCE, KIND_SOURCE, Source

from .embedder import Embedder
from .scoring import EmbeddingScorer, Scorer, WordScorer
from .words import Term, has_close_match, terms

logger = logging.getLogger(__name__)

# Score adjustments for negative-knowledge hits. Multiplicative demotion keeps
# the demoted source in the list (it may still be right), the additive boost
# lifts the declared alternative without letting it skip the relevance floor.
_NOT_COVERED_DEMOTION = 0.5
_INSTEAD_BOOST = 0.1

MATCH_EXACT = "exact"
MATCH_STRONG = "strong"
MATCH_PARTIAL = "partial"
MATCH_FALLBACK = "fallback"

_MATCH_ORDER = {MATCH_FALLBACK: 0, MATCH_PARTIAL: 1, MATCH_STRONG: 2, MATCH_EXACT: 3}


@dataclass
class RankedSource:
    source: Source
    score: float
    match: str = MATCH_FALLBACK
    why: list[str] = field(default_factory=list)
    redirected_from: str | None = None


@dataclass
class RoutingResult:
    ranked: list[RankedSource]
    abstention: bool
    abstention_reason: str | None
    ambiguous: list[str]
    # Machine-readable abstention reason: no_visible_sources | no_match. The
    # service layer refines no_match into no_match_unmapped when connected
    # servers exist that no source declares.
    abstention_code: str | None = None
    # How this request was ranked: "embedding" or "lexical" (the word matcher
    # alone: no endpoint configured, or the endpoint failed, see `degraded`).
    mode: str = "embedding"
    # True when the embedding backend failed and this request was ranked by
    # the word matcher alone: callers must know the scores are coarse, or an
    # outage turns into fleet-wide confident wrong answers.
    degraded: bool = False


_TOKEN_RE = re.compile(r"[\wäöüß]+", re.IGNORECASE | re.UNICODE)


def _legacy_tokens(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall(text.lower()) if len(t) > 2}


def _legacy_overlap(need_tokens: set[str], phrase: str) -> bool:
    """Plain-token overlap of 0.4.0, kept for requests an embedder ranked."""
    phrase_tokens = _legacy_tokens(phrase)
    if not phrase_tokens:
        return False
    return len(need_tokens & phrase_tokens) / len(phrase_tokens) >= 0.5


def _overlap(need_terms: list[Term], phrase: str) -> bool:
    """Do at least half of the content words of `phrase` occur in the need?

    Words are compared after the matcher's normalisation, so a note declared
    as "Rechnung" fires on a need that says "Rechnungen"."""
    phrase_terms = terms(phrase)
    if not phrase_terms:
        return False
    hits = sum(1 for term in phrase_terms if has_close_match(need_terms, term))
    return hits / len(phrase_terms) >= 0.5


class RoutingEngine:
    def __init__(
        self,
        store: MapStore,
        embedder: Embedder | None,
        *,
        abstention_threshold: float,
        ambiguity_margin: float,
        lexical_abstention_threshold: float | None = None,
    ) -> None:
        """`embedder` is None on installations without an embedding model: the
        word matcher then ranks alone and `lexical_abstention_threshold` is the
        floor (it defaults to `abstention_threshold`).

        With an embedder, scores, floor, grades, ambiguity and the matching of
        negative knowledge are exactly those of 0.4.0 (the plain-token overlap
        of `_legacy_overlap`). A request on which the embedder fails is ranked
        by the word matcher alone with the lexical floor, matches negative
        knowledge by the matcher's normalisation, and is marked degraded."""
        self._store = store
        self._abstention_threshold = abstention_threshold
        self._ambiguity_margin = ambiguity_margin
        # The word matcher scores in a different space than the dense
        # embedder, so an abstention floor calibrated against embeddings
        # would abstain on nearly everything without one.
        self._lexical_abstention_threshold = (
            abstention_threshold
            if lexical_abstention_threshold is None
            else lexical_abstention_threshold
        )
        self._words: Scorer = WordScorer(population=self._population)
        self._primary: Scorer = self._words if embedder is None else EmbeddingScorer(embedder)
        self._has_embedder = embedder is not None

    @property
    def mode(self) -> str:
        """How requests are ranked while the embedder works: "embedding", or
        "lexical" on an installation without an embedding endpoint."""
        return "embedding" if self._has_embedder else "lexical"

    def _population(self, ranked: list[Source]) -> list[Source]:
        """The sources over which word rarity is counted: everything of the same
        kind the map holds, not only what this caller may see. Agents are ranked
        apart from the entries, so they are counted among themselves."""
        if any(s.kind == KIND_AGENT for s in ranked):
            return [s for s in self._store.sources.values() if s.kind == KIND_AGENT]
        return [
            s
            for s in self._store.sources.values()
            if s.kind in (KIND_SOURCE, KIND_REFERENCE) or (s.kind == KIND_MCP and s.undeclared)
        ]

    async def rank(
        self,
        need: str,
        sources: list[Source],
        *,
        k: int,
        ephemeral: frozenset[str] = frozenset(),
        exclude: frozenset[str] = frozenset(),
    ) -> RoutingResult:
        """Rank `sources` for `need`. Sources whose id is in `ephemeral` (an
        administrator's unsaved draft) are scored without caching their
        centroid: a draft changes with every keystroke and must not fill the
        cache that serves the rendered map. `exclude` names saved entries that a
        draft replaces: they stay out of the word rarity, so a preview scores
        like the saved entry would."""
        if not sources:
            return RoutingResult(
                ranked=[],
                abstention=True,
                abstention_reason="no sources are visible to this caller",
                ambiguous=[],
                abstention_code="no_visible_sources",
                mode=self.mode,
            )

        k = max(1, k)
        degraded = False
        mode = self.mode
        try:
            scores = await self._primary.scores(need, sources, ephemeral, exclude)
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            logger.warning(
                "embedding backend failed (%s); routing this request with the word matcher alone",
                exc,
            )
            degraded = True
            mode = "lexical"
            scores = await self._words.scores(need, sources, ephemeral, exclude)
        floor = (
            self._abstention_threshold
            if self._has_embedder and not degraded
            else self._lexical_abstention_threshold
        )
        if self._has_embedder and not degraded:
            legacy_tokens = _legacy_tokens(need)

            def overlaps(phrase: str) -> bool:
                return _legacy_overlap(legacy_tokens, phrase)

        else:
            need_terms = terms(need)

            def overlaps(phrase: str) -> bool:
                return _overlap(need_terms, phrase)

        by_id = {source.id: source for source in sources}
        entries = {
            source.id: RankedSource(source=source, score=scores[source.id])
            for source in sources
        }

        # Negative knowledge: demote declared non-coverage, boost the target.
        for source in sources:
            for item in source.not_covered:
                if not overlaps(item.what):
                    continue
                entry = entries[source.id]
                # Demotion shrinks a positive score and sinks a negative one —
                # halving a negative cosine would RAISE the demoted source.
                if entry.score >= 0:
                    entry.score *= _NOT_COVERED_DEMOTION
                else:
                    entry.score /= _NOT_COVERED_DEMOTION
                entry.why.append(f"declares not covered: {item.what!r}")
                if item.instead and item.instead in by_id:
                    # Boost only targets whose own relevance already clears
                    # the floor: a redirect reorders qualified candidates, it
                    # must not turn an abstention into a confident route.
                    if scores[item.instead] < floor:
                        continue
                    target = entries[item.instead]
                    target.score += _INSTEAD_BOOST
                    target.redirected_from = source.id
                    target.why.append(
                        f"{source.id} redirects {item.what!r} here"
                    )

        # Counter-examples carry the same negative-knowledge signal as
        # not_covered, just without a redirect target: a need matching an
        # author-declared "must NOT land here" query demotes the source.
        for source in sources:
            for example in source.counter_examples:
                if not overlaps(example):
                    continue
                entry = entries[source.id]
                if entry.score >= 0:
                    entry.score *= _NOT_COVERED_DEMOTION
                else:
                    entry.score /= _NOT_COVERED_DEMOTION
                entry.why.append(f"matches counter-example: {example!r}")
                break

        ranked = sorted(entries.values(), key=lambda e: e.score, reverse=True)

        # Abstention, ambiguity and grades are judged on the score order —
        # the source-of-truth swap below reorders near-ties for presentation,
        # and a below-threshold owner moved to the front must not turn an
        # answerable need into an abstention.
        top = ranked[0]
        if top.score < floor:
            return RoutingResult(
                ranked=[],
                abstention=True,
                abstention_reason=(
                    "no source clears the relevance floor for this need; "
                    "broaden the need or treat the answer as not available "
                    "in the mapped sources"
                ),
                ambiguous=[],
                degraded=degraded,
                mode=mode,
                abstention_code="no_match",
            )

        self._grade(ranked)

        ambiguous: list[str] = []
        if len(ranked) > 1 and (top.score - ranked[1].score) < self._ambiguity_margin:
            ambiguous = [e.source.id for e in ranked[:2]]

        # Source-of-truth tiebreak: on a near-tie between sources sharing a
        # topic, the declared owner of that topic goes first.
        ranked = self._apply_source_of_truth(ranked)

        return RoutingResult(
            ranked=ranked[:k],
            abstention=False,
            abstention_reason=None,
            ambiguous=ambiguous,
            degraded=degraded,
            mode=mode,
        )

    def _grade(self, ranked: list[RankedSource]) -> None:
        top_score = ranked[0].score
        for position, entry in enumerate(ranked):
            relative = entry.score / top_score if top_score > 0 else 0.0
            if position == 0:
                gap = top_score - (ranked[1].score if len(ranked) > 1 else 0.0)
                entry.match = MATCH_EXACT if gap >= 0.15 else MATCH_STRONG
            elif relative >= 0.8:
                entry.match = MATCH_STRONG
            elif relative >= 0.6:
                entry.match = MATCH_PARTIAL
            else:
                entry.match = MATCH_FALLBACK
            entry.why.insert(0, f"relevance {entry.score:.2f}")

    def _apply_source_of_truth(self, ranked: list[RankedSource]) -> list[RankedSource]:
        for i in range(len(ranked) - 1):
            a, b = ranked[i], ranked[i + 1]
            if (a.score - b.score) >= self._ambiguity_margin:
                continue
            shared = self._shared_topics(a.source, b.source)
            if not shared:
                continue
            a_owns = any(t in a.source.source_of_truth_for for t in shared)
            b_owns = any(t in b.source.source_of_truth_for for t in shared)
            if a_owns == b_owns:
                continue  # neither or both claim the topic — nothing to decide
            owner = a if a_owns else b
            owner.why.append("source of truth for the contested topic")
            if owner is b:
                ranked[i], ranked[i + 1] = b, a
                # The tiebreak declares the owner the better answer, so it
                # inherits at least the grade of the entry it displaces — a
                # top result graded below its runner-up would steer an agent
                # that prefers the best grade straight back to the loser.
                if _MATCH_ORDER[b.match] < _MATCH_ORDER[a.match]:
                    b.match = a.match
        return ranked

    @staticmethod
    def _shared_topics(a: Source, b: Source) -> set[str]:
        return {t.id for t in a.topics} & {t.id for t in b.topics}
