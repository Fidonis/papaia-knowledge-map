"""Typed view on the validated OIDC claims the middleware attaches."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Caller:
    """The authenticated caller, reduced to what map trimming needs."""

    sub: str
    preferred_username: str | None = None
    roles: frozenset[str] = field(default_factory=frozenset)
