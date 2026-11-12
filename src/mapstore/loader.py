"""Loads the rendered knowledge map from disk.

Layout (written by the platform renderer):

    <map_dir>/index.yaml            # compact topic index
    <map_dir>/manifests/<id>.yaml   # one full manifest per source

The loader is tolerant about unknown keys (forward compatibility) and strict
about identity: a manifest whose `id` collides with an already-loaded one is
an error, never a silent overwrite.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .models import ON_DENIED_ACKNOWLEDGE, ON_DENIED_HIDDEN, NotCovered, Source, Topic

logger = logging.getLogger(__name__)


class MapError(Exception):
    """The map directory is missing or malformed."""


def _parse_ts(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _text(value: Any, default: str = "") -> str:
    """str() that treats an explicit YAML null as absent instead of minting
    the truthy string "None" — a "None" content hash would pin a stale
    routing centroid forever."""
    return default if value is None else str(value)


def _tuple_of_str(value: Any) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(str(v) for v in value)


def _parse_topics(value: Any) -> tuple[Topic, ...]:
    topics: list[Topic] = []
    for item in value or []:
        if isinstance(item, str):
            topics.append(Topic(id=item, label=item))
            continue
        topics.append(
            Topic(
                id=str(item.get("id", item.get("label", ""))),
                label=str(item.get("label", item.get("id", ""))),
                synonyms=_tuple_of_str(item.get("synonyms")),
            )
        )
    return tuple(topics)


def _parse_not_covered(value: Any) -> tuple[NotCovered, ...]:
    entries: list[NotCovered] = []
    for item in value or []:
        if isinstance(item, str):
            entries.append(NotCovered(what=item))
            continue
        entries.append(
            NotCovered(
                what=str(item.get("what", "")),
                instead=(str(item["instead"]) if item.get("instead") else None),
            )
        )
    return tuple(entries)


def parse_source(data: dict[str, Any]) -> Source:
    source_id = _text(data.get("id")).strip()
    if not source_id:
        raise MapError("manifest without an id")
    on_denied = _text(data.get("on_denied"), ON_DENIED_HIDDEN) or ON_DENIED_HIDDEN
    if on_denied not in (ON_DENIED_HIDDEN, ON_DENIED_ACKNOWLEDGE):
        raise MapError(f"{source_id}: unknown on_denied value {on_denied!r}")
    access = data.get("access") or {}
    return Source(
        id=source_id,
        system=_text(data.get("system"), source_id) or source_id,
        coverage=_text(data.get("coverage")),
        description_human=_text(data.get("description_human")),
        topics=_parse_topics(data.get("topics")),
        not_covered=_parse_not_covered(data.get("not_covered")),
        example_queries=_tuple_of_str(data.get("example_queries")),
        counter_examples=_tuple_of_str(data.get("counter_examples")),
        key_tools=_tuple_of_str(access.get("key_tools") or data.get("key_tools")),
        mcp_server=(
            str(access.get("mcp_server") or data.get("mcp_server"))
            if (access.get("mcp_server") or data.get("mcp_server"))
            else None
        ),
        required_roles=_tuple_of_str(data.get("required_roles")),
        on_denied=on_denied,
        source_of_truth_for=_tuple_of_str(data.get("source_of_truth_for")),
        depends_on=_tuple_of_str(data.get("depends_on")),
        owner=_text(data.get("owner")),
        content_hash=_text(data.get("content_hash")),
        generated_at=_parse_ts(data.get("generated_at")),
        valid_until=_parse_ts(data.get("valid_until")),
        raw=data,
    )


class MapStore:
    """In-memory view of the rendered map, reloaded when files change."""

    def __init__(self, map_dir: str | Path) -> None:
        self._dir = Path(map_dir)
        self._sources: dict[str, Source] = {}
        self._signature: tuple[tuple[str, float], ...] | None = None

    @property
    def sources(self) -> dict[str, Source]:
        self._maybe_reload()
        return self._sources

    def get(self, source_id: str) -> Source | None:
        return self.sources.get(source_id)

    def _maybe_reload(self) -> None:
        manifest_dir = self._dir / "manifests"
        if not manifest_dir.is_dir():
            if self._sources:
                return  # keep serving the last good map rather than going dark
            raise MapError(
                f"knowledge map not found under {self._dir} — has the platform rendered it?"
            )
        try:
            # Cheap freshness probe: the set of manifest names with their
            # mtimes. A newest-mtime watermark alone would miss deletions —
            # the renderer prunes manifests of removed software, and serving
            # those entries on would route into a void. The stat pass sits
            # inside the keep-last-good guard too: a file pruned mid-scan
            # must not crash the request.
            signature = tuple(
                sorted((p.name, p.stat().st_mtime) for p in manifest_dir.glob("*.yaml"))
            )
            if signature == self._signature:
                return
            loaded = self._load(manifest_dir)
        except (MapError, OSError) as exc:
            # A torn read during a renderer rewrite, or a bad map, must not
            # take the server dark while a good previous map is in memory.
            # The stored signature keeps its previous value, so the next
            # request retries the reload.
            if self._sources:
                logger.warning(
                    "knowledge map reload failed (%s); keeping the previous map", exc
                )
                return
            if isinstance(exc, MapError):
                raise
            raise MapError(f"knowledge map failed to load: {exc}") from exc
        self._sources = loaded
        self._signature = signature
        logger.info("knowledge map loaded: %d sources", len(loaded))

    @staticmethod
    def _load(manifest_dir: Path) -> dict[str, Source]:
        loaded: dict[str, Source] = {}
        for path in sorted(manifest_dir.glob("*.yaml")):
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except yaml.YAMLError as exc:
                raise MapError(f"{path.name}: invalid YAML: {exc}") from exc
            try:
                source = parse_source(data)
            except MapError:
                raise
            except Exception as exc:
                # Third-party map writers produce arbitrary YAML: a malformed
                # value (a non-ISO timestamp, a number where a mapping is
                # expected) must surface as a named map error, not an unnamed
                # traceback that also bypasses the keep-last-good guard.
                raise MapError(f"{path.name}: malformed manifest: {exc}") from exc
            if source.id in loaded:
                raise MapError(f"duplicate source id {source.id!r} ({path.name})")
            loaded[source.id] = source
        return loaded
