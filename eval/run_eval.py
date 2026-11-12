"""Gold-set evaluation of the routing engine.

Run from inside src/ (the uv project root):

    KM_MAP_DIR=/path/to/map uv run python ../eval/run_eval.py ../eval/goldenset.yaml

Reports, per k: Hit@k (single), completeness@k (multi: all required sources in
the top k), abstention precision/recall, and the mean reciprocal rank of
single-source questions. Uses the embedder configured through KM_EMBEDDING_*;
without one it measures the lexical fallback — label results accordingly.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mapstore.loader import MapStore  # noqa: E402
from routing.embedder import build_embedder  # noqa: E402
from routing.engine import RoutingEngine  # noqa: E402

K_VALUES = (1, 3, 5)


async def evaluate(goldenset_path: str) -> int:
    data = yaml.safe_load(Path(goldenset_path).read_text(encoding="utf-8"))
    questions = data["questions"]

    store = MapStore(os.environ.get("KM_MAP_DIR", "/map"))
    embedder = build_embedder(
        os.environ.get("KM_EMBEDDING_API_URL"),
        os.environ.get("KM_EMBEDDING_API_KEY"),
        os.environ.get("KM_EMBEDDING_MODEL", "nomic-embed-text"),
    )
    engine = RoutingEngine(
        store,
        embedder,
        abstention_threshold=float(os.environ.get("KM_ABSTENTION_THRESHOLD", "0.25")),
        ambiguity_margin=float(os.environ.get("KM_AMBIGUITY_MARGIN", "0.05")),
    )
    sources = list(store.sources.values())

    hits = {k: 0 for k in K_VALUES}
    comp = {k: 0 for k in K_VALUES}
    singles = multis = abstentions = 0
    abstained_correct = abstained_total = should_abstain = 0
    reciprocal_ranks: list[float] = []
    misses: list[str] = []

    for item in questions:
        question, kind = item["q"], item["kind"]
        expected = set(item.get("expect") or [])
        result = await engine.rank(question, sources, k=max(K_VALUES))
        ranked_ids = [entry.source.id for entry in result.ranked]

        if result.abstention:
            abstained_total += 1
        if kind == "abstention":
            should_abstain += 1
            abstentions += 1
            if result.abstention:
                abstained_correct += 1
            else:
                misses.append(f"[abstention missed] {question} -> {ranked_ids[:3]}")
            continue
        if result.abstention:
            misses.append(f"[wrongly abstained] {question}")
            if kind == "single":
                singles += 1
                reciprocal_ranks.append(0.0)
            else:
                multis += 1
            continue

        if kind == "single":
            singles += 1
            target = next(iter(expected))
            rank = ranked_ids.index(target) + 1 if target in ranked_ids else 0
            reciprocal_ranks.append(1.0 / rank if rank else 0.0)
            for k in K_VALUES:
                if target in ranked_ids[:k]:
                    hits[k] += 1
            if target != (ranked_ids[0] if ranked_ids else None):
                misses.append(f"[miss] {question} -> {ranked_ids[:3]} (expected {target})")
        elif kind == "multi":
            multis += 1
            for k in K_VALUES:
                if expected.issubset(set(ranked_ids[:k])):
                    comp[k] += 1
            if not expected.issubset(set(ranked_ids[: max(K_VALUES)])):
                misses.append(f"[incomplete] {question} -> {ranked_ids} (expected {sorted(expected)})")

    print(f"gold set: {len(questions)} questions "
          f"({singles} single, {multis} multi, {abstentions} abstention)")
    embed_mode = "api" if os.environ.get("KM_EMBEDDING_API_URL") else "lexical-fallback"
    print(f"embedder: {embed_mode}\n")
    for k in K_VALUES:
        hit_rate = hits[k] / singles if singles else 0.0
        comp_rate = comp[k] / multis if multis else 0.0
        print(f"  Hit@{k}: {hit_rate:6.1%}    COMP@{k}: {comp_rate:6.1%}")
    mrr = sum(reciprocal_ranks) / len(reciprocal_ranks) if reciprocal_ranks else 0.0
    print(f"  MRR (single): {mrr:.3f}")
    if should_abstain:
        recall = abstained_correct / should_abstain
        precision = abstained_correct / abstained_total if abstained_total else 0.0
        print(f"  abstention recall: {recall:.1%}  precision: {precision:.1%}")
    if misses:
        print("\nworst offenders:")
        for line in misses[:15]:
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(asyncio.run(evaluate(sys.argv[1])))
