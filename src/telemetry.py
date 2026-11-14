"""Append-only routing telemetry.

One JSONL line per event:

route    a routing decision: the distilled need, the shortlist with scores,
         the outcome shape (abstention code, ambiguity, degradation)
outcome  what the caller reported back after using a source (answered,
         partial, empty, wrong_source, optionally the better source)

This is the raw material for the gold set, for the refinement suggestions and
for a learned router once enough decisions exist.

Privacy: the caller is recorded only as a hash over the sorted role set —
enough to analyse routing per permission profile, never per person. Need texts
are still personal data as soon as they derive from a user question, so:
records older than the retention window are deleted on write, learning mode
`off` drops need texts entirely, and nothing here ever leaves the server
unaggregated (see refine.py / admin API). Writing is best-effort: telemetry
must not be able to fail a request.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

EVENT_ROUTE = "route"
EVENT_OUTCOME = "outcome"

OUTCOMES = ("answered", "partial", "empty", "wrong_source")


def roles_hash(roles: frozenset[str]) -> str:
    return hashlib.sha256(",".join(sorted(roles)).encode("utf-8")).hexdigest()[:16]


class Telemetry:
    def __init__(
        self,
        directory: str | None,
        *,
        retention_days: int = 30,
        learning_mode: str = "aggregate",
    ) -> None:
        self._dir = Path(directory) if directory and retention_days > 0 else None
        self._retention = timedelta(days=retention_days)
        self._learning_mode = learning_mode
        self._last_prune: str | None = None

    @property
    def enabled(self) -> bool:
        return self._dir is not None

    @property
    def directory(self) -> Path | None:
        return self._dir

    def record(
        self,
        *,
        need: str,
        domain: str | None,
        roles: frozenset[str],
        shortlist: list[tuple[str, float]],
        abstention: bool,
        ambiguous: list[str],
        degraded: bool = False,
        abstention_code: str | None = None,
        channel: str = "mcp",
    ) -> None:
        self._write(
            {
                "event": EVENT_ROUTE,
                "need": self._need(need),
                "domain": domain,
                "roles_hash": roles_hash(roles),
                "shortlist": [{"id": sid, "score": round(score, 4)} for sid, score in shortlist],
                "abstention": abstention,
                "abstention_code": abstention_code,
                "ambiguous": ambiguous,
                "degraded": degraded,
                "channel": channel,
            }
        )

    def record_outcome(
        self,
        *,
        need: str,
        roles: frozenset[str],
        source_id: str,
        outcome: str,
        better_source_id: str | None = None,
    ) -> None:
        self._write(
            {
                "event": EVENT_OUTCOME,
                "need": self._need(need),
                "roles_hash": roles_hash(roles),
                "source_id": source_id,
                "outcome": outcome,
                "better_source_id": better_source_id,
            }
        )

    def events(self, days: int | None = None) -> Iterator[dict]:
        """All records of the last `days` days (all retained ones if None),
        oldest first. Unknown or torn lines are skipped."""
        if self._dir is None or not self._dir.is_dir():
            return
        cutoff = None
        if days is not None:
            cutoff = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        for path in sorted(self._dir.glob("routing-*.jsonl")):
            day = path.stem.removeprefix("routing-")
            if cutoff and day < cutoff:
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    # v0.1 lines carry no event field — they are routes.
                    record.setdefault("event", EVENT_ROUTE)
                    yield record

    def _need(self, need: str) -> str | None:
        return None if self._learning_mode == "off" else need

    def _write(self, record: dict) -> None:
        if self._dir is None:
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            now = datetime.now(UTC)
            day = now.strftime("%Y-%m-%d")
            self._prune(now, day)
            line = json.dumps({"ts": now.isoformat(), **record}, ensure_ascii=False)
            with (self._dir / f"routing-{day}.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            logger.warning("telemetry write failed: %s", exc)

    def _prune(self, now: datetime, day: str) -> None:
        """Delete day files past the retention window, once per day."""
        if self._dir is None or self._last_prune == day:
            return
        self._last_prune = day
        cutoff = (now - self._retention).strftime("%Y-%m-%d")
        for path in self._dir.glob("routing-*.jsonl"):
            if path.stem.removeprefix("routing-") < cutoff:
                try:
                    path.unlink()
                except OSError as exc:
                    logger.warning("telemetry prune failed for %s: %s", path.name, exc)
