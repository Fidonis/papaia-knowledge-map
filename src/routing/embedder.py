"""Embedding backends for the routing engine.

Two implementations behind one interface:

* ApiEmbedder — any OpenAI-compatible /v1/embeddings endpoint (LiteLLM in the
  papAIa stack, so the model stays local on local-first installations).
* LexicalEmbedder — a deterministic bag-of-tokens scorer used when no
  embedding endpoint is configured, as the engine's per-request fallback when
  the endpoint fails, and in tests. Weaker, but it keeps the server
  functional with zero model dependencies.

Both return unit-length vectors so the engine can rank by dot product.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

import httpx

_TOKEN_RE = re.compile(r"[\wäöüß]+", re.IGNORECASE | re.UNICODE)
_LEXICAL_DIM = 512


class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


def _normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0:
        return vector
    return [v / norm for v in vector]


class ApiEmbedder:
    def __init__(self, *, api_url: str, api_key: str | None, model: str) -> None:
        self._url = api_url.rstrip("/") + "/embeddings"
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._model = model
        # One client for the process: per-call clients would renegotiate the
        # connection on every request.
        self._client = httpx.AsyncClient(timeout=30)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        response = await self._client.post(
            self._url,
            headers=self._headers,
            json={"model": self._model, "input": texts},
        )
        response.raise_for_status()
        data = response.json().get("data")
        # Shape-validate the 200 body: a gateway may answer with an error
        # object or nulls, and the engine's fallback only catches named
        # exceptions — a malformed body must become a ValueError here.
        if not isinstance(data, list) or len(data) != len(texts):
            raise ValueError("unexpected embeddings response shape")
        # The API may reorder; index field restores request order.
        ordered = sorted(data, key=lambda item: item.get("index", 0))
        vectors: list[list[float]] = []
        for item in ordered:
            embedding = item.get("embedding") if isinstance(item, dict) else None
            if not isinstance(embedding, list) or not embedding:
                raise ValueError("unexpected embeddings response shape")
            vectors.append(_normalize(embedding))
        return vectors


class LexicalEmbedder:
    """Hashed bag-of-tokens vectors: no model, no network, stable across runs.

    Deliberately simple — the point is a working, calibratable fallback and a
    hermetic test target, not state-of-the-art retrieval quality.
    """

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    @staticmethod
    def _vector(text: str) -> list[float]:
        vector = [0.0] * _LEXICAL_DIM
        for token in _TOKEN_RE.findall(text.lower()):
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % _LEXICAL_DIM
            vector[index] += 1.0
        return _normalize(vector)


def build_embedder(api_url: str | None, api_key: str | None, model: str) -> Embedder:
    if api_url:
        return ApiEmbedder(api_url=api_url, api_key=api_key, model=model)
    return LexicalEmbedder()
