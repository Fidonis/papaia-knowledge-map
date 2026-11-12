"""Append-only routing telemetry.

One JSONL line per routing decision: the distilled need, the shortlist with
scores, and the outcome shape. This is the raw material for (a) the gold-set
evaluation, (b) example-query enrichment of the map, and (c) a learned router
once enough decisions exist.

Privacy: the caller is recorded only as a hash over the sorted role set —
enough to analyse routing per permission profile, never per person. Writing is
best-effort: telemetry must not be able to fail a request.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class Telemetry:
    def __init__(self, directory: str | None) -> None:
        self._dir = Path(directory) if directory else None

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
    ) -> None:
        if self._dir is None:
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            day = datetime.now(UTC).strftime("%Y-%m-%d")
            line = json.dumps(
                {
                    "ts": datetime.now(UTC).isoformat(),
                    "need": need,
                    "domain": domain,
                    "roles_hash": hashlib.sha256(
                        ",".join(sorted(roles)).encode("utf-8")
                    ).hexdigest()[:16],
                    "shortlist": [
                        {"id": sid, "score": round(score, 4)} for sid, score in shortlist
                    ],
                    "abstention": abstention,
                    "ambiguous": ambiguous,
                    "degraded": degraded,
                },
                ensure_ascii=False,
            )
            with (self._dir / f"routing-{day}.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            logger.warning("telemetry write failed: %s", exc)
