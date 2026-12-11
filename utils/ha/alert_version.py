"""Parse HA security alert version requirements from repair issue placeholders."""

from __future__ import annotations

import re
from typing import Optional

# Matches "update to YYYY.M.P or later/higher/newer"
_OR_LATER_RE = re.compile(
    r"(?:update to|upgrade to|requires?|requires? version)\s+"
    r"(\d{4}\.\d{1,2}\.\d+)"
    r"\s+or\s+(?:later|higher|newer)",
    re.IGNORECASE,
)
# Fallback: any HA-style version string in a placeholder value
_VERSION_RE = re.compile(r"\b(\d{4}\.\d{1,2}\.\d+)\b")


def parse_required_version(placeholders: dict) -> Optional[str]:
    """Extract the minimum required HA Core version from alert placeholder values.

    Looks for "update to X.Y.Z or later" patterns first, then any standalone
    HA-style version string (YYYY.M.P).  Returns the first match, or None.
    """
    for value in placeholders.values():
        if not isinstance(value, str):
            continue
        m = _OR_LATER_RE.search(value)
        if m:
            return m.group(1)
    # Fallback: any standalone version string
    for value in placeholders.values():
        if not isinstance(value, str):
            continue
        m = _VERSION_RE.search(value)
        if m:
            return m.group(1)
    return None


def version_tuple(v: str) -> tuple[int, ...]:
    """Convert 'YYYY.M.P' or 'YYYY.M' to a tuple of ints for comparison.

    Unknown segments become 0. Examples::
        version_tuple("2026.12.2")  → (2026, 12, 2)
        version_tuple("2026.12.0") → (2026, 12, 0)
    """
    parts = v.split(".")
    result: list[int] = []
    for p in parts:
        try:
            result.append(int(p))
        except ValueError:
            result.append(0)
    return tuple(result)
