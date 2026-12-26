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
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from papaia_kit.catalog import ServicesReader

from .catalog import merge_inventory
from .models import (
    KIND_REFERENCE,
    KIND_SOURCE,
    KINDS,
    ON_DENIED_ACKNOWLEDGE,
    ON_DENIED_HIDDEN,
    VIA_MCP,
    VIA_NONE,
    VIAS,
    AccessPath,
    NotCovered,
    Source,
    Topic,
    parse_handling,
)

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


def _parse_access(source_id: str, kind: str, data: dict[str, Any]) -> tuple[AccessPath, ...]:
    """Access paths, from the v0.2 list form or the v0.1 single-path form.

    v0.1 manifests carry `access: {mcp_server, key_tools}` (or the two keys at
    top level); they map onto one `mcp` path so older renderers keep working.
    """
    raw = data.get("access")
    paths: list[AccessPath] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                raise MapError(f"{source_id}: access entries must be mappings")
            via = _text(item.get("via"), VIA_MCP) or VIA_MCP
            if via not in VIAS:
                raise MapError(f"{source_id}: unknown access path type {via!r}")
            paths.append(
                AccessPath(
                    via=via,
                    target=_text(item.get("target")) or None,
                    key_tools=_tuple_of_str(item.get("key_tools")),
                    collection=_text(item.get("collection")) or None,
                    skills=_tuple_of_str(item.get("skills")),
                    best_for=_text(item.get("best_for")),
                    freshness=_text(item.get("freshness")),
                    location=_text(item.get("location")),
                    note=_text(item.get("note")),
                    required_roles=_tuple_of_str(item.get("required_roles")),
                )
            )
    else:
        legacy = raw if isinstance(raw, dict) else {}
        server = legacy.get("mcp_server") or data.get("mcp_server")
        tools = _tuple_of_str(legacy.get("key_tools") or data.get("key_tools"))
        if server or tools:
            paths.append(
                AccessPath(via=VIA_MCP, target=str(server) if server else None, key_tools=tools)
            )
    if kind == KIND_REFERENCE and not paths:
        # A reference is by definition unreachable; say so explicitly so the
        # caller never guesses a tool for it.
        paths.append(
            AccessPath(
                via=VIA_NONE,
                location=_text(data.get("location")),
                note=_text(data.get("access_note")),
            )
        )
    return tuple(paths)


def parse_source(data: dict[str, Any]) -> Source:
    source_id = _text(data.get("id")).strip()
    if not source_id:
        raise MapError("manifest without an id")
    on_denied = _text(data.get("on_denied"), ON_DENIED_HIDDEN) or ON_DENIED_HIDDEN
    if on_denied not in (ON_DENIED_HIDDEN, ON_DENIED_ACKNOWLEDGE):
        raise MapError(f"{source_id}: unknown on_denied value {on_denied!r}")
    kind = _text(data.get("kind"), KIND_SOURCE) or KIND_SOURCE
    if kind not in KINDS:
        raise MapError(f"{source_id}: unknown kind {kind!r}")
    return Source(
        id=source_id,
        system=_text(data.get("system"), source_id) or source_id,
        kind=kind,
        coverage=_text(data.get("coverage")),
        description_human=_text(data.get("description_human")),
        topics=_parse_topics(data.get("topics")),
        not_covered=_parse_not_covered(data.get("not_covered")),
        example_queries=_tuple_of_str(data.get("example_queries")),
        counter_examples=_tuple_of_str(data.get("counter_examples")),
        access=_parse_access(source_id, kind, data),
        required_roles=_tuple_of_str(data.get("required_roles")),
        on_denied=on_denied,
        source_of_truth_for=_tuple_of_str(data.get("source_of_truth_for")),
        depends_on=_tuple_of_str(data.get("depends_on")),
        owner=_text(data.get("owner")),
        undeclared=bool(data.get("undeclared", False)),
        uses=_tuple_of_str(data.get("uses")),
        delegate_when=_text(data.get("delegate_when")),
        handling=parse_handling(data.get("handling")),
        content_hash=_text(data.get("content_hash")),
        generated_at=_parse_ts(data.get("generated_at")),
        valid_until=_parse_ts(data.get("valid_until")),
        raw=data,
    )


@dataclass(frozen=True)
class Snapshot:
    """The map as served at one moment: its entries, where the tool class limits
    come from, and when it was loaded or merged. Everything one answer is built
    from is read here once, so the parts cannot disagree after a reload."""

    sources: dict[str, Source]
    limits: str
    as_of: datetime | None

    def get(self, source_id: str) -> Source | None:
        return self.sources.get(source_id)


LIMITS_CATALOG = "catalog"  # a valid catalog is read and current
LIMITS_NONE = "none"  # no catalog configured, or none on disk (stand-alone)
LIMITS_INVALID = "invalid"  # configured, but no valid version was ever read
LIMITS_STALE = "stale"  # a valid version is in use, the file is broken or gone since


class MapStore:
    """In-memory view of the rendered map, reloaded when files change.

    With a `catalog` reader the connected servers come from the platform
    catalog (`mapstore.catalog`); the merged view is rebuilt whenever the map
    or the accepted catalog version changes."""

    def __init__(
        self,
        map_dir: str | Path,
        *,
        catalog: ServicesReader | None = None,
        self_audience: str | None = None,
    ) -> None:
        self._dir = Path(map_dir)
        self._sources: dict[str, Source] = {}
        self._signature: tuple[tuple[str, float], ...] | None = None
        self._catalog = catalog
        self._self_audience = self_audience
        self._merged: dict[str, Source] = {}
        self._warned_state: str | None = None
        self._merged_key: tuple[object, ...] | None = None
        self._as_of: datetime | None = None

    @property
    def directory(self) -> Path:
        return self._dir

    @property
    def as_of(self) -> datetime | None:
        """When the map as served now was loaded or last merged with the catalog (UTC);
        None before the first load."""
        self.sources  # noqa: B018 - reloads and merges as a request would
        return self._as_of

    @property
    def sources(self) -> dict[str, Source]:
        return self.snapshot().sources

    def snapshot(self) -> Snapshot:
        """The served map with the state of its class limits, read once."""
        self._maybe_reload()
        if self._catalog is None:
            return Snapshot(self._sources, LIMITS_NONE, self._as_of)
        current = self._catalog.get()
        status = self._catalog.status
        if (status.digest or None) != (None if current is None else current.digest):
            # The catalog was reloaded between the two reads: take both again.
            current = self._catalog.get()
            status = self._catalog.status
        if current is None:
            state = LIMITS_NONE if status.absent else LIMITS_INVALID
        else:
            state = LIMITS_CATALOG if status.error is None else LIMITS_STALE
        self._note_state(state)
        if current is None and status.absent:
            # Stand-alone operation: no platform, no catalog file.
            return Snapshot(self._sources, state, self._as_of)
        key = (self._signature, None if current is None else current.digest)
        if key != self._merged_key:
            self._merged = merge_inventory(self._sources, current, self._self_audience)
            self._merged_key = key
            self._as_of = datetime.now(UTC)
        return Snapshot(self._merged, state, self._as_of)

    def limits_state(self) -> str:
        """Where the tool class limits come from: "catalog", "none", "invalid" or
        "stale" (see the LIMITS_* constants). Says nothing about the file, only
        whether limits can be served and how far to trust them."""
        return self.snapshot().limits

    def _note_state(self, state: str) -> None:
        """One log line when the catalog turns unusable; again only after it was
        usable, absent or in another unusable state in between."""
        if state not in (LIMITS_INVALID, LIMITS_STALE):
            self._warned_state = None
            return
        if self._warned_state == state:
            return
        self._warned_state = state
        if state == LIMITS_INVALID:
            logger.warning(
                "platform catalog is configured but not usable: no connected servers and no "
                "tool class limits are served until a valid catalog is read (see the admin map "
                "view for the rule it breaks)"
            )
        else:
            logger.warning(
                "platform catalog changed to an unusable version: the last valid catalog stays "
                "in use, so connected servers and tool class limits may be out of date until a "
                "valid catalog is read (see the admin map view for the rule it breaks)"
            )

    def catalog_status(self) -> dict[str, object] | None:
        """State of the catalog reader for the management view; None without
        a catalog. Problems name place and rule only, never values."""
        if self._catalog is None:
            return None
        self._catalog.get()
        status = self._catalog.status
        return {
            "path": str(status.path),
            "ok": status.ok,
            "absent": status.absent,
            "error": status.error,
            "digest": status.digest,
        }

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
        self._as_of = datetime.now(UTC)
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
