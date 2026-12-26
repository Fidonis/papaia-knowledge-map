"""Scorers: the ways the engine can turn a need into one score per source.

The engine ranks by whatever a `Scorer` returns and does not care how it was
computed. Two exist: the embedding scorer (cosine against one centroid per
source) and the word scorer (`words.WordMatcher`). When an embedding endpoint
is configured it ranks; the word scorer takes over for a request on which the
embedding endpoint fails, and when no endpoint is configured.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Protocol

from mapstore.models import KIND_AGENT, Source

from .embedder import Embedder
from .words import WordMatcher


class Scorer(Protocol):
    async def scores(
        self,
        need: str,
        sources: list[Source],
        ephemeral: frozenset[str],
        exclude: frozenset[str] = frozenset(),
    ) -> dict[str, float]:
        """One score per source id. Sources whose id is in `ephemeral` (an
        administrator's unsaved draft) must not be cached. `exclude` names saved
        entries a draft replaces: they take no part in word rarity."""
        ...


def _identity(source: Source) -> str:
    return source.content_hash or source.routing_text()[:256]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


class EmbeddingScorer:
    """Cosine of the embedded need against one centroid per source.

    Centroids are cached per (id, content identity): a rendered map only
    changes when the renderer rewrites it, so re-embedding per request would be
    pure waste."""

    def __init__(self, embedder: Embedder) -> None:
        self._embedder = embedder
        self._centroids: dict[tuple[str, str], list[float]] = {}

    async def scores(
        self,
        need: str,
        sources: list[Source],
        ephemeral: frozenset[str] = frozenset(),
        exclude: frozenset[str] = frozenset(),
    ) -> dict[str, float]:
        # Drafts are looked up in a per-call copy, so they never enter the cache.
        local = dict(self._centroids) if ephemeral else self._centroids
        missing = [s for s in sources if (s.id, _identity(s)) not in local]
        if missing:
            vectors = await self._embedder.embed([s.routing_text() for s in missing])
            for source, vector in zip(missing, vectors, strict=True):
                local[(source.id, _identity(source))] = vector
                if source.id not in ephemeral:
                    self._centroids[(source.id, _identity(source))] = vector
        need_vector = (await self._embedder.embed([need]))[0]
        return {s.id: _dot(need_vector, local[(s.id, _identity(s))]) for s in sources}


class WordScorer:
    """Scores by the structured word match, in 0..1. `population` returns, for
    the sources being ranked, the sources of the whole map of the same kind
    (entries or agents), over which word rarity is counted."""

    def __init__(
        self,
        matcher: WordMatcher | None = None,
        population: Callable[[list[Source]], Iterable[Source]] = lambda _sources: (),
    ) -> None:
        self._matcher = matcher or WordMatcher()
        self._population = population

    async def scores(
        self,
        need: str,
        sources: list[Source],
        ephemeral: frozenset[str] = frozenset(),
        exclude: frozenset[str] = frozenset(),
    ) -> dict[str, float]:
        agents = any(s.kind == KIND_AGENT for s in sources)
        return self._matcher.scores(
            need,
            sources,
            ephemeral,
            self._population(sources),
            exclude,
            "agents" if agents else "sources",
        )
