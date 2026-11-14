"""Refinement suggestions mined from routing telemetry.

The map learns, but never by itself: this module only PROPOSES changes. An
administrator accepts them in the management UI, which writes them as
operator overrides with provenance — reviewable, reversible, versioned with
the rest of the configuration. Autonomous rewriting is deliberately absent:
generated descriptions hallucinate, self-checks miss most bad candidates, and
a feedback loop over usage data amplifies popularity bias and is open to
poisoning by a few crafted requests.

Guardrails, in order of application:

1. Support: a candidate needs `refine_min_occurrences` records from at least
   `refine_min_profiles` distinct role profiles — one user (or one attacker)
   cannot mint a suggestion.
2. Masking: need texts are masked (mail addresses, phone numbers, long digit
   runs, IBAN-like strings) before they appear in any suggestion; the UI lets
   the administrator edit the text before accepting.
3. Injection screen: candidate texts matching instruction-injection shapes are
   dropped (the platform's renderer scans accepted overrides again).
4. Cap: no source receives more than `refine_max_learned_examples` example
   queries in total beyond its declared ones.
5. Counter-check: where a gold set is configured, every map-changing
   suggestion is evaluated on the development part with and without the
   change; a regression is shown as a warning on the suggestion.
6. Memory: rejected suggestions do not come back; accepted ones disappear.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mapstore.loader import parse_source
from mapstore.models import KIND_MCP, Source

logger = logging.getLogger(__name__)

DECISIONS_FILE = "refine-decisions.json"
# Declared examples a source may already carry before learned ones count
# against the cap — authors typically declare 2–5.
_DECLARED_ALLOWANCE = 5

_MASKS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "<mail>"),
    (re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}\b"), "<iban>"),
    (re.compile(r"(?:\+|\b0)\d[\d /-]{6,}\d"), "<phone>"),
    (re.compile(r"\b\d{5,}\b"), "<number>"),
)

_INJECTION = re.compile(
    r"(<\s*/?\s*(important|system|instructions?)\s*>)|"
    r"(\b(ignore|disregard|forget)\b.{0,40}\b(previous|prior|above|all)\b.{0,40}\binstructions?\b)|"
    r"[​⁠﻿]|(<\|[a-z_]+\|>)",
    re.IGNORECASE | re.DOTALL,
)

_TOKEN_RE = re.compile(r"[\wäöüß]+", re.IGNORECASE | re.UNICODE)


def mask(text: str) -> str:
    for pattern, replacement in _MASKS:
        text = pattern.sub(replacement, text)
    return text.strip()


def _key(text: str) -> str:
    return " ".join(_TOKEN_RE.findall(mask(text).lower()))


def _tokens(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall(text.lower()) if len(t) > 2}


def _similar(a: str, b: str, threshold: float = 0.6) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= threshold


def _suggestion_id(kind: str, target: str | None, payload: Any) -> str:
    raw = json.dumps([kind, target, payload], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


class _Group:
    __slots__ = ("count", "profiles", "texts")

    def __init__(self) -> None:
        self.count = 0
        self.profiles: set[str] = set()
        self.texts: dict[str, int] = defaultdict(int)

    def add(self, record: dict) -> None:
        self.count += 1
        self.profiles.add(str(record.get("roles_hash", "")))
        need = record.get("need")
        if need:
            self.texts[mask(str(need))] += 1

    def representative(self) -> str:
        return max(self.texts.items(), key=lambda kv: kv[1])[0] if self.texts else ""

    def evidence(self, days: int) -> dict:
        return {"occurrences": self.count, "profiles": len(self.profiles), "window_days": days}


class Refiner:
    def __init__(self, service: Any, *, decisions_dir: Path | None) -> None:
        self._service = service
        self._settings = service.settings
        self._decisions_path = decisions_dir / DECISIONS_FILE if decisions_dir else None

    # ---------------------------------------------------------- decisions
    def decisions(self) -> dict[str, dict]:
        if self._decisions_path is None or not self._decisions_path.is_file():
            return {}
        try:
            data = json.loads(self._decisions_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def decide(self, suggestion_id: str, decision: str) -> dict:
        if decision not in ("accepted", "rejected"):
            raise ValueError("decision must be accepted or rejected")
        if self._decisions_path is None:
            raise ValueError("no writable state directory configured (KM_TELEMETRY_DIR)")
        data = self.decisions()
        data[suggestion_id] = {"decision": decision, "at": datetime.now(UTC).isoformat()}
        self._decisions_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._decisions_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(self._decisions_path)
        return data[suggestion_id]

    # ----------------------------------------------------------- mining
    def _ok(self, group: _Group) -> bool:
        return (
            group.count >= self._settings.refine_min_occurrences
            and len(group.profiles) >= self._settings.refine_min_profiles
        )

    @staticmethod
    def _clean(text: str) -> str | None:
        text = text.strip()
        if not text or len(text) > 200 or _INJECTION.search(text):
            return None
        return text

    def candidates(self, days: int = 28) -> list[dict]:
        sources = self._service.store.sources
        events = list(self._service.telemetry.events(days=days))
        routes = [e for e in events if e.get("event") == "route"]
        outcomes = [e for e in events if e.get("event") == "outcome"]
        out: list[dict] = []

        # 1. Example queries: needs repeatedly answered by a source that no
        #    declared example resembles.
        answered: dict[tuple[str, str], _Group] = defaultdict(_Group)
        for rec in outcomes:
            if rec.get("outcome") == "answered" and rec.get("need"):
                answered[(rec["source_id"], _key(rec["need"]))].add(rec)
        for (sid, _), group in answered.items():
            source = sources.get(sid)
            text = self._clean(group.representative())
            if source is None or text is None or not self._ok(group):
                continue
            if any(_similar(text, ex) for ex in source.example_queries):
                continue
            cap = _DECLARED_ALLOWANCE + self._settings.refine_max_learned_examples
            if len(source.example_queries) >= cap:
                continue
            out.append(
                {
                    "kind": "example_query",
                    "target": sid,
                    "title": f"Add an example question to {source.system}",
                    "evidence": group.evidence(days),
                    "patch": {"example_queries": [*source.example_queries, text]},
                }
            )

        # 2. Delimitation: a source repeatedly reported as the wrong one, with
        #    a named better source.
        wrong: dict[tuple[str, str], _Group] = defaultdict(_Group)
        for rec in outcomes:
            if rec.get("outcome") == "wrong_source" and rec.get("better_source_id"):
                wrong[(rec["source_id"], rec["better_source_id"])].add(rec)
        for (sid, better), group in wrong.items():
            source, target = sources.get(sid), sources.get(better)
            text = self._clean(group.representative())
            if source is None or target is None or text is None or not self._ok(group):
                continue
            if any(
                nc.instead == better and _similar(nc.what, text, 0.4) for nc in source.not_covered
            ):
                continue
            existing = [
                {"what": nc.what, "instead": nc.instead} if nc.instead else {"what": nc.what}
                for nc in source.not_covered
            ]
            out.append(
                {
                    "kind": "not_covered",
                    "target": sid,
                    "title": f'{source.system}: route "{text}" to {target.system} instead',
                    "evidence": group.evidence(days),
                    "patch": {"not_covered": [*existing, {"what": text, "instead": better}]},
                }
            )

        # 3. Source of truth: a pair repeatedly reported as ambiguous.
        ambiguous: dict[tuple[str, str], _Group] = defaultdict(_Group)
        for rec in routes:
            pair = rec.get("ambiguous") or []
            if len(pair) == 2:
                ambiguous[tuple(sorted(pair))].add(rec)
        answered_by: dict[str, int] = defaultdict(int)
        for rec in outcomes:
            if rec.get("outcome") == "answered":
                answered_by[rec.get("source_id", "")] += 1
        for (a_id, b_id), group in ambiguous.items():
            a, b = sources.get(a_id), sources.get(b_id)
            if a is None or b is None or not self._ok(group):
                continue
            shared = {t.id for t in a.topics} & {t.id for t in b.topics}
            if (
                not shared
                or set(a.source_of_truth_for) & shared
                or set(b.source_of_truth_for) & shared
            ):
                continue
            owner = a if answered_by[a_id] >= answered_by[b_id] else b
            out.append(
                {
                    "kind": "source_of_truth",
                    "target": owner.id,
                    "title": (
                        f"Make {owner.system} the deciding source for "
                        f"{', '.join(sorted(shared))}"
                    ),
                    "evidence": {
                        **group.evidence(days),
                        "answered": {a_id: answered_by[a_id], b_id: answered_by[b_id]},
                    },
                    "patch": {"source_of_truth_for": sorted({*owner.source_of_truth_for, *shared})},
                }
            )

        # 4. Declaration: needs that ended unmapped while undeclared servers
        #    were connected.
        unmapped = _Group()
        for rec in routes:
            if rec.get("abstention_code") == "no_match_unmapped":
                unmapped.add(rec)
        undeclared = [s for s in sources.values() if s.kind == KIND_MCP and s.undeclared]
        if self._ok(unmapped):
            for server in undeclared:
                out.append(
                    {
                        "kind": "declare",
                        "target": server.id,
                        "title": f"Describe what {server.system} knows",
                        "evidence": {
                            **unmapped.evidence(days),
                            "example_need": self._clean(unmapped.representative()),
                        },
                        "declaration": _declaration_template(server),
                    }
                )

        # 5. Gold questions: needs repeatedly and confidently abstained.
        abstained: dict[str, _Group] = defaultdict(_Group)
        for rec in routes:
            if rec.get("abstention_code") == "no_match" and rec.get("need"):
                abstained[_key(rec["need"])].add(rec)
        for group in abstained.values():
            text = self._clean(group.representative())
            if text is None or not self._ok(group):
                continue
            out.append(
                {
                    "kind": "gold_question",
                    "target": None,
                    "title": "Keep this abstention as a gold question",
                    "evidence": group.evidence(days),
                    "gold": {"q": text, "kind": "abstention"},
                }
            )

        decided = self.decisions()
        result = []
        for item in out:
            payload = item.get("patch") or item.get("declaration") or item.get("gold")
            item["id"] = _suggestion_id(item["kind"], item["target"], payload)
            if item["id"] in decided:
                continue
            if item.get("patch"):
                item["override"] = {"sources": {item["target"]: item["patch"]}}
            result.append(item)
        return result

    async def suggestions(self, days: int = 28, goldset: list | None = None) -> list[dict]:
        items = self.candidates(days)
        if goldset:
            from evaluation import evaluate, split

            dev, _ = split(goldset)
            baseline = await evaluate(self._service, dev)
            for item in items:
                if not item.get("patch"):
                    continue
                probe = _ProbeService(self._service, item["target"], item["patch"])
                after = await evaluate(probe, dev)
                item["check"] = {
                    "hit_at_1": [baseline["hit_at_1"], after["hit_at_1"]],
                    "abstention_f1": [baseline["abstention_f1"], after["abstention_f1"]],
                    "regression": _worse(baseline, after),
                }
        return items


def _worse(before: dict, after: dict) -> bool:
    for key in ("hit_at_1", "hit_at_3", "abstention_f1"):
        b, a = before.get(key), after.get(key)
        if b is not None and a is not None and a < b:
            return True
    return False


def _declaration_template(server: Source) -> dict:
    slug = server.id.removeprefix("mcp.")
    return {
        "sources": [
            {
                "id": slug,
                "system": server.system,
                "coverage": server.coverage or "TODO: what can be found here",
                "topics": [],
                "not_covered": [],
                "example_queries": [],
                "access": [
                    {
                        "via": "mcp",
                        "target": server.mcp_server,
                        "key_tools": list(server.key_tools)[:5],
                    }
                ],
            }
        ]
    }


class _ProbeStore:
    """The live store with one entry replaced — for counter-checks only."""

    def __init__(self, base: Any, replacement: Source) -> None:
        self.sources = {**base.sources, replacement.id: replacement}

    def get(self, source_id: str) -> Source | None:
        return self.sources.get(source_id)


class _ProbeService:
    """A MapService view over a probe store; never records telemetry."""

    def __init__(self, service: Any, target: str, patch: dict) -> None:
        from service import MapService

        original = service.store.get(target)
        raw = {**original.raw, **patch}
        # A fresh identity keeps the engine from serving the cached centroid
        # of the unpatched entry.
        raw["content_hash"] = (
            "probe:"
            + hashlib.sha256(
                json.dumps(raw, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:16]
        )
        self._inner = MapService(
            service.settings,
            _ProbeStore(service.store, parse_source(raw)),
            service.engine,
            service.telemetry,
        )

    async def route(self, *args, **kwargs):
        kwargs["record"] = False
        return await self._inner.route(*args, **kwargs)
