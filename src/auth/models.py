"""Typed view on the verified identity the middleware attaches."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Caller:
    """The authenticated caller, reduced to what map trimming needs."""

    sub: str
    roles: frozenset[str] = field(default_factory=frozenset)
