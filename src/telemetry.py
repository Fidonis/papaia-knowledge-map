"""Append-only routing telemetry.

One JSONL line per event:

route    a routing decision: the distilled need, the shortlist with scores,
         the outcome shape (abstention code, ambiguity, degradation)
outcome  what the caller reported back after using a source (answered,
         partial, empty, wrong_source, optionally the better source)

This is the raw material for the gold set, for the refinement suggestions and
for a learned router once enough decisions exist.

Privacy: the caller is recorded only as a keyed hash (HMAC-SHA256) over the
sorted role set — enough to analyse routing per permission profile, never per
person. The key is a random per-installation salt kept next to the records
(mode 0600), so a hash cannot be matched against role sets precomputed
elsewhere. Need texts
are still personal data as soon as they derive from a user question, so:
records older than the retention window are deleted on write, and nothing here
ever leaves the server unaggregated (see refine.py / admin API). The learning
mode decides what a record keeps:

off        no need or domain texts at all
aggregate  (default) need and domain texts masked at write time (mail
           addresses, phone numbers, IBAN-like strings, long digit runs) and
           timestamps at day precision — pseudonymised, aggregated material
           for suggestions
full       need and domain texts verbatim and full timestamps

Writing is best-effort: telemetry must not be able to fail a request.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from masking import mask

logger = logging.getLogger(__name__)

EVENT_ROUTE = "route"
EVENT_OUTCOME = "outcome"

OUTCOMES = ("answered", "partial", "empty", "wrong_source")
SALT_FILE = "telemetry-salt"


def roles_hash(roles: frozenset[str], key: bytes = b"") -> str:
    message = ",".join(sorted(roles)).encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()[:16]


def _load_salt(directory: Path) -> bytes:
    """The installation's salt, created on first use with mode 0600."""
    path = directory / SALT_FILE
    directory.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        salt = path.read_bytes()
        if len(salt) >= 16:
            return salt
        raise OSError(f"{path} is truncated") from None
    salt = secrets.token_bytes(32)
    with os.fdopen(fd, "wb") as fh:
        fh.write(salt)
    return salt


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
        self._salt: bytes | None = None

    @property
    def enabled(self) -> bool:
        return self._dir is not None

    @property
    def directory(self) -> Path | None:
        return self._dir

    def roles_hash(self, roles: frozenset[str]) -> str:
        return roles_hash(roles, self._key())

    def _key(self) -> bytes:
        if self._salt is None:
            try:
                self._salt = _load_salt(self._dir) if self._dir else secrets.token_bytes(32)
            except OSError as exc:
                # Hashes stay unlinkable, only not comparable across restarts.
                logger.warning("telemetry salt unavailable, using a process key: %s", exc)
                self._salt = secrets.token_bytes(32)
        return self._salt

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
                "domain": self._need(domain) if domain else None,
                "roles_hash": self.roles_hash(roles),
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
                "roles_hash": self.roles_hash(roles),
                "source_id": source_id,
                "outcome": outcome,
                "better_source_id": better_source_id,
            }
        )

    def events(self, days: int | None = None) -> Iterator[dict]:
        """All records of the last `days` days (all retained ones if None),
        oldest first. Unknown or torn lines are skipped.

        Never reaches past the retention window: expired day files are only
        deleted on the next write, and an idle server must not serve them to
        the admin views in the meantime."""
        if self._dir is None or not self._dir.is_dir():
            return
        window = self._retention if days is None else min(timedelta(days=days), self._retention)
        cutoff = (datetime.now(UTC) - window).strftime("%Y-%m-%d")
        for path in sorted(self._dir.glob("routing-*.jsonl")):
            day = path.stem.removeprefix("routing-")
            if day < cutoff:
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
        if self._learning_mode == "off":
            return None
        if self._learning_mode == "full":
            return need
        return mask(need)

    def _timestamp(self, now: datetime) -> str:
        # Aggregate mode keeps the day only: enough for windows and trends,
        # too coarse to correlate a record with one person's session.
        if self._learning_mode == "aggregate":
            return now.strftime("%Y-%m-%d")
        return now.isoformat()

    def _write(self, record: dict) -> None:
        if self._dir is None:
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            now = datetime.now(UTC)
            day = now.strftime("%Y-%m-%d")
            self._prune(now, day)
            line = json.dumps({"ts": self._timestamp(now), **record}, ensure_ascii=False)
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
