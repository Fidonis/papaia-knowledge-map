"""Deterministic role-based trimming of the map.

This module is the only place that decides what a caller may know. It runs
before ranking and before serialisation, so neither the routing engine nor
the language model ever handles an entry the caller is not allowed to see —
the model consumes a pre-trimmed map and is never the policy enforcer.
"""

from __future__ import annotations

import re

from auth.models import Caller
from mapstore.loader import MapStore
from mapstore.models import ON_DENIED_ACKNOWLEDGE, Source, is_governance_key

_TOKEN_RE = re.compile(r"[\wäöüß]+", re.IGNORECASE | re.UNICODE)


def split_by_visibility(
    store: MapStore, caller: Caller | None
) -> tuple[list[Source], list[Source]]:
    """Visible sources and, separately, denied-but-acknowledgeable ones.

    Hidden entries (the default) are simply absent from both lists' downstream
    responses — the existence of a source can itself be sensitive information.
    `caller=None` is the administrator's unrestricted view (management UI
    only; never reachable over the MCP or REST surface).
    """
    visible: list[Source] = []
    acknowledged: list[Source] = []
    for source in store.sources.values():
        if caller is None or source.visible_to(caller.roles):
            visible.append(source)
        elif source.on_denied == ON_DENIED_ACKNOWLEDGE:
            acknowledged.append(source)
    return visible, acknowledged


def disclosable_ids(visible: list[Source], acknowledged: list[Source]) -> set[str]:
    """Source ids this caller may learn exist, in any form."""
    return {s.id for s in visible} | {s.id for s in acknowledged}


def visible_not_covered(source: Source, disclosable: set[str]) -> list[dict]:
    """The source's negative knowledge with hidden cross-references removed.

    An `instead` pointer names another source; serialising it for a caller who
    may not know that source exists would leak both its existence and its
    content class. The negative statement itself stays — only the pointer is
    trimmed."""
    return [
        {
            "what": item.what,
            "instead": item.instead if item.instead in disclosable else None,
        }
        for item in source.not_covered
    ]


def visible_depends_on(source: Source, disclosable: set[str]) -> list[str]:
    return [dep for dep in source.depends_on if dep in disclosable]


def strip_governance(source: Source) -> dict:
    """The raw manifest without governance data.

    Governance metadata (classification, personal data, data subjects,
    record-of-processing references, add-on proposals) belongs to the
    operator's governance file and never leaves this server. The only
    governance-derived field kept is the validated `handling` label — enum
    values, nothing free-form."""
    data = {k: v for k, v in source.raw.items() if not is_governance_key(k)}
    if isinstance(data.get("access"), list):
        data["access"] = [
            {k: v for k, v in path.items() if not is_governance_key(k)}
            if isinstance(path, dict)
            else path
            for path in data["access"]
        ]
    elif isinstance(data.get("access"), dict):
        data["access"] = {k: v for k, v in data["access"].items() if not is_governance_key(k)}
    if source.handling is not None:
        data["handling"] = source.handling.to_dict()
    return data


def sanitize_manifest(
    source: Source, disclosable: set[str], roles: frozenset[str] | None = None
) -> dict:
    """The raw manifest with governance data stripped and hidden
    cross-references and access paths the caller may not use trimmed, for
    describe_source — the one tool that returns the manifest verbatim."""
    data = strip_governance(source)
    if isinstance(data.get("access"), list) and roles is not None:
        data["access"] = [
            path
            for path in data["access"]
            if not (isinstance(path, dict) and path.get("required_roles"))
            or set(path["required_roles"]) & roles
        ]

    if data.get("not_covered"):
        trimmed = []
        for entry in data["not_covered"]:
            item = dict(entry) if isinstance(entry, dict) else {"what": entry}
            if item.get("instead") and item["instead"] not in disclosable:
                item["instead"] = None
            trimmed.append(item)
        data["not_covered"] = trimmed
    if data.get("depends_on"):
        data["depends_on"] = [d for d in data["depends_on"] if d in disclosable]
    return data


def mentions(need: str, source: Source) -> bool:
    """Does the need lexically touch this source (system name or topics)?

    Used to keep acknowledge-stubs quiet unless the caller is actually asking
    in their direction — a denied source should inform, not advertise."""
    need_tokens = {t for t in _TOKEN_RE.findall(need.lower()) if len(t) > 2}
    haystack = " ".join(
        [
            source.system,
            *(t.label for t in source.topics),
            *(syn for t in source.topics for syn in t.synonyms),
        ]
    ).lower()
    return bool(need_tokens & set(_TOKEN_RE.findall(haystack)))


def denied_stub(source: Source) -> dict:
    # Deliberately no handling label: a caller without access learns that the
    # source exists and which role it needs — nothing about its content.
    stub = {
        "source_id": source.id,
        "system": source.system,
        "access_denied": True,
        "required_roles": list(source.required_roles),
        "note": "this source exists but your account lacks the role to use it",
    }
    if any(len(grant) > 1 for grant in source.role_grants):
        # An inventoried server reached over a path with roles of its own needs
        # the roles of the entry and of the path together; one name from a flat
        # list would not grant it, so no list is shown.
        del stub["required_roles"]
    return stub
