"""Normalize stored timestamps to a UTC ISO instant for local-time UI rendering.

The browser formats every absolute time in the viewer's timezone. The server
only emits a machine-readable UTC instant (``<time datetime="...Z">``), so the
display never depends on the Pueo host's (or Docker container's) timezone.
"""

from __future__ import annotations

import html
from datetime import datetime, timezone


def to_utc_iso(value: object) -> str | None:
    """Return *value* as ``YYYY-MM-DDTHH:MM:SSZ``, or ``None`` if it is not a time.

    Accepts an epoch (int/float, or a numeric string), an ISO string with ``Z``
    or an offset, or a naive ``YYYY-MM-DD[ HH:MM[:SS]]`` string. Naive strings
    are UTC: every naive DB writer uses SQLite ``datetime('now')`` or
    ``datetime.utcnow()``.
    """
    if value is None or isinstance(value, bool):
        return None
    dt: datetime | None = None
    if isinstance(value, (int, float)):
        dt = _from_epoch(float(value))
    elif isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    elif isinstance(value, str):
        dt = _from_string(value.strip())
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _from_epoch(ts: float) -> datetime | None:
    if ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _from_string(s: str) -> datetime | None:
    if not s:
        return None
    try:
        return _from_epoch(float(s))
    except ValueError:
        pass
    try:
        # 3.11+ fromisoformat parses Z, offsets, fractions, a space separator
        # and date-only strings.
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def log_ts_epoch(stamp: str) -> float | None:
    """Return the epoch of a log-line timestamp such as ``2026-09-03 14:22:01.123``.

    Aware stamps (``Z`` or an offset, as current HA Core/Supervisor lines carry)
    are exact. Naive stamps are host-local; they are read as the Pueo server's
    local time (assumes both share a zone).
    Returns ``None`` if *stamp* is not a valid timestamp.
    """
    try:
        dt = datetime.fromisoformat(stamp.strip())
    except ValueError:
        return None
    return dt.timestamp()


def format_age(ts: object, now: float | None = None) -> str:
    """Return a relative age such as ``3 days ago`` for an epoch or ISO *ts*.

    Gives LLM prompts a timezone-free sense of how old a stored fact or chat
    turn is (#1412). Returns ``""`` when *ts* is not a time.
    """
    iso = to_utc_iso(ts)
    if iso is None:
        return ""
    then = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    ref = datetime.now(timezone.utc).timestamp() if now is None else now
    secs = max(0.0, ref - then.timestamp())
    if secs < 120:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if secs < 48 * 3600:
        return f"{int(secs // 3600)} h ago"
    return f"{int(secs // 86400)} days ago"


_STYLES = {"datetime": "%Y-%m-%d %H:%M:%S", "date": "%Y-%m-%d", "time": "%H:%M:%S"}


def time_markup(value: object, style: str = "datetime") -> str:
    """Return a ``<time class="pueo-ts">`` element for *value*, as HTML text.

    The element's text is a UTC fallback (``... UTC``) that the browser helper
    ``pueoLocalizeTimes`` (``web/static/pueo_time.js``) rewrites to local time.
    Empty input returns ``""``; input that is not a time returns it escaped.
    """
    if value is None or value == "" or value == 0:
        return ""
    iso = to_utc_iso(value)
    if iso is None:
        return html.escape(str(value))
    if style not in _STYLES:
        style = "datetime"
    dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")
    fallback = f"{dt.strftime(_STYLES[style])} UTC"
    return (
        f'<time class="pueo-ts" datetime="{iso}" data-fmt="{style}">'
        f"{fallback}</time>"
    )
