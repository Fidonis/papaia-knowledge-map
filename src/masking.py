"""Masking of contact data and identifiers in free text.

Shared by telemetry (masking need texts at write time in `aggregate` mode)
and refinement (masking again before any text appears in a suggestion). Kept
dependency-free so both can import it without pulling in each other.
"""

from __future__ import annotations

import re

_MASKS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "<mail>"),
    (re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}\b"), "<iban>"),
    (re.compile(r"(?:\+|\b0)\d[\d /-]{6,}\d"), "<phone>"),
    (re.compile(r"\b\d{5,}\b"), "<number>"),
)


def mask(text: str) -> str:
    """Replace mail addresses, IBAN-like strings, phone numbers and long digit
    runs with placeholders. Idempotent."""
    for pattern, replacement in _MASKS:
        text = pattern.sub(replacement, text)
    return text.strip()
