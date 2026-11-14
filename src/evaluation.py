"""Gold-set evaluation of the map's routing.

A gold set is a YAML document:

    questions:
      - q: "What does product Z cost?"
        kind: single            # single | multi | abstention
        expect: [erp.main]      # source ids; all of them for multi
        roles: [sales]          # optional: evaluate as this role set

Questions are routed through MapService exactly as a caller would see them
(role trimming, kinds, abstention codes), without writing telemetry.

Reported per run: Hit@1 and Hit@3 (single), completeness@3 (multi), mean
reciprocal rank (single), abstention precision/recall/F1. With ten or more
questions the set is split deterministically into a development part (70 %)
and a held-out part (30 %, by a hash of the question text): refinement checks
use only the development part, so the held-out score stays an honest measure
of whether learned changes generalise.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

HOLDOUT_SHARE = 0.3
MIN_FOR_SPLIT = 10


class GoldsetError(Exception):
    """The gold set file is missing or malformed."""


@dataclass(frozen=True)
class GoldQuestion:
    q: str
    kind: str
    expect: tuple[str, ...]
    roles: frozenset[str] | None

    @property
    def holdout(self) -> bool:
        digest = hashlib.sha256(self.q.strip().lower().encode("utf-8")).digest()
        return digest[0] / 255.0 < HOLDOUT_SHARE


def load_goldset(path: str | Path) -> list[GoldQuestion]:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise GoldsetError(f"gold set unreadable: {exc}") from exc
    questions = data.get("questions") if isinstance(data, dict) else None
    if not isinstance(questions, list):
        raise GoldsetError("gold set needs a top-level 'questions' list")
    parsed: list[GoldQuestion] = []
    for i, item in enumerate(questions):
        if not isinstance(item, dict) or not item.get("q"):
            raise GoldsetError(f"question #{i + 1} needs a 'q' text")
        kind = str(item.get("kind", "single"))
        if kind not in ("single", "multi", "abstention"):
            raise GoldsetError(f"question #{i + 1}: unknown kind {kind!r}")
        roles = item.get("roles")
        parsed.append(
            GoldQuestion(
                q=str(item["q"]),
                kind=kind,
                expect=tuple(str(x) for x in item.get("expect") or ()),
                roles=frozenset(str(r) for r in roles) if isinstance(roles, list) else None,
            )
        )
    return parsed


def split(questions: list[GoldQuestion]) -> tuple[list[GoldQuestion], list[GoldQuestion]]:
    """(development, held-out). Small sets are not split."""
    if len(questions) < MIN_FOR_SPLIT:
        return questions, []
    dev = [q for q in questions if not q.holdout]
    hold = [q for q in questions if q.holdout]
    return dev, hold


def _f1(p: float, r: float) -> float:
    return 2 * p * r / (p + r) if (p + r) else 0.0


async def evaluate(service: Any, questions: list[GoldQuestion]) -> dict:
    """Run the questions through `service.route` and score them."""
    from service import Viewer  # local: avoids an import cycle at module load

    singles = multis = 0
    hit1 = hit3 = comp3 = 0
    rr: list[float] = []
    abst_tp = abst_fp = abst_fn = 0
    rows: list[dict] = []

    for item in questions:
        viewer = Viewer(roles=item.roles if item.roles is not None else None)
        routed = await service.route(viewer, item.q, k=5, record=False)
        ranked = [r["source_id"] for r in routed["results"]]
        abstained = bool(routed["abstention"])
        ok = False
        if item.kind == "abstention":
            if abstained:
                abst_tp += 1
                ok = True
            else:
                abst_fn += 1
        else:
            if abstained:
                abst_fp += 1
            if item.kind == "single":
                singles += 1
                want = set(item.expect)
                if ranked[:1] and ranked[0] in want:
                    hit1 += 1
                    ok = True
                if want & set(ranked[:3]):
                    hit3 += 1
                rank = next((i + 1 for i, sid in enumerate(ranked) if sid in want), None)
                rr.append(1.0 / rank if rank else 0.0)
            else:
                multis += 1
                if set(item.expect) <= set(ranked[:3]):
                    comp3 += 1
                    ok = True
        rows.append(
            {
                "q": item.q,
                "kind": item.kind,
                "expect": list(item.expect),
                "got": ranked[:3],
                "abstention": abstained,
                "abstention_code": routed.get("abstention_code"),
                "ok": ok,
                "holdout": item.holdout if len(questions) >= MIN_FOR_SPLIT else False,
            }
        )

    precision = abst_tp / (abst_tp + abst_fp) if (abst_tp + abst_fp) else 0.0
    recall = abst_tp / (abst_tp + abst_fn) if (abst_tp + abst_fn) else 0.0
    return {
        "questions": len(questions),
        "hit_at_1": round(hit1 / singles, 3) if singles else None,
        "hit_at_3": round(hit3 / singles, 3) if singles else None,
        "completeness_at_3": round(comp3 / multis, 3) if multis else None,
        "mrr": round(sum(rr) / len(rr), 3) if rr else None,
        "abstention_precision": round(precision, 3),
        "abstention_recall": round(recall, 3),
        "abstention_f1": round(_f1(precision, recall), 3),
        "rows": rows,
    }


async def evaluate_split(service: Any, questions: list[GoldQuestion]) -> dict:
    dev, hold = split(questions)
    result = {"all": await evaluate(service, questions)}
    if hold:
        result["development"] = await evaluate(service, dev)
        result["holdout"] = await evaluate(service, hold)
    return result
