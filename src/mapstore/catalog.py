"""Inventory of connected servers from the platform catalog.

The core renders `platform/services.json` (format `papaia.platform-services/1`)
and mounts it read-only into every module. The map reads it with the kit's
catalog reader — schema check, per-entry hash, last valid state on a broken
file — and turns every `mcp` entry into one inventory entry (`kind: mcp`), so
a server installed later appears in the map without touching the map or its
configuration.

Rules:

* The catalog is the only inventory. While the catalog file exists, `kind:
  mcp` manifests of the rendered map (the earlier inventory taken from the
  chat client's configuration) are not served: there is no second, parallel
  source of connected servers. Only when the file is absent — stand-alone
  operation without the platform — does the rendered map stay as it is.
* Ids are shared: a knowledge source whose `id` equals a catalog entry's `id`,
  or that names the entry's `id` as the `target` of an `mcp` or `rag` access
  path, declares that server. Every other server is `undeclared`.
* `access[].key_tools` of a path into a catalog entry are operation names of
  that entry (`via: tools`). A name the entry does not declare is dropped and
  logged: a tool the catalog does not describe has an unknown effect and the
  highest data class, so the map never recommends it.
* An inventoried server inherits the roles of the declared entries that reach
  it, so a server behind a hidden source does not reveal that source. A path
  is visible when the entry and the path are: a person sees the server over a
  path only if they satisfy the entry's roles and the path's roles. An
  undeclared server reaches nothing declared and stays open.
* The catalog's own entry of this server (its audience) is not inventoried.
* Only names, descriptions, operation names with effect and data class, and
  the entry's provenance (id, provider, version, hash) enter the map. Internal
  addresses, audiences, approved clients and schemas stay out of every
  response.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from papaia_kit.catalog import Catalog, Entry

from .models import (
    KIND_MCP,
    KIND_REFERENCE,
    KIND_SOURCE,
    ON_DENIED_ACKNOWLEDGE,
    ON_DENIED_HIDDEN,
    VIA_MCP,
    VIA_RAG,
    AccessPath,
    Source,
)

logger = logging.getLogger(__name__)

INVENTORY_PREFIX = "mcp."
# Effects under which an operation helps to look something up.
_LOOKUP_EFFECTS = frozenset({"read"})
_PATH_VIAS = (VIA_MCP, VIA_RAG)


def inventory_id(catalog_id: str) -> str:
    """Map id of the inventory entry for one catalog entry."""
    return INVENTORY_PREFIX + catalog_id


def _text(value: Any, limit: int = 200) -> str:
    """The English text of a `{de, en}` field (the map answers in English),
    whitespace collapsed; the German one when English is missing."""
    if not isinstance(value, Mapping):
        return ""
    raw = value.get("en") or value.get("de") or ""
    return " ".join(str(raw).split())[:limit]


def _tool_operations(entry: Entry) -> list[Mapping[str, Any]]:
    operations = entry.data.get("operations") or ()
    return [op for op in operations if isinstance(op, Mapping) and op.get("via") == "tools"]


def _mcp_entries(catalog: Catalog, self_audience: str | None) -> list[Entry]:
    return [
        entry
        for _, entry in sorted(catalog.entries.items())
        if entry.kind == KIND_MCP
        and not (self_audience and entry.data.get("audience") == self_audience)
    ]


def _declared_entries(sources: Mapping[str, Source]) -> list[Source]:
    return [s for s in sources.values() if s.kind != KIND_MCP]


def _reached_by(
    server_id: str, sources: list[Source]
) -> list[tuple[Source, tuple[tuple[str, ...], ...]]]:
    """Declared entries reaching a catalog entry, with the role sets a person
    must satisfy to see the server over that way. A path is visible when the
    entry and the path are: a source with the catalog id reaches it as a whole
    (the entry's roles); a path naming the id needs the entry's roles and the
    path's own, both."""
    grants: list[tuple[Source, tuple[tuple[str, ...], ...]]] = []
    for source in sources:
        if source.kind not in (KIND_SOURCE, KIND_REFERENCE):
            continue
        if source.id == server_id:
            grants.append((source, (source.required_roles,) if source.required_roles else ()))
            continue
        for path in source.access:
            if path.via in _PATH_VIAS and path.target == server_id:
                sets = tuple(r for r in (source.required_roles, path.required_roles) if r)
                grants.append((source, sets))
    return grants


def _union_roles(grants: list[tuple[Source, tuple[tuple[str, ...], ...]]]) -> tuple[str, ...]:
    """Display roles: every role name of any grant; empty when one grant is open."""
    if not grants or any(not sets for _, sets in grants):
        return ()
    return tuple(sorted({role for _, sets in grants for role_set in sets for role in role_set}))


def _inventory_entry(
    entry: Entry,
    grants: list[tuple[Source, tuple[tuple[str, ...], ...]]],
    generated_at: datetime | None,
) -> Source:
    operations = _tool_operations(entry)
    lookup = tuple(str(op["name"]) for op in operations if op.get("effect") in _LOOKUP_EFFECTS)
    if grants and all(source.on_denied == ON_DENIED_ACKNOWLEDGE for source, _ in grants):
        on_denied = ON_DENIED_ACKNOWLEDGE
    else:
        on_denied = ON_DENIED_HIDDEN
    system = _text(entry.data.get("title")) or entry.id
    coverage = _text(entry.data.get("description"))
    provenance = {
        "id": entry.id,
        "provider": entry.provider,
        "version": entry.version,
        "content_hash": entry.content_hash,
    }
    access = (AccessPath(via=VIA_MCP, target=entry.id, key_tools=lookup),)
    raw = {
        "id": inventory_id(entry.id),
        "kind": KIND_MCP,
        "system": system,
        "coverage": coverage,
        "undeclared": not grants,
        "access": [path.to_dict() for path in access],
        "operations": [
            {
                "name": str(op["name"]),
                "effect": str(op["effect"]),
                "data_class_max": str(op["data_class_max"]),
            }
            for op in operations
        ],
        "catalog": provenance,
        "content_hash": entry.content_hash,
    }
    required_roles = _union_roles(grants)
    if required_roles:
        raw["required_roles"] = list(required_roles)
    role_grants = (
        tuple(sets for _, sets in grants) if required_roles else ()
    )
    return Source(
        id=inventory_id(entry.id),
        system=system,
        kind=KIND_MCP,
        coverage=coverage,
        access=access,
        required_roles=required_roles,
        role_grants=role_grants,
        on_denied=on_denied,
        undeclared=not grants,
        content_hash=entry.content_hash,
        generated_at=generated_at,
        raw=raw,
    )


def _checked_paths(source: Source, tools_by_server: Mapping[str, frozenset[str]]) -> Source:
    """`source` with key tools of paths into catalog entries cut to the
    operation names those entries declare."""
    changed = False
    paths: list[AccessPath] = []
    for path in source.access:
        declared = tools_by_server.get(path.target or "") if path.via in _PATH_VIAS else None
        if declared is None:
            paths.append(path)
            continue
        kept = tuple(tool for tool in path.key_tools if tool in declared)
        if kept != path.key_tools:
            dropped = sorted(set(path.key_tools) - set(kept))
            logger.warning(
                "knowledge map: %s names tools %s not declared by catalog entry %s; "
                "they are not recommended",
                source.id,
                ", ".join(dropped),
                path.target,
            )
            changed = True
        paths.append(replace(path, key_tools=kept))
    if not changed:
        return source
    raw = dict(source.raw)
    if isinstance(raw.get("access"), list):
        raw["access"] = [p.to_dict() for p in paths]
    return replace(source, access=tuple(paths), raw=raw)


def merge_inventory(
    sources: Mapping[str, Source], catalog: Catalog | None, self_audience: str | None
) -> dict[str, Source]:
    """The map as served: declared entries of the rendered map plus one
    inventory entry per `mcp` catalog entry.

    `catalog` None means the catalog exists but no valid version was read
    yet: no inventory is served then, and the rendered `kind: mcp` manifests
    are not served either."""
    declared = _declared_entries(sources)
    dropped = len(sources) - len(declared)
    if dropped:
        logger.info(
            "knowledge map: %d rendered server entries ignored; the platform catalog "
            "is the inventory",
            dropped,
        )
    if catalog is None:
        return {s.id: s for s in declared}

    entries = _mcp_entries(catalog, self_audience)
    tools_by_server = {
        entry.id: frozenset(str(op["name"]) for op in _tool_operations(entry))
        for entry in entries
    }
    merged = {s.id: _checked_paths(s, tools_by_server) for s in declared}
    declared = list(merged.values())
    generated_at = _parse_time(catalog.generated_at)
    for entry in entries:
        item = _inventory_entry(entry, _reached_by(entry.id, declared), generated_at)
        if item.id in merged:
            logger.warning(
                "knowledge map: inventory entry %s collides with a declared id; "
                "the declaration wins",
                item.id,
            )
            continue
        merged[item.id] = item
    return merged


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
