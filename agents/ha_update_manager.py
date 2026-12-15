#!/usr/bin/env python3
"""HA Update Manager — detects available updates and surfaces them as approval cards."""

import asyncio
import json
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional

import asyncssh
import httpx
from pydantic import BaseModel, Field

import config as _config
from config import (
    AUTONOMY_LEVEL,
    DB_PATH,
    HA_API_PORT,
    HA_API_TOKEN,
    HA_DISK_CRITICAL_GB,
    HA_DISK_WARN_GB,
    HA_HOST,
    HA_MEM_WARN_MB,
    HA_UPDATE_RELEASE_NOTES_CACHE_DIR,
    NOTIFIER,
    NOTIFY_URL,
    NOTIFY_WATCH_DIR,
    SSH_KEY_PATH,
    HA_USER,
)
from interfaces import (
    HARestClientProtocol,
    HAWebSocketClientProtocol,
    LLMClientProtocol,
    SSHClientProtocol,
)
from utils.agent.autonomy import RiskLevel
from utils.ha.ha_rest_client import HARestClient, UpdateStatus, get_update_status
from utils.ha.pueo_dependencies import (  # noqa: F401 — re-exported for callers
    PUEO_HA_DEPENDENCIES,
    PUEO_SSH_COMMANDS,
)
from utils.core.logging import get_logger

if TYPE_CHECKING:
    from utils.agent.agent_loop import AgentLoopResult
    from utils.agent.autonomy import AutonomyGate, FakeAutonomyGate
    from utils.ha.ha_environment import HAEnvironmentProfile
    from utils.hitl.notify import NotifierProtocol
    from interfaces import KnowledgeStoreClientProtocol

log = get_logger("ha_update_manager")

# ── Auto-reboot flag ──────────────────────────────────────────────────────────
# Set after an OS or Supervisor update succeeds so the next `reboot_required`
# repair issue auto-executes the reboot without a second approval card (the
# pre-update backup already covers recovery). Stored as a monotonic set-time and
# expires after _POST_UPDATE_FLAG_TTL_SECONDS so a flag left over from an old
# update can never trigger an unrelated reboot/restart days later (#846).
_POST_UPDATE_FLAG_TTL_SECONDS = 30 * 60
_reboot_pending_after_update: Optional[float] = None

# Entities whose update is currently being executed by Pueo.  Used to suppress
# false "updated outside Pueo" timeline events while execute_update is in flight.
_entities_executing_update: set = set()

# Supervisor add-on slugs that provide Pueo's SSH transport.  When one of these
# is being updated, SSH-based loops (ha_log_monitor, netalertx) will lose their
# connection — the supervisor treats this as expected, not a crash.
_SSH_TRANSPORT_SLUGS: frozenset = frozenset({"core_ssh", "a0d7b954_ssh"})

# Set while a transport add-on update is executing so the supervisor can suppress
# ConnectionLost timeline errors during the update window.
_ssh_transport_update_in_progress: bool = False

# Matches the Supervisor icon URL to extract the add-on slug without an SSH query.
_HASSIO_ADDON_ICON_RE = re.compile(r"^/api/hassio/addons/([^/]+)/icon")


def is_entity_executing_update(entity_id: str) -> bool:
    """Return True while Pueo is actively running execute_update for this entity."""
    return entity_id in _entities_executing_update


def is_ssh_transport_update_in_progress() -> bool:
    """Return True while a known SSH-transport add-on update is executing."""
    return _ssh_transport_update_in_progress


async def _enqueue_distillation_for_subject(
    subject_key: str, verification: str
) -> None:
    """Read session_outcomes rows for subject_key and enqueue distillation for each.

    Only distills rows that still have a payload (not swept) and haven't been
    distilled yet — rows with distill_payload_json IS NULL or distilled_at set
    are silently skipped.
    """
    import sqlite3 as _sql
    import config as _cfg
    from utils.agent.supervisor import get_supervisor_instance
    from utils.knowledge.runbook_distiller import (
        enqueue_distillation_after_verification,
    )

    _sv = get_supervisor_instance()
    _ks = getattr(getattr(_sv, "_tool_executor", None), "_knowledge_store", None)
    if _ks is None:
        return
    try:
        with _sql.connect(_cfg.DB_PATH) as _conn:
            _rows = _conn.execute(
                "SELECT episode_id FROM session_outcomes"
                " WHERE subject_key = ? AND verification = ?"
                "   AND distill_payload_json IS NOT NULL AND distilled_at IS NULL",
                (subject_key, verification),
            ).fetchall()
        for (ep_id,) in _rows:
            if ep_id:
                await enqueue_distillation_after_verification(
                    episode_id=ep_id,
                    verification=verification,
                    correction=None,
                    db_path=_cfg.DB_PATH,
                    knowledge_store=_ks,
                    model=_cfg.OLLAMA_MODEL,
                )
    except Exception:  # nosec B110
        pass


def _flag_is_fresh(set_at: Optional[float]) -> bool:
    return (
        set_at is not None
        and (time.monotonic() - set_at) < _POST_UPDATE_FLAG_TTL_SECONDS
    )


def set_reboot_pending_after_update(val: bool) -> None:
    global _reboot_pending_after_update
    _reboot_pending_after_update = time.monotonic() if val else None


def is_reboot_pending_after_update() -> bool:
    return _flag_is_fresh(_reboot_pending_after_update)


async def _post_update_repair_scan(settle_seconds: int = 5) -> None:
    """Trigger repair_poll shortly after an OS/Supervisor update so the
    reboot_required repair issue surfaces quickly."""
    await asyncio.sleep(settle_seconds)
    try:
        from utils.agent.supervisor import get_supervisor_instance

        sv = get_supervisor_instance()
        if sv is not None:
            sv.wake("repair_poll")
            log.info("post_update_repair_scan_triggered")
    except Exception as exc:  # nosec B110 — best-effort; scheduled poll is fallback
        log.warning("post_update_repair_scan_failed", error=str(exc))


def _wake_profile_refresh() -> None:
    """Wake the profile_refresh loop so the next update analysis sees a fresh
    HA version and HACS→Marketplace state after a Core or OS update."""
    try:
        from utils.agent.supervisor import get_supervisor_instance

        sv = get_supervisor_instance()
        if sv is not None:
            sv.wake("profile_refresh")
            log.info("profile_refresh_woken_after_update")
    except Exception as exc:  # nosec B110 — best-effort; loop runs on its own schedule
        log.warning("profile_refresh_wake_failed", error=str(exc))


# ── Auto-restart flag ─────────────────────────────────────────────────────────
# Set after an integration/add-on update succeeds so the next `restart_required`
# repair issue auto-executes ha core restart without a second approval card (the
# pre-update backup already covers recovery). Same TTL as the reboot flag.
_restart_pending_after_update: Optional[float] = None


def set_restart_pending_after_update(val: bool) -> None:
    global _restart_pending_after_update
    _restart_pending_after_update = time.monotonic() if val else None


def is_restart_pending_after_update() -> bool:
    return _flag_is_fresh(_restart_pending_after_update)


# ── DB-persisted post-update pending flags ────────────────────────────────────
# Supplement the in-memory flags above with rows in the ``user_prefs`` table so
# the pending state survives a Pueo restart.  Key format:
# ``post_update_pending:<slug_or_id>``; value: JSON {"kind": "restart"|"reboot",
# "set_at": <unix timestamp>}.  The same 30-minute TTL applies, enforced at
# read time.  These are used by ``poll_for_repairs`` to short-circuit the LLM
# investigation for HACS-triggered ``restart_required`` issues when a matching
# pending flag exists.


def set_post_update_pending(
    slug_or_id: str, kind: str, db_path: Optional[str] = None
) -> None:
    """Write a post-update pending flag to user_prefs."""
    import json
    import sqlite3 as _sql

    _db = db_path or DB_PATH
    value = json.dumps({"kind": kind, "set_at": time.time()})
    try:
        with _sql.connect(_db) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO user_prefs (key, value) VALUES (?, ?)",
                (f"post_update_pending:{slug_or_id}", value),
            )
    except Exception:  # nosec B110
        pass


def get_post_update_pending(
    slug_or_id: str, db_path: Optional[str] = None
) -> Optional[str]:
    """Return the kind ("restart"|"reboot") if a fresh flag exists for this id, else None."""
    import json
    import sqlite3 as _sql

    _db = db_path or DB_PATH
    try:
        with _sql.connect(_db) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key = ?",
                (f"post_update_pending:{slug_or_id}",),
            ).fetchone()
        if not row:
            return None
        data = json.loads(row[0])
        if time.time() - data.get("set_at", 0) < _POST_UPDATE_FLAG_TTL_SECONDS:
            return data.get("kind")
        return None
    except Exception:  # nosec B110
        return None


def clear_post_update_pending(slug_or_id: str, db_path: Optional[str] = None) -> None:
    """Remove the post-update pending flag for this id."""
    import sqlite3 as _sql

    _db = db_path or DB_PATH
    try:
        with _sql.connect(_db) as conn:
            conn.execute(
                "DELETE FROM user_prefs WHERE key = ?",
                (f"post_update_pending:{slug_or_id}",),
            )
    except Exception:  # nosec B110
        pass


def find_any_post_update_pending(
    kind: str, db_path: Optional[str] = None
) -> Optional[str]:
    """Return the first slug_or_id with a fresh pending flag of the given kind, or None."""
    import json
    import sqlite3 as _sql

    _db = db_path or DB_PATH
    now = time.time()
    try:
        with _sql.connect(_db) as conn:
            rows = conn.execute(
                "SELECT key, value FROM user_prefs"
                " WHERE key LIKE 'post_update_pending:%'",
            ).fetchall()
        for key, value in rows:
            try:
                data = json.loads(value)
            except Exception:  # nosec B112
                continue
            if data.get("kind") == kind and (
                now - data.get("set_at", 0) < _POST_UPDATE_FLAG_TTL_SECONDS
            ):
                return key.split(":", 1)[1]
        return None
    except Exception:  # nosec B110
        return None


# ── Update in-flight tracking ─────────────────────────────────────────────────
# Persisted in user_prefs during execute_core_update / execute_os_update so that
# disk and host-health monitors can suppress false alarms during the image pull.
# Key: "update:in_flight"
# Value: JSON {"component": "core"|"os", "version": "...", "started_at": <ts>,
#              "disk_before_gb": <float>, "min_disk_gb": <float>,
#              "completed_at": <ts or null>}

_UPDATE_IN_FLIGHT_KEY = "update:in_flight"
_UPDATE_IN_FLIGHT_SETTLE_SECONDS = (
    600  # keep active window open 10 min after completion
)
_UPDATE_IN_FLIGHT_MAX_TTL_SECONDS = 7200  # 2-h safety timeout for hung updates
_SUPERVISOR_DISK_FLOOR_GB = 1.0  # HA Supervisor's hard floor for all operations
_DEFAULT_UPDATE_DIP_GB = 3.0  # conservative default when no dip history exists
_EXECUTION_DISK_MARGIN_GB = 0.5  # margin above floor + dip for execution headroom


def set_update_in_flight(
    component: str, version: str, disk_before_gb: float, db_path: Optional[str] = None
) -> None:
    """Record that an update execution is about to start; opens the in-flight window."""
    _db = db_path or DB_PATH
    value = json.dumps(
        {
            "component": component,
            "version": version,
            "started_at": time.time(),
            "disk_before_gb": disk_before_gb,
            "min_disk_gb": disk_before_gb,
            "completed_at": None,
        }
    )
    try:
        with sqlite3.connect(_db) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO user_prefs (key, value) VALUES (?, ?)",
                (_UPDATE_IN_FLIGHT_KEY, value),
            )
    except Exception:  # nosec B110
        pass


def mark_update_in_flight_complete(db_path: Optional[str] = None) -> None:
    """Record completion time; in-flight window stays open for the settle period."""
    _db = db_path or DB_PATH
    try:
        with sqlite3.connect(_db) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key = ?",
                (_UPDATE_IN_FLIGHT_KEY,),
            ).fetchone()
            if not row:
                return
            data = json.loads(row[0])
            data["completed_at"] = time.time()
            conn.execute(
                "INSERT OR REPLACE INTO user_prefs (key, value) VALUES (?, ?)",
                (_UPDATE_IN_FLIGHT_KEY, json.dumps(data)),
            )
    except Exception:  # nosec B110
        pass


def update_min_disk_in_flight(disk_gb: float, db_path: Optional[str] = None) -> None:
    """Record a new minimum disk reading during the in-flight window."""
    _db = db_path or DB_PATH
    try:
        with sqlite3.connect(_db) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key = ?",
                (_UPDATE_IN_FLIGHT_KEY,),
            ).fetchone()
            if not row:
                return
            data = json.loads(row[0])
            if disk_gb < data.get("min_disk_gb", disk_gb):
                data["min_disk_gb"] = disk_gb
                conn.execute(
                    "INSERT OR REPLACE INTO user_prefs (key, value) VALUES (?, ?)",
                    (_UPDATE_IN_FLIGHT_KEY, json.dumps(data)),
                )
    except Exception:  # nosec B110
        pass


def get_update_in_flight(db_path: Optional[str] = None) -> Optional[dict]:
    """Return the in-flight record if the active window is open, else None.

    Active window: not yet completed, OR within settle period after completion.
    Safety timeout at 2 h from start handles hung updates.
    The row is kept indefinitely; callers can still read it via
    get_recent_update_context even after the active window closes.
    """
    _db = db_path or DB_PATH
    now = time.time()
    try:
        with sqlite3.connect(_db) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key = ?",
                (_UPDATE_IN_FLIGHT_KEY,),
            ).fetchone()
        if not row:
            return None
        data = json.loads(row[0])
        started_at = data.get("started_at", 0)
        if now - started_at > _UPDATE_IN_FLIGHT_MAX_TTL_SECONDS:
            return None  # safety timeout
        completed_at = data.get("completed_at")
        if completed_at is None:
            return data  # still running
        if now - completed_at < _UPDATE_IN_FLIGHT_SETTLE_SECONDS:
            return data  # in settle window
        return None
    except Exception:  # nosec B110
        return None


def is_update_in_flight(db_path: Optional[str] = None) -> bool:
    """Return True if an update execution window is currently active."""
    return get_update_in_flight(db_path=db_path) is not None


def get_recent_update_context(
    hours: float = 24.0, db_path: Optional[str] = None
) -> str:
    """Return a one-line context string if an update completed within the last N hours.

    Returns empty string if no recent update. Injected into initial_context for
    disk-recovery and host-health investigations so the LLM knows a disk dip may
    have been caused by an update image pull.
    """
    import datetime as _dt

    _db = db_path or DB_PATH
    now = time.time()
    try:
        with sqlite3.connect(_db) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key = ?",
                (_UPDATE_IN_FLIGHT_KEY,),
            ).fetchone()
        if not row:
            return ""
        data = json.loads(row[0])
        completed_at = data.get("completed_at")
        started_at = data.get("started_at", 0)
        ref_ts = completed_at if completed_at is not None else started_at
        if now - ref_ts > hours * 3600:
            return ""
        component = data.get("component", "?")
        version = data.get("version", "?")
        status = "completed" if completed_at else "in progress"
        ts_str = _dt.datetime.fromtimestamp(ref_ts, _dt.timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
        line = f"Recent update ({status}): {component} \u2192 {version} at {ts_str}."
        min_disk = data.get("min_disk_gb")
        disk_before = data.get("disk_before_gb", 0.0)
        if min_disk is not None and disk_before > 0 and disk_before - min_disk > 0.1:
            line += (
                f" Disk dipped to {min_disk:.1f} GB during the update"
                f" (before: {disk_before:.1f} GB). This may explain recent disk or"
                f" memory alerts."
            )
        return line
    except Exception:  # nosec B110
        return ""


def max_observed_update_dip_gb(db_path: Optional[str] = None) -> float:
    """Return the largest disk dip seen on the last completed update, in GB.

    Reads the persisted update:in_flight user_prefs row (kept indefinitely after
    the active window closes) to derive disk_before - min_disk for the most recent
    completed update.  Returns 0.0 when no history is available.
    """
    _db = db_path or DB_PATH
    try:
        with sqlite3.connect(_db) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key = ?",
                (_UPDATE_IN_FLIGHT_KEY,),
            ).fetchone()
        if not row:
            return 0.0
        data = json.loads(row[0])
        if data.get("completed_at") is None:
            return 0.0  # still in progress or never completed
        disk_before = data.get("disk_before_gb", 0.0)
        min_disk = data.get("min_disk_gb", disk_before)
        return max(0.0, disk_before - min_disk)
    except Exception:  # nosec B110
        return 0.0


def required_update_headroom_gb(db_path: Optional[str] = None) -> float:
    """Minimum free disk (GB) required before a Core or OS update is safe to execute.

    = Supervisor floor (1.0 GB) + max(observed dip, default dip) + execution margin.
    Used by run_update_preflight (card-time), the card-time warning in
    tool_executor._finish_update_analysis, and run_execution_disk_preflight
    (execution-time) so all three check the same threshold.
    """
    dip = max(max_observed_update_dip_gb(db_path), _DEFAULT_UPDATE_DIP_GB)
    return _SUPERVISOR_DISK_FLOOR_GB + dip + _EXECUTION_DISK_MARGIN_GB


# ── Loop pause/resume during reboot ──────────────────────────────────────────
_REBOOT_PAUSE_LOOPS = [
    "ha_log_monitor",
    "ha_log_monitor_supervisor",
    "resource_poll",
    "disk_usage_poll",
    "notification_poll",
    "repair_poll",
    "lovelace_poll",
]


def _pause_loops_for_reboot() -> None:
    """Pause monitoring loops that would produce noisy errors during a reboot."""
    from utils.agent.supervisor import get_supervisor_instance

    sv = get_supervisor_instance()
    if sv is None:
        return
    for name in _REBOOT_PAUSE_LOOPS:
        try:
            sv.pause(name)
        except Exception:  # nosec B110 — loop may not exist in all deployments
            pass
    log.info("reboot_loops_paused", loops=_REBOOT_PAUSE_LOOPS)


def _resume_loops_after_reboot() -> None:
    """Resume monitoring loops after HA comes back online."""
    from utils.agent.supervisor import get_supervisor_instance

    sv = get_supervisor_instance()
    if sv is None:
        return
    for name in _REBOOT_PAUSE_LOOPS:
        try:
            sv.resume(name)
        except Exception:  # nosec B110 — loop may not exist in all deployments
            pass
    log.info("reboot_loops_resumed", loops=_REBOOT_PAUSE_LOOPS)


# ── Activity widget step emission ─────────────────────────────────────────────
def _emit_step(status: str, activity: str = "update_execution") -> None:
    """Publish an agent_step SSE event so the activity widget shows progress."""
    try:
        from utils.agent.supervisor import publish_event

        publish_event(
            {
                "event_type": "agent_step",
                "tool": "update",
                "status": status,
                "activity": activity,
            }
        )
    except Exception:  # nosec B110 — best-effort; never block update execution
        pass


_GITHUB_API_URL = (
    "https://api.github.com/repos/home-assistant/core/releases/tags/{version}"
)


def _enumerate_intermediate_core_versions(
    installed_version: str, target_version: str
) -> list[str]:
    """Enumerate HA Core milestone versions between installed (exclusive) and target (inclusive).

    Returns intermediate minor x.0 releases plus the target. If installed and target
    share the same minor (or differ only by patch), returns only the target.

    Examples::
        installed=2026.1.2, target=2026.3.1 → ["2026.2.0", "2026.3.1"]
        installed=2026.2.0, target=2026.3.1 → ["2026.3.1"]
        installed=2026.3.0, target=2026.3.1 → ["2026.3.1"]
    """

    def _parse_core(v: str) -> Optional[tuple[int, int]]:
        parts = v.split(".")
        if len(parts) >= 2 and len(parts[0]) == 4 and parts[0].startswith("20"):
            try:
                return (int(parts[0]), int(parts[1]))
            except ValueError:
                pass
        return None

    iv = _parse_core(installed_version)
    tv = _parse_core(target_version)
    if iv is None or tv is None:
        return [target_version]

    iy, im = iv
    ty, tm = tv
    versions: list[str] = []
    curr_y, curr_m = iy, im + 1
    while (curr_y, curr_m) < (ty, tm):
        versions.append(f"{curr_y}.{curr_m}.0")
        curr_m += 1
        if curr_m > 12:
            curr_m = 1
            curr_y += 1
    versions.append(target_version)
    return versions


# Match github.com HTML release URLs and rewrite them to the API form so the
# JSON body field (release notes) is directly accessible.
_GITHUB_RELEASE_HTML_RE = re.compile(
    r"https?://github\.com/([^/]+/[^/]+)/releases/(?:tag/)?([^/?\s]+)"
)

# Strip <ha-alert>…</ha-alert> blocks (including multi-line) to reveal stub WS notes.
_HA_ALERT_RE = re.compile(r"<ha-alert\b[^>]*>.*?</ha-alert>", re.DOTALL | re.IGNORECASE)

# A WS release-notes body is a stub when, after removing <ha-alert> blocks, the
# remaining text is under this many characters.
_WS_STUB_THRESHOLD = 200


def _is_stub_notes(notes: str) -> bool:
    """Return True when *notes* is a WS stub (only ha-alert boilerplate, no real content)."""
    stripped = _HA_ALERT_RE.sub("", notes).strip()
    return len(stripped) < _WS_STUB_THRESHOLD


def _is_alert_only(notes: str) -> bool:
    """Return True when *notes* has no content outside <ha-alert> blocks (#1029).

    Stricter than ``_is_stub_notes``: a short but real add-on changelog is not
    alert-only, while HA's OS-update "reboot required" notice is.
    """
    return not _HA_ALERT_RE.sub("", notes).strip()


def _rewrite_github_release_url(url: str) -> str:
    """Rewrite a github.com HTML release URL to its GitHub API counterpart."""
    m = _GITHUB_RELEASE_HTML_RE.match(url)
    if m:
        return f"https://api.github.com/repos/{m.group(1)}/releases/tags/{m.group(2)}"
    return url


# A changelog version header: "## 26.11.1 (2026-12-05)", "## [1.2.3] - date",
# "### v0.32.0", "## 26.6.3-1", "## [2026.03.25-ab9deb66]".  Group 1 = dotted
# numeric core, group 2 = optional "-suffix".
_CHANGELOG_VERSION_HEADER_RE = re.compile(
    r"^#{1,4}\s*\[?v?(\d+(?:\.\d+)+)(?:-([0-9A-Za-z]+))?\]?(?=[\s(\-]|$)"
)
_VERSION_CORE_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z]+))?")


def _parse_changelog_version(version: str) -> Optional[tuple[int, ...]]:
    """Leniently parse *version* into a comparable int tuple, or None.

    ``v`` prefixes are dropped; a numeric ``-N`` suffix (add-on rebuilds such as
    ``26.6.3-1``) sorts after the bare version; a non-numeric suffix (a commit
    hash) is ignored.  Trailing zeros are stripped so ``1.2`` == ``1.2.0``.
    """
    m = _VERSION_CORE_RE.match(version.strip())
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    suffix = m.group(2)
    rebuild = int(suffix) if suffix and suffix.isdigit() else 0
    # Pad the core to a fixed width so the rebuild number never compares
    # against a version component.
    return tuple(parts + [0] * (6 - len(parts))) + (rebuild,)


def slice_changelog_to_range(text: str, installed: str, target: str) -> str:
    """Keep only the changelog sections for versions in (installed, target].

    Sections start at a markdown header that names a version (see
    ``_CHANGELOG_VERSION_HEADER_RE``) and run until the next such header.  The
    text is returned unchanged when either bound does not parse, when no version
    headers are found, or when no section falls in the range (better to show
    too much than to hide the target's notes).  A one-line note names the range
    and lists the skipped intermediate versions so the agent sees them.
    """
    lo = _parse_changelog_version(installed) if installed else None
    hi = _parse_changelog_version(target) if target else None
    if lo is None or hi is None or lo >= hi:
        return text
    lines = text.splitlines()
    starts: list[tuple[int, str, tuple[int, ...]]] = []
    for idx, line in enumerate(lines):
        m = _CHANGELOG_VERSION_HEADER_RE.match(line)
        if not m:
            continue
        label = m.group(1) + (f"-{m.group(2)}" if m.group(2) else "")
        parsed = _parse_changelog_version(label)
        if parsed is not None:
            starts.append((idx, label, parsed))
    if not starts:
        return text
    kept: list[str] = []
    kept_labels: list[str] = []
    for n, (idx, label, parsed) in enumerate(starts):
        if not (lo < parsed <= hi):
            continue
        end = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        kept.append("\n".join(lines[idx:end]).rstrip())
        kept_labels.append(label)
    if not kept:
        return text
    if len(kept) == len(starts):
        return text
    header = (
        f"[Changelog trimmed to versions after {installed} up to {target}: "
        f"{', '.join(kept_labels)}.]"
    )
    return header + "\n\n" + "\n\n".join(kept)


_GITHUB_REPO_URL_RE = re.compile(
    r"^https?://github\.com/([^/\s]+)/([^/\s#?]+?)(?:\.git)?"
    r"(?:/tree/([^/\s]+)(?:/([^\s#?]+?))?)?/?$"
)


def addon_changelog_url(url: Optional[str], slug: str, version: str) -> Optional[str]:
    """Derive where an add-on's release notes live from Supervisor metadata.

    *url* is the add-on's ``url`` from ``ha apps info <slug> --raw-json``; it
    may hold several space-separated URLs (the first is used).  Rules:

    - ``github.com/<o>/<r>/tree/<branch>/<path>`` → that folder's CHANGELOG.md
    - ``github.com/<o>/app-<name>`` (per-app repos, e.g. home-assistant/app-ssh,
      hassio-addons/app-tailscale) ship GitHub releases and no CHANGELOG.md →
      the release tag for *version*
    - ``github.com/<o>/<r>`` (multi-add-on repos) → ``<r>/HEAD/<folder>/CHANGELOG.md``
      where folder is the slug minus its ``<repo-hash>_`` prefix

    Returns None when the URL is missing or not a GitHub repository URL: the
    caller must not guess one.
    """
    if not url:
        return None
    first = url.split()[0] if url.split() else ""
    m = _GITHUB_REPO_URL_RE.match(first)
    if not m:
        return None
    owner, repo, branch, path = m.group(1), m.group(2), m.group(3), m.group(4)
    if branch:
        folder = f"{path.rstrip('/')}/" if path else ""
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{folder}CHANGELOG.md"
    if repo.startswith("app-"):
        if not version:
            return f"https://github.com/{owner}/{repo}/releases"
        return f"https://github.com/{owner}/{repo}/releases/tag/{version}"
    folder = slug.split("_", 1)[1] if "_" in slug else slug
    if not folder:
        return None
    return (
        f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/{folder}/CHANGELOG.md"
    )


async def _addon_changelog_url_for_slug(
    slug: str, ssh_client: Any, version: str
) -> Optional[str]:
    """Read the add-on ``url`` via ``ha apps info <slug> --raw-json`` and derive
    its changelog URL with ``addon_changelog_url``.  None on any error."""
    try:
        _, stdout, _ = await ssh_client.run(
            f"ha apps info {slug} --raw-json", check=False
        )
        data = json.loads(stdout)
        info = data.get("data", {}) if isinstance(data, dict) else {}
        url = info.get("url") if isinstance(info, dict) else None
    except Exception as exc:
        log.warning(
            "addon_changelog_url_lookup_failed",
            slug=slug,
            error=f"{type(exc).__name__}: {exc}",
        )
        return None
    return addon_changelog_url(url if isinstance(url, str) else None, slug, version)


# A GitHub release link in a changelog: ".../releases" or ".../releases/tag/<t>".
# Wrapper add-ons (alexbelgium etc.) point at the upstream project this way.
_UPSTREAM_RELEASE_LINK_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?"
    r"/releases(?:/tag/([^\s)\]>\"'#?]+))?"
)
_GITHUB_REPO_IN_URL_RE = re.compile(
    r"https?://(?:raw\.githubusercontent\.com|github\.com|api\.github\.com/repos)"
    r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?=[/?#\s]|$)"
)
_UPSTREAM_MAX_REPOS = 3
_UPSTREAM_MAX_TAGS = 5
_UPSTREAM_PER_PAGE = 20
_UPSTREAM_BODY_CAP = 6000
_UPSTREAM_SUFFIX = ".upstream.json"


def extract_upstream_release_links(text: str) -> list[str]:
    """Return the GitHub release URLs in *text*, normalised and de-duplicated.

    Each is ``https://github.com/<o>/<r>/releases`` or
    ``https://github.com/<o>/<r>/releases/tag/<t>``, in order of first appearance.
    """
    seen: list[str] = []
    for m in _UPSTREAM_RELEASE_LINK_RE.finditer(text or ""):
        owner, repo, tag = m.group(1), m.group(2), m.group(3)
        url = f"https://github.com/{owner}/{repo}/releases"
        if tag:
            url += f"/tag/{tag}"
        if url not in seen:
            seen.append(url)
    return seen


def github_repo_of(url: Optional[str]) -> Optional[str]:
    """Return ``owner/repo`` for a github.com / raw / API URL, else None."""
    if not url:
        return None
    m = _GITHUB_REPO_IN_URL_RE.match(url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


@dataclass
class UpstreamNotes:
    """Upstream GitHub release notes for a wrapper add-on update (#1424).

    *complete* is True only when every in-range upstream release was fetched.
    *text* holds one ``# Upstream <repo> <tag>`` section per release (oldest
    first); it may be non-empty when incomplete (partial fetch).
    """

    text: str
    complete: bool
    repos: list[str] = field(default_factory=list)
    reason: str = ""


def _cap_body(body: str) -> str:
    body = (body or "").strip() or "(empty release body)"
    if len(body) > _UPSTREAM_BODY_CAP:
        body = body[:_UPSTREAM_BODY_CAP].rstrip() + "\n[…release body truncated]"
    return body


async def _fetch_github_api_json(url: str) -> Any:  # pragma: no cover
    """GET a GitHub API URL and return the parsed JSON (follows repo renames)."""
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        resp = await client.get(
            url, headers={"Accept": "application/vnd.github.v3+json"}
        )
        resp.raise_for_status()
        return resp.json()


async def _fetch_upstream_repo(
    repo: str,
    tags: list[str],
    lo: Optional[tuple[int, ...]],
    hi: Optional[tuple[int, ...]],
    fetcher: Any,
) -> tuple[list[tuple[tuple[int, ...], str, str]], bool, str]:
    """Fetch one upstream repo's releases.

    Explicit *tags* are fetched one by one (a bare-version tag that 404s is
    retried with a ``v`` prefix, since app-* repos tag ``v0.31.0``).  Without
    tags, the release list is range-filtered to (lo, hi].  Returns
    ``(sections, complete, reason)`` where sections are ``(sort_key, tag, body)``.
    """
    api = f"https://api.github.com/repos/{repo}/releases"
    out: list[tuple[tuple[int, ...], str, str]] = []
    if tags:
        for tag in tags[:_UPSTREAM_MAX_TAGS]:
            candidates = [tag] if tag.startswith("v") else [tag, f"v{tag}"]
            data: Any = None
            last_exc: Optional[Exception] = None
            for cand in candidates:
                try:
                    data = await fetcher(f"{api}/tags/{cand}")
                    break
                except Exception as exc:  # nosec B112
                    last_exc = exc
                    continue
            if not isinstance(data, dict):
                return out, False, f"fetch failed for {repo} {tag}: {last_exc}"
            name = str(data.get("tag_name") or tag)
            key = _parse_changelog_version(name) or ()
            out.append((key, name, _cap_body(str(data.get("body") or ""))))
        return out, len(tags) <= _UPSTREAM_MAX_TAGS, ""
    if lo is None or hi is None:
        return out, False, "installed/target version does not parse"
    try:
        data = await fetcher(f"{api}?per_page={_UPSTREAM_PER_PAGE}")
    except Exception as exc:
        return out, False, f"fetch failed for {repo}: {type(exc).__name__}: {exc}"
    if not isinstance(data, list):
        return out, False, f"unexpected release list shape for {repo}"
    oldest: Optional[tuple[int, ...]] = None
    for rel in data:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = str(rel.get("tag_name") or "")
        parsed = _parse_changelog_version(tag)
        if parsed is None:
            continue
        oldest = parsed if oldest is None or parsed < oldest else oldest
        if rel.get("prerelease"):
            continue
        if lo < parsed <= hi:
            out.append((parsed, tag, _cap_body(str(rel.get("body") or ""))))
    if not out:
        return out, False, f"no {repo} release found in the update range"
    # A full page whose oldest release is still newer than the installed version
    # may hide in-range releases on page 2.
    if len(data) >= _UPSTREAM_PER_PAGE and (oldest is None or oldest > lo):
        return out, False, f"{repo} release list does not reach back to installed"
    return out, True, ""


async def fetch_upstream_release_notes(
    notes: str,
    installed: str,
    target: str,
    cache_dir: str,
    entity_id: str,
    *,
    own_repo: Optional[str] = None,
    _fetcher: Any = None,
) -> Optional[UpstreamNotes]:
    """Follow GitHub release links in add-on *notes* to the upstream notes (#1424).

    Wrapper add-ons say only "Update to latest version from <o>/<r> (changelog:
    https://github.com/<o>/<r>/releases)".  For each linked repo other than
    *own_repo* (at most three), fetch the releases whose tag is in
    (installed, target] — or exactly the linked tags — via the GitHub API.

    Returns None when *notes* links no upstream releases.  Only complete results
    are cached (``<entity>_<target>.upstream.json`` beside the notes cache), so
    a failed fetch is retried on the next run.  Respects ``ALLOW_DIAGNOSTIC_WAN``.
    """
    own = (own_repo or "").lower()
    by_repo: dict[str, list[str]] = {}
    for url in extract_upstream_release_links(notes):
        m = _UPSTREAM_RELEASE_LINK_RE.match(url)
        if not m:  # pragma: no cover — normalised URLs always match
            continue
        repo = f"{m.group(1)}/{m.group(2)}"
        if repo.lower() == own:
            continue
        tags = by_repo.setdefault(repo, [])
        if m.group(3) and m.group(3) not in tags:
            tags.append(m.group(3))
    if not by_repo:
        return None
    repos = list(by_repo)[:_UPSTREAM_MAX_REPOS]

    _safe_eid = entity_id.replace(".", "_").replace("/", "_")
    cache_path = Path(cache_dir) / f"{_safe_eid}_{target}{_UPSTREAM_SUFFIX}"
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text())
            return UpstreamNotes(
                text=str(cached["text"]), complete=True, repos=list(cached["repos"])
            )
        except Exception as exc:
            log.warning(
                "upstream_notes_cache_unreadable", path=str(cache_path), error=str(exc)
            )

    if not getattr(_config, "ALLOW_DIAGNOSTIC_WAN", True):
        return UpstreamNotes(
            text="", complete=False, repos=repos, reason="diagnostic WAN disabled"
        )

    fetcher = _fetcher or _fetch_github_api_json
    lo = _parse_changelog_version(installed) if installed else None
    hi = _parse_changelog_version(target) if target else None
    parts: list[str] = []
    complete = len(by_repo) <= _UPSTREAM_MAX_REPOS
    reasons: list[str] = []
    for repo in repos:
        sections, ok, reason = await _fetch_upstream_repo(
            repo, by_repo[repo], lo, hi, fetcher
        )
        if not ok:
            complete = False
            reasons.append(reason)
            log.warning(
                "upstream_release_notes_incomplete",
                entity_id=entity_id,
                repo=repo,
                reason=reason,
            )
        for _key, tag, body in sorted(sections, key=lambda s: s[0]):
            parts.append(f"# Upstream {repo} {tag}\n\n{body}")
    text = "\n\n---\n\n".join(parts)
    result = UpstreamNotes(
        text=text, complete=complete, repos=repos, reason="; ".join(reasons)
    )
    if complete and text:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"text": text, "repos": repos}))
    return result


async def _fetch_github_release_notes(version: str) -> str:  # pragma: no cover
    """Fetch release notes body from the GitHub API for a given HA Core version."""
    url = _GITHUB_API_URL.format(version=version)
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            url,
            headers={"Accept": "application/vnd.github.v3+json"},
        )
        resp.raise_for_status()
        data = resp.json()
    return data.get("body") or "No release notes available."


async def _fetch_release_notes_from_url(url: str) -> str:  # pragma: no cover
    """Fetch release notes from an arbitrary URL (e.g. HACS or App release pages)."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            url,
            headers={
                "Accept": "application/vnd.github.v3+json,application/json",
            },
        )
        if resp.status_code == 200:
            try:
                data = resp.json()
                # GitHub API release JSON — return the body field directly.
                if "tag_name" in data and "body" in data:
                    return data.get("body") or "No release notes available."
                return data.get("body") or data.get("description") or str(data)
            except Exception:  # nosec B110
                pass
        # Fall back to raw text for non-JSON responses (e.g. changelog pages).
        resp.raise_for_status()
        return resp.text


async def fetch_release_notes_cached(
    version: str,
    cache_dir: str,
    *,
    entity_id: Optional[str] = None,
    release_url: Optional[str] = None,
    changelog_url: Optional[str] = None,
    ws_fetcher=None,  # injectable: async callable(entity_id) -> str | None
    _fetcher=None,  # injectable for tests (HA Core GitHub fetch)
    _blog_post_fetcher=None,  # injectable for tests: callable(url) -> bytes|str
) -> str:
    """Return cached release notes; fetch from GitHub API if not yet cached.

    For HA Core versions (YYYY.M.P), fetches from the home-assistant/core
    GitHub API.  For HACS / App / add-on updates (non-YYYY versions), the
    fetch order is:

    1. WS ``update/release_notes`` (when ``ws_fetcher`` and ``entity_id`` are
       provided) — most reliable for supervisor add-ons.
    2. ``release_url`` (HTTP fetch) — used when WS notes are absent.
    3. A concrete URL for the agent to fetch directly: the release_url repo's
       CHANGELOG.md, else *changelog_url* (derived from the add-on's Supervisor
       metadata by ``addon_changelog_url``).  No URL is guessed when neither is
       known (#1422).

    Cache key for non-core: ``{entity_id}_{version}.txt`` to avoid collisions
    between different add-ons that share a version string (e.g. ``0.7.1``).
    Core cache key is unchanged: ``{version}.txt``.

    GA monthly (``.0``) Core releases set the GitHub body to a blog-link stub
    (<500 chars).  When detected, the stub's blog URL is extracted and the real
    article is fetched via ``fetch_blog_post`` and cached.  If the blog is
    unreachable, the beta PR-list fallback is returned with an ``INCOMPLETE:``
    prefix and is **not** cached under ``<version>.txt`` (so the next call
    re-attempts the blog fetch).
    """
    _is_ha_core = version[:4].isdigit() and version.startswith("20")

    # Non-core cache key includes the entity_id to avoid cross-add-on collisions.
    if _is_ha_core or entity_id is None:
        cache_path = Path(cache_dir) / f"{version}.txt"
    else:
        _safe_eid = entity_id.replace(".", "_").replace("/", "_")
        cache_path = Path(cache_dir) / f"{_safe_eid}_{version}.txt"

    if cache_path.exists():
        cached = cache_path.read_text()
        # A cached alert-only WS stub must not block the GitHub fallback: refetch
        # when a GitHub release URL could supply the real notes (#1029).
        if not (
            not _is_ha_core
            and _is_alert_only(cached)
            and release_url
            and _GITHUB_RELEASE_HTML_RE.match(release_url)
        ):
            return cached

    if not _is_ha_core:
        # 1. Try WS update/release_notes first — most reliable for supervisor add-ons.
        if ws_fetcher is not None and entity_id is not None:
            try:
                ws_notes = await ws_fetcher(entity_id)
                if ws_notes:
                    # If the WS body is a stub (only <ha-alert> boilerplate) and a
                    # GitHub release URL is available, try to fetch the real notes.
                    if _is_stub_notes(ws_notes) and release_url:
                        _allow_wan = getattr(_config, "ALLOW_DIAGNOSTIC_WAN", True)
                        if _allow_wan and _GITHUB_RELEASE_HTML_RE.match(release_url):
                            _api_url = _rewrite_github_release_url(release_url)
                            try:
                                gh_notes = await _fetch_release_notes_from_url(_api_url)
                                if not _is_alert_only(gh_notes):
                                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                                    cache_path.write_text(gh_notes)
                                    return gh_notes
                            except Exception:  # nosec B110
                                pass
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(ws_notes)
                    return ws_notes
            except Exception as exc:  # nosec B110
                log.warning(
                    "release_notes_ws_failed",
                    entity_id=entity_id,
                    error=f"{type(exc).__name__}: {exc}",
                )

        # 2. Try release_url HTTP fetch.  Rewrite HTML github.com release URLs to
        # the API form so the JSON body field is directly accessible.
        if release_url:
            _api_url = _rewrite_github_release_url(release_url)
            try:
                notes = await _fetch_release_notes_from_url(_api_url)
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(notes)
                return notes
            except Exception as exc:  # nosec B110
                log.warning(
                    "release_notes_url_failed",
                    entity_id=entity_id,
                    url=_api_url,
                    error=f"{type(exc).__name__}: {exc}",
                )

        # 3. Build a concrete URL for the agent: the release_url repo's
        # CHANGELOG.md (HACS integrations), else the Supervisor-derived add-on
        # changelog URL.  Never guess one from the entity id (#1422).
        _changelog_url: Optional[str] = None
        if release_url:
            _m = _GITHUB_RELEASE_HTML_RE.match(release_url)
            if _m:
                _repo = _m.group(1)  # e.g. "basnijholt/spook"
                _changelog_url = (
                    f"https://raw.githubusercontent.com/{_repo}/main/CHANGELOG.md"
                )
        if _changelog_url is None and changelog_url:
            _changelog_url = changelog_url
        if _changelog_url is None:
            return "Release notes unavailable via WebSocket or release URL."
        return (
            f"Release notes unavailable via WebSocket or release URL. "
            f"Fetch the changelog directly: {_changelog_url}"
        )

    fetcher = _fetcher or _fetch_github_release_notes
    notes = await fetcher(version)
    if len(notes.strip()) < 500:
        # GA Core stub — extract the blog URL and fetch the real article
        from utils.knowledge.ha_blog_scraper import (
            extract_blog_url_from_stub,
            fetch_blog_post as _fetch_blog_post,
        )

        _blog_url = extract_blog_url_from_stub(notes)
        _blog_text: Optional[str] = None
        if _blog_url and getattr(_config, "ALLOW_DIAGNOSTIC_WAN", True):
            try:
                if _blog_post_fetcher is not None:
                    _blog_text = _fetch_blog_post(
                        _blog_url, _fetcher=_blog_post_fetcher
                    )
                else:
                    _blog_text = await asyncio.to_thread(_fetch_blog_post, _blog_url)
            except Exception as _blog_exc:  # nosec B110
                log.warning(
                    "release_notes_blog_fetch_failed",
                    url=_blog_url,
                    error=str(_blog_exc),
                )

        if _blog_text and len(_blog_text.strip()) >= 500:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(_blog_text)
            return _blog_text

        # Blog unavailable — beta PR-list as INCOMPLETE fallback (not cached)
        _beta_notes: Optional[str] = None
        parts = version.split(".")
        if len(parts) >= 2:
            minor_base = f"{parts[0]}.{parts[1]}.0"
            for beta_num in range(5, -1, -1):
                try:
                    candidate = await fetcher(f"{minor_base}b{beta_num}")
                    if len(candidate.strip()) >= 500:
                        _beta_notes = candidate
                        break
                except Exception:  # nosec B112
                    continue
        return f"INCOMPLETE: {_beta_notes or notes}"

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(notes)
    return notes


def _format_update_table(updates: list[UpdateStatus]) -> str:
    if not updates:
        return "No update entities found via REST API."

    header = f"{'Component':<30} {'Installed':<20} {'Latest':<20} {'Available':<10}"
    separator = "-" * len(header)
    rows = [header, separator]
    for u in updates:
        available = "YES" if u.update_available else "no"
        rows.append(
            f"{u.component:<30} {u.installed_version:<20} {u.latest_version:<20} {available:<10}"
        )
    return "\n".join(rows)


@dataclass
class UpdatePreflight:
    """Result of a pre-update preflight check."""

    disk_before_gb: float
    disk_after_gb: float
    backups_purged_count: int
    disk_ok: bool  # True when disk_after_gb >= required_update_headroom_gb()
    supervisor_status: str  # "current" | "update_available" | "unknown"
    problems: list = field(default_factory=list)


@dataclass
class UpdateExecResult:
    """Typed result from execute_update / execute_addon_update.

    stage values:
      "precondition"   — a pre-install check failed (e.g. Marketplace warning not accepted);
                         retryable once the user resolves the condition.
      "service_error"  — update.install returned a non-200 / non-timeout error;
                         retryable if the user resolves the HA-side issue.
      "install_timeout"— the poll timed out; update may be in-progress; ambiguous.
      "installed"      — update confirmed installed successfully.
      "regression"     — installed but post-install checks found a regression.
    """

    success: bool
    stage: Literal[
        "precondition", "service_error", "install_timeout", "installed", "regression"
    ]
    error: str = ""


# _PREFLIGHT_DISK_BUFFER_GB removed — use required_update_headroom_gb() for the unified threshold.


@dataclass
class ExecutionDiskPreflight:
    """Result of an execution-time disk preflight check."""

    ok: bool  # True when disk_after_gb >= required_update_headroom_gb()
    disk_before_gb: float
    disk_after_gb: float
    headroom_required_gb: float
    retention_purged: int  # offloaded HA backups deleted by enforce_ha_retention
    supervisor_repair_ran: bool
    message: str  # human-readable reason when ok=False, else empty


async def run_execution_disk_preflight(
    ssh_client: SSHClientProtocol,
    db_path: Optional[str] = None,
) -> "ExecutionDiskPreflight":
    """Execution-time preflight: ensure enough disk before the update backup.

    1. Check free disk >= required_update_headroom_gb().
    2. If short, run safe cleanup pre-approved by the user update card approval:
       a. enforce_ha_retention() -- delete confirmed-offloaded backups from HA.
       b. ha supervisor repair -- clears docker layer cache and stale images.
    3. Re-poll disk.  Return ok=True if headroom is now sufficient; ok=False to abort.
    """
    from .ha_agent_advanced import enforce_ha_retention
    from utils.disk.resource import get_resource_status, poll_host_resources

    headroom = required_update_headroom_gb(db_path)

    # Always fetch a fresh reading rather than trusting cached monitoring state.
    # Zero-disk is impossible on a running HA host — treat it as a parse failure.
    # On any error, fail open: an approved update must not be blocked by a monitoring gap.
    _fail_open = ExecutionDiskPreflight(
        ok=True,
        disk_before_gb=0.0,
        disk_after_gb=0.0,
        headroom_required_gb=headroom,
        retention_purged=0,
        supervisor_repair_ran=False,
        message="",
    )
    try:
        status = await poll_host_resources(
            ssh_client, HA_DISK_WARN_GB, HA_DISK_CRITICAL_GB, HA_MEM_WARN_MB
        )
        disk_before = status.disk_free_gb
        if disk_before <= 0.0:
            log.warning(
                "execution_preflight_disk_zero", detail="treating as parse failure"
            )
            return _fail_open
    except Exception as exc:
        log.warning("execution_preflight_disk_poll_failed", error=str(exc))
        return _fail_open

    if disk_before >= headroom:
        return ExecutionDiskPreflight(
            ok=True,
            disk_before_gb=disk_before,
            disk_after_gb=disk_before,
            headroom_required_gb=headroom,
            retention_purged=0,
            supervisor_repair_ran=False,
            message="",
        )

    # Safe cleanup step 1: retain offloaded backups (pre-approved by update card).
    purged = await enforce_ha_retention(ssh_client=ssh_client)

    # Safe cleanup step 2: ha supervisor repair (pre-approved by update card).
    supervisor_repair_ran = False
    try:
        await ssh_client.run("ha supervisor repair", check=False)
        supervisor_repair_ran = True
        log.info(
            "execution_preflight_supervisor_repair",
            context="pre-approved by update card approval",
        )
    except Exception as exc:
        log.warning("execution_preflight_supervisor_repair_failed", error=str(exc))

    # Re-poll to get a fresh reading after cleanup.
    status = await poll_host_resources(
        ssh_client, HA_DISK_WARN_GB, HA_DISK_CRITICAL_GB, HA_MEM_WARN_MB
    )
    disk_after = status.disk_free_gb
    ok = disk_after >= headroom

    if ok:
        message = ""
    else:
        actions = []
        if purged:
            actions.append(f"deleted {purged} offloaded backup(s) from HA")
        if supervisor_repair_ran:
            actions.append("ran ha supervisor repair")
        actions_str = ", ".join(actions) if actions else "no cleanup available"
        message = (
            f"Disk insufficient for update: {disk_after:.1f} GB free, "
            f"{headroom:.1f} GB required (Supervisor floor 1.0 GB + "
            f"expected image pull + 0.5 GB margin). "
            f"Cleanup: {actions_str}. Free disk manually before retrying."
        )

    log.info(
        "execution_preflight_complete",
        ok=ok,
        disk_before_gb=round(disk_before, 2),
        disk_after_gb=round(disk_after, 2),
        headroom_required_gb=round(headroom, 2),
        retention_purged=purged,
        supervisor_repair_ran=supervisor_repair_ran,
    )
    return ExecutionDiskPreflight(
        ok=ok,
        disk_before_gb=disk_before,
        disk_after_gb=disk_after,
        headroom_required_gb=headroom,
        retention_purged=purged,
        supervisor_repair_ran=supervisor_repair_ran,
        message=message,
    )


async def run_update_preflight(
    ssh_client: Optional[SSHClientProtocol] = None,
    rest_client: Optional[HARestClientProtocol] = None,
    watch_dir: Optional[Path] = None,
) -> UpdatePreflight:
    """Pre-flight check before a Core or OS update approval card is sent.

    1. Read cached (or live) disk free on the HA host.
    2. If disk is below HA_DISK_WARN_GB + 1.5 GB, run enforce_ha_retention() to delete
       confirmed-offloaded backups from HA, then re-poll disk.
    3. Check whether the Supervisor has a pending update via REST or watch-dir scan.
    Returns a structured summary that is embedded in the update approval card body.
    """
    from .ha_agent_advanced import enforce_ha_retention
    from utils.disk.resource import get_resource_status, poll_host_resources
    from utils.ha.ssh_client import AsyncSSHClient

    disk_threshold = required_update_headroom_gb()

    # --- Step 1: get current disk reading ---
    cached = get_resource_status()
    if cached is not None:
        disk_before_gb = cached.disk_free_gb
    else:
        ssh = ssh_client or AsyncSSHClient(HA_HOST, HA_USER, SSH_KEY_PATH)
        status = await poll_host_resources(
            ssh, HA_DISK_WARN_GB, HA_DISK_CRITICAL_GB, HA_MEM_WARN_MB
        )
        disk_before_gb = status.disk_free_gb

    problems: list[str] = []
    purged = 0
    disk_after_gb = disk_before_gb

    # --- Step 2: enforce retention if disk is low ---
    if disk_before_gb < disk_threshold:
        ssh = ssh_client or AsyncSSHClient(HA_HOST, HA_USER, SSH_KEY_PATH)
        purged = await enforce_ha_retention(ssh_client=ssh)
        if purged == 0:
            problems.append(
                "No confirmed-offloaded backups available to delete — "
                "free disk manually before updating"
            )
        # Re-poll after enforcement to get a fresh reading
        fresh = await poll_host_resources(
            ssh, HA_DISK_WARN_GB, HA_DISK_CRITICAL_GB, HA_MEM_WARN_MB
        )
        disk_after_gb = fresh.disk_free_gb
        if disk_after_gb < disk_threshold:
            problems.append(
                f"Disk still at {disk_after_gb:.1f} GB after cleanup — "
                "update may not have enough space"
            )

    disk_ok = disk_after_gb >= disk_threshold

    # --- Step 3: check Supervisor update status ---
    supervisor_status = "unknown"
    try:
        if rest_client is not None:
            updates = await get_update_status(rest_client)
            sup_updates = [
                u for u in updates if "supervisor" in u.entity_id and u.update_available
            ]
            if sup_updates:
                supervisor_status = "update_available"
                problems.append(
                    "Supervisor update available — approve Supervisor before Core"
                )
            else:
                supervisor_status = "current"
        else:
            # Fallback: scan watch-dir for a pending Supervisor update card
            _watch_dir = watch_dir or Path(NOTIFY_WATCH_DIR)
            pending = _pending_higher_priority_components("core", _watch_dir)
            if "supervisor" in pending:
                supervisor_status = "update_available"
                problems.append(
                    "Supervisor update pending — approve Supervisor before Core"
                )
            else:
                supervisor_status = "current"
    except Exception as exc:
        log.error("update_preflight_supervisor_check_failed", error=str(exc))
        supervisor_status = "unknown"

    log.info(
        "update_preflight_complete",
        disk_before_gb=round(disk_before_gb, 2),
        disk_after_gb=round(disk_after_gb, 2),
        backups_purged=purged,
        disk_ok=disk_ok,
        supervisor_status=supervisor_status,
        problems=problems,
    )
    return UpdatePreflight(
        disk_before_gb=disk_before_gb,
        disk_after_gb=disk_after_gb,
        backups_purged_count=purged,
        disk_ok=disk_ok,
        supervisor_status=supervisor_status,
        problems=problems,
    )


def _component_risk_level(component: str) -> RiskLevel:
    """Return the risk level for a component update.

    Core and OS updates always require approval (CRITICAL).
    Supervisor updates are HIGH risk.
    Add-on updates are MEDIUM risk and may auto-execute at autonomy level 4.
    """
    if component in ("core", "os"):
        return RiskLevel.CRITICAL
    if component == "supervisor":
        return RiskLevel.HIGH
    return RiskLevel.MEDIUM


async def request_update_approval(
    update: UpdateStatus,
    gate: "AutonomyGate | FakeAutonomyGate",
    notifier: "NotifierProtocol",
    disk_free_gb: Optional[float] = None,
    disk_warn: bool = False,
    disk_critical: bool = False,
    notification_id: Optional[str] = None,
    watch_dir: Optional[Path] = None,
    ssh_client: Optional[SSHClientProtocol] = None,
    rest_client: Optional[HARestClientProtocol] = None,
) -> bool:
    """Send a per-component update approval card and wait for a decision.

    Returns True if the update should proceed, False if rejected or deferred.
    Risk is always CRITICAL for core/os, HIGH for supervisor, MEDIUM for add-ons.
    For Core and OS updates, runs a pre-flight check (disk clearance + Supervisor status)
    and embeds the result in the card body.
    """
    risk = _component_risk_level(update.component)
    nid = notification_id or str(uuid.uuid4())

    subject = (
        f"Update available: {update.component} "
        f"{update.installed_version} → {update.latest_version}"
    )
    body_parts = [f"Component: {update.component}", f"Risk: {risk.name}"]
    if update.release_summary:
        body_parts.append(f"Summary: {update.release_summary}")

    _watch_dir = watch_dir or Path(NOTIFY_WATCH_DIR)
    pending_higher = _pending_higher_priority_components(update.component, _watch_dir)
    if pending_higher:
        body_parts.append(
            f"⚠️ Apply {', '.join(pending_higher)} update(s) first — "
            "correct order: OS → Supervisor → Core → Add-ons"
        )

    # Run pre-flight for Core and OS updates: disk clearance + Supervisor check.
    preflight: Optional[UpdatePreflight] = None
    if update.component in ("core", "os"):
        try:
            preflight = await run_update_preflight(
                ssh_client=ssh_client,
                rest_client=rest_client,
                watch_dir=_watch_dir,
            )
            if preflight.backups_purged_count > 0:
                body_parts.append(
                    f"Pre-flight: freed space by removing "
                    f"{preflight.backups_purged_count} old backup(s) from HA — "
                    f"disk now {preflight.disk_after_gb:.1f} GB"
                )
            if not preflight.disk_ok:
                body_parts.append(
                    f"⚠️ Disk exhaustion risk: HA Supervisor downloads ~2–3 GB during "
                    f"a Core update. With {preflight.disk_after_gb:.1f} GB free, disk "
                    "may reach 0 GB. Free space before approving."
                )
            if (
                preflight.supervisor_status == "update_available"
                and update.component == "core"
            ):
                body_parts.append(
                    "⚠️ Supervisor update available — approve Supervisor before Core"
                )
        except Exception as exc:
            log.error("update_preflight_failed", error=str(exc))

    body = "\n".join(body_parts)

    from utils.hitl.card_types import CARD_TYPE_UPDATE

    payload: dict = {
        "notification_id": nid,
        "card_type": CARD_TYPE_UPDATE,
        "component": update.component,
        "entity_id": update.entity_id,
        "installed_version": update.installed_version,
        "latest_version": update.latest_version,
        "release_url": update.release_url,
        "release_summary": update.release_summary,
        "risk": risk.name,
        "severity": risk.name,
        "breaking_changes": [],
        "affected_config_keys": [],
        "pueo_command_risks": [],
        "advisory": None,
        "safe_to_update": None,
        "disk_free_gb": disk_free_gb,
        "disk_warn": disk_warn,
        "disk_critical": disk_critical,
        "preflight_disk_before_gb": preflight.disk_before_gb if preflight else None,
        "preflight_disk_after_gb": preflight.disk_after_gb if preflight else None,
        "preflight_backups_purged": preflight.backups_purged_count if preflight else 0,
        "preflight_disk_ok": preflight.disk_ok if preflight else None,
        "preflight_supervisor_status": (
            preflight.supervisor_status if preflight else None
        ),
        "preflight_problems": preflight.problems if preflight else [],
        "disk_exhaustion_risk": (preflight is not None and not preflight.disk_ok),
    }

    log.info(
        "update_hitl_card_sent",
        component=update.component,
        version=update.latest_version,
        risk=risk.name,
        notification_id=nid,
    )
    return await gate.queue_for_approval(subject, body, payload, notifier, risk)


async def run_update_check(
    ha_rest_client: Optional[HARestClientProtocol] = None,
    ssh_client: Optional[SSHClientProtocol] = None,
    gate: Optional["AutonomyGate | FakeAutonomyGate"] = None,
    notifier: Optional["NotifierProtocol"] = None,
    knowledge_store: Optional[Any] = None,
) -> list[UpdateStatus]:
    """One-shot: print update status table and submit agentic analysis WorkItems."""
    if not ha_rest_client and not HA_API_TOKEN:
        log.error(
            "update_check_no_token",
            detail="Set home_assistant.api_token in config.yaml to use update-check.",
        )
        print(
            "Error: HA_API_TOKEN is not set. "
            "Add api_token under home_assistant in config.yaml."
        )
        return []

    rest: HARestClientProtocol = ha_rest_client or HARestClient(
        HA_HOST, HA_API_PORT, HA_API_TOKEN
    )

    try:
        updates = await get_update_status(rest)
    except Exception as exc:
        log.error("update_check_failed", error=str(exc))
        print(f"Error fetching update status: {exc}")
        return []

    print(_format_update_table(updates))

    available = [u for u in updates if u.update_available]
    if available:
        print(f"\n{len(available)} update(s) available.")
        for u in available:
            if u.release_url:
                print(f"  {u.component}: {u.release_url}")

    from utils.hitl.notify import get_notifier

    _notifier = notifier or get_notifier(NOTIFIER, NOTIFY_URL, NOTIFY_WATCH_DIR)

    for update in available:
        await _run_update_analysis(
            update,
            ssh_client=ssh_client,
            notifier=_notifier,
            knowledge_store=knowledge_store,
            ha_rest_client=rest,
        )

    return updates


def classify_update_type(
    component: str,
    entity_id: str,
    profile: Optional["HAEnvironmentProfile"] = None,
) -> str:
    """Return the update type used in the session signature ``update:<type>:<slug>``.

    A component that matches a HACS repository slug or integration domain in the
    profile is ``hacs_integration`` so ``seed_update_hacs.md`` attaches (#945).
    """
    if component in ("core", "os", "supervisor"):
        return component
    if component.lower() == "hacs":
        return "hacs"
    if "firmware" in entity_id.lower():
        return "device"
    if profile is not None:
        hacs_names = {
            n.lower().replace("-", "_")
            for n in [
                *(profile.hacs_integrations or []),
                *(profile.hacs_unloaded_domains or []),
                *(v[1] for v in (profile.hacs_repo_map or {}).values() if v),
            ]
            if n
        }
        if component.lower().replace("-", "_") in hacs_names:
            return "hacs_integration"
    return "addon"


async def _resolve_addon_slug(
    component: str,
    ssh_client: Any,
    entity_picture: Optional[str] = None,
) -> Optional[str]:
    """Return the Supervisor slug for an add-on whose entity component is *component*.

    First tries to extract the slug directly from the update entity's
    ``entity_picture`` URL (``/api/hassio/addons/<slug>/icon``), which HA always
    sets and requires no SSH query.  Falls back to querying
    ``ha apps list --raw-json`` and matching by:

    - slug == component (exact)
    - slug.endswith("_" + component) (prefix, e.g. core_matter_server → matter_server)
    - url ending in "/<component>"

    Returns None on no match or SSH error.
    """
    if entity_picture:
        m = _HASSIO_ADDON_ICON_RE.match(entity_picture)
        if m:
            return m.group(1)
    try:
        _, stdout, _ = await ssh_client.run("ha apps list --raw-json", check=False)
        data = json.loads(stdout)
        addons = (
            data.get("data", {}).get("addons", []) if isinstance(data, dict) else []
        )
    except Exception:
        return None
    for app in addons:
        slug = str(app.get("slug") or "")
        if not slug:
            continue
        if slug == component:
            return slug
        if slug.endswith("_" + component):
            return slug
        url = str(app.get("url") or "")
        if url and url.rstrip("/").endswith("/" + component):
            return slug
    return None


# Per-BC sessions share the update entity as subject_key, so earlier analyses of
# the same pending update would be injected as "Previous investigations" and
# anchor the verdict to a stale conclusion (#1209).  Screening batches write
# rows under the same key with no conclusion, which is noise (#1211).
_BC_EXCLUDED_PRIOR_SESSION_TYPES = (
    "update_analysis",
    "bc_assessment",
    "change_screening",
)

_SCREENING_SECTION_RE = re.compile(
    r"(?=^### (?:Changes|Patch changes): )", re.MULTILINE
)


def _split_batch_at_sections(text: str) -> list[str]:
    """Split a screening batch at section boundaries for a split-and-retry.

    Splits at ``### Changes:`` / ``### Patch changes:`` headers and returns
    up to two halves of roughly equal size.  Returns [text] when there is only
    one section or the text is empty.
    """
    sections = [s for s in _SCREENING_SECTION_RE.split(text) if s.strip()]
    if len(sections) <= 1:
        return [text]
    mid = max(1, len(sections) // 2)
    first = "\n\n".join(s.rstrip() for s in sections[:mid])
    second = "\n\n".join(s.rstrip() for s in sections[mid:])
    return [first, second]


def _bc_session_outcome(
    loop_outcome: str, bc_name: str, assessments: dict[str, dict]
) -> str:
    """Return the outcome of one BC assessment session.

    AgentLoop reports "success" whenever the terminal tool was called, even when
    finish_bc_assessment rejected the call (missing/invalid verdict).  A session
    that stored no verdict is "no_verdict", so the caller retries and then
    records the BC as not_assessed instead of treating it as judged.
    """
    if loop_outcome == "success" and bc_name not in assessments:
        return "no_verdict"
    return loop_outcome


async def _run_pueo_impact_sessions(
    executor: Any,
    dep_hits: dict[str, list],
    manifest: dict[str, list[dict]],
    signature_type: str,
    subject_key: str,
    knowledge_store: Optional[Any] = None,
) -> None:
    """Run one one-shot ``finish_pueo_impact`` session per dependency term (#1235).

    Shared by the Core release report and add-ons Pueo depends on (#1426).
    *dep_hits* maps each term to its ``PueoDependencyHit`` list; *manifest* is the
    section-shaped dependency manifest the hits came from.  Terms already in
    ``executor._pueo_verdicts`` (carried over) are skipped; a term whose session
    does not finish gets a ``dev_check`` "assessment did not complete" verdict.
    """
    from utils.agent.agent_loop import AgentLoop
    from utils.agent.tool_registry import build_pueo_impact_registry
    from utils.agent.work_queue import get_work_queue_or_none
    from utils.core.prompts import load_agent_prompt
    from utils.knowledge.runbook_signature import sig_update as _sig_update_pueo
    from utils.llm.llm_factory import make_llm_client

    # Build a {term: [(section, entry), ...]} index for context rendering.
    from utils.ha.pueo_dependencies import (
        dependency_term_index as _dep_term_idx,
    )

    _term_index = _dep_term_idx(manifest)

    for _dep_term, _dep_hit_list in dep_hits.items():
        if _dep_term in executor._pueo_verdicts:  # type: ignore[attr-defined]
            continue
        _pueo_wq = get_work_queue_or_none()
        if _pueo_wq is not None:
            _pueo_wq.set_running_detail(f"assessing pueo impact: {_dep_term}")

        executor._current_pueo_dependency = _dep_term  # type: ignore[attr-defined]
        executor._current_pueo_snippets = [h.snippet for h in _dep_hit_list]  # type: ignore[attr-defined]
        executor._pueo_rejection_note = ""  # type: ignore[attr-defined]

        # Render manifest entries for this term.
        _manifest_lines: list[str] = []
        for _section, _entry in _term_index.get(_dep_term, []):
            _key = str(
                _entry.get("cmd")
                or _entry.get("path")
                or _entry.get("domain")
                or _entry.get("pattern", "")
            )
            _note = f" — {_entry['note']}" if _entry.get("note") else ""
            _manifest_lines.append(f"  - [{_section}] {_key}{_note}")
        _manifest_block = (
            "\n".join(_manifest_lines)
            if _manifest_lines
            else "  (no manifest entries found)"
        )

        # Render snippets.
        _snippet_block = "\n\n".join(f"[{h.source}] {h.snippet}" for h in _dep_hit_list)

        _pueo_context = (
            f"Pueo-dependency impact assessment for: **{_dep_term}**\n\n"
            f"## Manifest entries Pueo uses for this term\n\n"
            f"{_manifest_block}\n\n"
            f"## Release-note snippets mentioning '{_dep_term}'\n\n"
            f"{_snippet_block}"
        )

        _pueo_outcome = "failed"
        _pueo_num_predict = 500
        for _attempt in range(2):
            _pueo_t0 = time.monotonic()
            try:
                _pueo_prompt = load_agent_prompt("pueo_impact", "finish_pueo_impact")
                _pueo_llm = make_llm_client()  # pragma: no cover
                _pueo_loop = AgentLoop(
                    llm_client=_pueo_llm,
                    tool_executor=executor,
                    tool_registry=build_pueo_impact_registry(),
                    system_prompt=_pueo_prompt,
                    terminal_tool_name="finish_pueo_impact",
                    trigger="update_poll",
                    activity_type="pueo_impact",
                    db_path=DB_PATH,
                    knowledge_store=knowledge_store,
                    capture_llm=True,
                    max_tool_calls=1,
                    distill=False,
                    think=False,
                    limit_review=False,
                    num_predict=_pueo_num_predict,
                    knowledge_scope="runbook_only",
                )
                _retry_note = executor._pueo_rejection_note  # type: ignore[attr-defined]
                _pueo_result = await _pueo_loop.run(
                    _pueo_context + (f"\n\nNote: {_retry_note}" if _retry_note else ""),
                    signature=_sig_update_pueo(
                        signature_type,
                        _dep_term,
                    ),
                    subject_key=subject_key,
                )
                _pueo_elapsed = round(time.monotonic() - _pueo_t0, 1)
                _pueo_outcome = (
                    "success"
                    if _dep_term in executor._pueo_verdicts  # type: ignore[attr-defined]
                    else _pueo_result.outcome
                )
                log.info(
                    "pueo_impact_done",
                    dependency=_dep_term,
                    elapsed=_pueo_elapsed,
                    outcome=_pueo_outcome,
                    attempt=_attempt + 1,
                )
                if _pueo_outcome == "success":
                    break
                if _attempt == 0:
                    log.warning(
                        "pueo_impact_incomplete_retrying",
                        dependency=_dep_term,
                        outcome=_pueo_outcome,
                    )
                    # Truncation: double num_predict for the retry.
                    if _pueo_result.stuck_reason == "output_truncated":
                        _pueo_num_predict = _pueo_num_predict * 2
            except Exception as _pe:
                _pueo_elapsed = round(time.monotonic() - _pueo_t0, 1)
                log.warning(
                    "pueo_impact_failed",
                    dependency=_dep_term,
                    attempt=_attempt + 1,
                    error=str(_pe),
                )
        if _pueo_outcome != "success":
            # Fall back to dev_check so the dependency appears in verdicts.
            executor._pueo_verdicts[_dep_term] = {  # type: ignore[attr-defined]
                "dependency": _dep_term,
                "verdict": "dev_check",
                "quote": "",
                "reason": "assessment did not complete",
            }
            log.warning(
                "pueo_impact_incomplete",
                dependency=_dep_term,
                outcome=_pueo_outcome,
            )


async def _run_addon_pueo_impact(
    executor: Any,
    update: UpdateStatus,
    slug: str,
    knowledge_store: Optional[Any] = None,
) -> None:
    """Pueo-impact pass for an add-on Pueo itself depends on (#1426).

    No-op unless *slug* matches ``PUEO_ADDON_DEPENDENCIES``.  Fetches the add-on's
    release notes the same way the analysis tool does (range-sliced changelog plus
    upstream releases), scans them for the add-on manifest's terms and runs one
    ``finish_pueo_impact`` session per term with hits.  The verdicts stay on the
    executor, so ``finish_update_analysis`` applies them as for Core.
    """
    from utils.ha.pueo_dependencies import addon_dependency_for
    from utils.knowledge.ha_release_report import find_pueo_dependency_hits

    dep = addon_dependency_for(slug)
    if dep is None:
        return
    name, entry = dep
    executor.clear_pueo_impact_state()
    try:
        notes = await executor._get_update_release_notes(update.latest_version)
    except Exception as exc:
        log.warning("addon_pueo_impact_notes_failed", addon=name, error=str(exc))
        return
    if not notes.success or not notes.output:
        log.info("addon_pueo_impact_no_notes", addon=name, error=notes.error)
        return
    hits = find_pueo_dependency_hits(
        [("release_notes", notes.output)], entry["manifest"]
    )
    log.info(
        "addon_pueo_impact_scan",
        addon=name,
        version=update.latest_version,
        hits=len(hits),
        dependencies=sorted({h.dependency for h in hits}),
    )
    if not hits:
        return
    dep_hits: dict[str, list] = {}
    for hit in hits:
        dep_hits.setdefault(hit.dependency, []).append(hit)
    await _run_pueo_impact_sessions(
        executor,
        dep_hits,
        entry["manifest"],
        "addon_pueo",
        update.entity_id,
        knowledge_store,
    )


async def _run_update_analysis(
    update: UpdateStatus,
    ssh_client: Optional[SSHClientProtocol] = None,
    notifier: Optional["NotifierProtocol"] = None,
    knowledge_store: Optional[Any] = None,
    ha_profile: Optional["HAEnvironmentProfile"] = None,
    ha_rest_client: Optional[HARestClientProtocol] = None,
) -> bool:
    """Run a single AgentLoop to analyse an update and create the HITL card via the terminal tool.

    Returns True when the analysis was accepted by the work queue (or when the work queue is
    absent), False when it was deduplicated (another analysis for this entity is already queued
    or running).  The caller should write the "update_available" timeline entry and log event
    only on True so that dedup drops do not produce duplicate entries.
    """
    from utils.agent.agent_loop import AgentLoop
    from utils.agent.supervisor import (
        decrement_active_agent,
        increment_active_agent,
        make_activity_timeline_callback,
    )
    from utils.agent.tool_executor import ToolExecutor
    from utils.agent.tool_registry import build_update_analysis_registry
    from utils.agent.work_queue import (
        PRIORITY_NORMAL,
        WorkItem,
        get_work_queue_or_none,
    )
    from utils.core.prompts import load_agent_prompt
    from utils.llm.llm_factory import make_llm_client
    from utils.hitl.notify import get_notifier

    terminal_tool = "finish_update_analysis"
    _notifier = notifier or get_notifier(NOTIFIER, NOTIFY_URL, NOTIFY_WATCH_DIR)

    async def _coro() -> None:
        from utils.ha.ssh_client import AsyncSSHClient
        from utils.agent.autonomy import AutonomyGate

        gate = AutonomyGate(AUTONOMY_LEVEL)
        _ssh = ssh_client or AsyncSSHClient(HA_HOST, HA_USER, SSH_KEY_PATH)
        executor = ToolExecutor(
            ha_ssh_client=_ssh,  # type: ignore[arg-type]
            gate=gate,  # type: ignore[arg-type]
            notifier=_notifier,
            ha_rest_client=ha_rest_client,
            knowledge_store=knowledge_store,
            db_path=DB_PATH,
        )
        executor.set_update_status(update)

        # Inject security alert badge when a repair-poll alert triggered this analysis.
        if update.component.lower() in ("core", "homeassistant"):
            try:
                with sqlite3.connect(DB_PATH) as _conn_sa:
                    _row_sa = _conn_sa.execute(
                        "SELECT value FROM user_prefs WHERE key = ?",
                        ("security_alert:core_update",),
                    ).fetchone()
                    if _row_sa:
                        _alert = json.loads(_row_sa[0])
                        _req_v = _alert.get("required_version", "")
                        if _req_v:
                            from utils.ha.alert_version import version_tuple as _avt

                            try:
                                if _avt(update.latest_version) >= _avt(_req_v):
                                    executor.set_security_alert(_alert)
                            except Exception:  # nosec B110
                                pass
            except Exception:  # nosec B110
                pass

        # Inject a WS client so the executor can call update/release_notes directly.
        _ws_client = None
        if HA_API_TOKEN:
            from utils.ha.ha_ws_client import HAWebSocketClient

            _ws_client = HAWebSocketClient(  # pragma: no cover
                HA_HOST, HA_API_PORT, HA_API_TOKEN
            )
            executor.set_ws_client(_ws_client)  # pragma: no cover

        # Profile fallback: use the persisted profile when none is passed in
        from utils.ha.ha_environment import load_environment_profile

        _profile = ha_profile or load_environment_profile(DB_PATH)
        if _profile is not None:
            executor.set_ha_profile(_profile)

        system_prompt = load_agent_prompt("update", terminal_tool)
        from utils.ha.context_sanitizer import sanitize_update_context
        from utils.ha.device_summarizer import device_context_summary

        _update_type_early = classify_update_type(
            update.component, update.entity_id, _profile
        )
        initial_context = (
            f"Available update: {update.component} "
            f"{update.installed_version} → {update.latest_version}"
        )
        # Expose the resolved Supervisor slug for add-on updates so the agent can
        # use it in `ha apps info <slug>` without guessing.  update.component is the
        # HA entity component name (e.g. "matter_server"), which may differ from the
        # actual slug (e.g. "core_matter_server"); resolve via `ha apps list --raw-json`.
        _resolved_slug: Optional[str] = None
        if _update_type_early == "addon":
            _resolved_slug = await _resolve_addon_slug(
                update.component,
                _ssh,
                entity_picture=getattr(update, "entity_picture", None),
            )
            if _resolved_slug:
                initial_context += f"\nSupervisor slug: {_resolved_slug}"
                if getattr(update, "changelog_url", None) is None:
                    update.changelog_url = await _addon_changelog_url_for_slug(
                        _resolved_slug, _ssh, update.latest_version
                    )
                if _resolved_slug in _SSH_TRANSPORT_SLUGS:
                    initial_context += (
                        "\nNote: This add-on provides Pueo's SSH transport to HA. "
                        "Pueo will lose SSH connectivity while the add-on restarts — "
                        "this is expected and not a failure."
                    )
        if update.release_url:
            initial_context += f"\nRelease URL: {update.release_url}"
        if update.release_summary:
            initial_context += f"\nSummary: {update.release_summary}"

        env_summary = device_context_summary(_profile)
        if env_summary:
            initial_context += f"\n\n{env_summary}"

        # Inform the agent when a HACS integration has no config entry so it can
        # set safe_to_update=True without requiring a backup (zero runtime impact).
        if _profile is not None and update.component in (
            _profile.hacs_unloaded_domains or []
        ):
            initial_context += (
                f"\nNote: {update.component} is downloaded via HACS but has no "
                "config entry — updating has no runtime effect until set up."
            )

        # Best-effort: trigger and read upgrade-advisor sensor (brianegge/ha-upgrade-advisor)
        _rest = ha_rest_client
        if _rest is not None:
            try:
                from utils.ha.upgrade_advisor import (
                    read_advisor_report,
                    request_advisor_analysis,
                )

                # Trigger analysis when the integration is installed, so the report
                # is fresh for this exact version.  Add-ons are skipped inside
                # request_advisor_analysis because upstream does not support them.
                _trigger_time: Optional[float] = None
                if _profile is not None and _profile.upgrade_advisor_installed:
                    _trigger_time = time.time()
                    await request_advisor_analysis(
                        _rest,
                        update.latest_version,
                        update.component,
                        ws_client=_ws_client,
                    )

                advisor = await read_advisor_report(
                    _rest,
                    update.latest_version,
                    ws_client=_ws_client,
                    component_type=update.component,
                    trigger_time=_trigger_time,
                )
                if advisor is not None:
                    lines = [
                        "Third-party upgrade-advisor report"
                        " (unverified — treat as advisory only):",
                        f"  Risk: {advisor.risk}",
                        f"  Breaking changes: {advisor.breaking_change_count}",
                    ]
                    if advisor.report:
                        lines.append(f"  Report:\n{advisor.report}")
                    initial_context = "\n".join(lines) + "\n\n" + initial_context
            except Exception:  # nosec B110
                pass

        initial_context = sanitize_update_context(initial_context)

        # ── OS: inject board + kernel context deterministically (S5) ──────────
        # For OS updates only: fetch board identifier and kernel version so the
        # agent (and os_release_applicability) can reason about board-specific
        # release notes without asking the user what hardware they have.
        _os_board_ctx: Optional[dict] = None
        if _update_type_early == "os":
            try:
                from utils.ha.os_applicability import fetch_os_board_context

                _os_board_ctx = await fetch_os_board_context(_ssh)
                if _os_board_ctx:
                    executor.set_os_board_context(_os_board_ctx)
                    _board = _os_board_ctx.get("board", "")
                    _kernel = _os_board_ctx.get("kernel", "")
                    _board_line = f"Board: {_board}" if _board else ""
                    if _kernel:
                        _board_line += (
                            f" · kernel {_kernel}"
                            if _board_line
                            else f"Kernel: {_kernel}"
                        )
                    if _board_line:
                        initial_context += f"\n{_board_line}"
            except Exception:  # nosec B110
                pass

        # ── Non-Core: scan available notes text for Pueo dependency hits (S4) ──
        # For Supervisor/OS/add-on updates the full notes are fetched during the
        # agent session; we scan what's available upfront (release_summary) so the
        # agent has early context and can still call get_pueo_command_catalog.
        if _update_type_early != "core" and update.release_summary:
            try:
                from utils.knowledge.ha_release_report import find_pueo_dependency_hits
                from utils.ha.pueo_dependencies import PUEO_HA_DEPENDENCIES

                _nc_hits = find_pueo_dependency_hits(
                    [("summary", update.release_summary)], PUEO_HA_DEPENDENCIES
                )
                if _nc_hits:
                    _hit_lines = [
                        f"  [{h.dependency}] {h.snippet}" for h in _nc_hits[:6]
                    ]
                    initial_context += (
                        "\n\nPotential Pueo dependency mentions in release summary:\n"
                        + "\n".join(_hit_lines)
                        + "\nCompare against get_pueo_command_catalog entries."
                    )
            except Exception:  # nosec B110
                pass

        # ── Add-ons Pueo depends on: Pueo-impact sessions (#1426) ────────────
        if _update_type_early == "addon":
            await _run_addon_pueo_impact(
                executor,
                update,
                _resolved_slug or update.component,
                knowledge_store,
            )

        # ── Core: build report + run screening batches (S3) ──────────────
        # For Core updates only: build the structured release report (step 1),
        # then run sequential LLM screening batches (step 2) inside this same
        # WorkItem so the no-concurrent-LLM rule is satisfied.  The main loop
        # (step 3) then calls get_update_release_notes which returns a compact
        # digest from the report instead of re-fetching the blog.
        _rpt = None  # set by the Core path; used for slim-path digest injection below
        _is_core_update = _update_type_early == "core"
        if _is_core_update and _profile is not None and HA_API_TOKEN:
            from utils.knowledge.ha_release_report import (
                CoreReleaseReport as _CRR,
                batch_domains as _batch_domains,
                batch_hash as _batch_hash,
                build_core_release_report,
                carry_over_bc_verdicts,
                carry_over_screening,
                coerce_screening_items,
                load_stored_core_report,
                load_stored_core_report_any_patch,
                make_screening_batches,
            )
            from utils.agent.tool_registry import build_change_screening_registry
            from utils.knowledge.runbook_signature import sig_update as _sig_update
            from paths import get_dirs as _get_dirs
            import config as _cfg

            _installed = list(
                _profile.loaded_components or _profile.installed_integrations or []
            )
            _report_path = (
                _get_dirs().state_dir
                / "update_reports"
                / f"core_{update.latest_version}.json"
            )

            # Read the stored report first: the build below overwrites it (#1221).
            # Exact-version match first; fall back to same-month same-installed-version
            # report so that a patch bump (e.g. .1 → .2) reuses screening + BC verdicts
            # from the previous patch and only screens the new sections.
            _prev_rpt = load_stored_core_report(
                _report_path, update.latest_version, update.installed_version or ""
            ) or load_stored_core_report_any_patch(
                _get_dirs().state_dir / "update_reports",
                update.latest_version,
                update.installed_version or "",
            )

            # Step 1: build report (deterministic)
            try:
                _rpt = await build_core_release_report(
                    update.latest_version,
                    _installed,
                    ws_client=_ws_client,
                    cache_dir=_cfg.HA_UPDATE_RELEASE_NOTES_CACHE_DIR,
                    state_dir=_get_dirs().state_dir,
                    installed_version=update.installed_version or "",
                )
                log.info(
                    "core_release_report_built",
                    version=update.latest_version,
                    completeness=_rpt.completeness,
                    bc_installed=len(_rpt.bc_installed),
                    bc_general=len(_rpt.bc_general),
                    changelog_domains=len(_rpt.changes_by_domain),
                )
            except Exception as _rpt_exc:
                log.warning(
                    "core_release_report_failed",
                    version=update.latest_version,
                    error=str(_rpt_exc),
                )
                _rpt = None  # type: ignore[assignment]

            # Step 2: screening batches (LLM, sequential, same WorkItem)
            if _rpt is not None:
                executor.clear_screening_state()
                # Per-batch reuse: batches already in prev report are skipped;
                # carry_over_screening returns True only when ALL batches are covered.
                _screening_reused = _prev_rpt is not None and carry_over_screening(
                    _prev_rpt, _rpt
                )
                if _screening_reused:
                    log.info(
                        "screening_reusing_stored_results",
                        flags=len(_rpt.screening_flags),
                        highlights=len(_rpt.screening_highlights),
                    )
                _batches = [] if _screening_reused else make_screening_batches(_rpt)
                _all_complete = True
                _batches_total = 0
                _batches_done = 0
                # Snapshot executor result counts before each batch to compute delta.
                _prev_flags_len = 0
                _prev_hls_len = 0

                async def _run_one_screening_sub_batch(
                    sub_text: str,
                    label: str,
                ) -> tuple[str, str]:
                    """Run one AgentLoop for *sub_text*; return (outcome, stuck_reason)."""
                    _sp = load_agent_prompt(
                        "change_screening", "finish_change_screening"
                    )
                    _sl = make_llm_client()  # pragma: no cover
                    _sl_loop = AgentLoop(
                        llm_client=_sl,
                        tool_executor=executor,
                        tool_registry=build_change_screening_registry(),
                        system_prompt=_sp,
                        terminal_tool_name="finish_change_screening",
                        trigger="update_poll",
                        activity_type="change_screening",
                        db_path=DB_PATH,
                        knowledge_store=knowledge_store,
                        capture_llm=True,
                        max_tool_calls=3,
                        distill=False,
                        think=False,
                        limit_review=False,
                        num_predict=1000,
                        seed=0,
                        suppress_timeline=True,
                    )
                    _sr = await _sl_loop.run(
                        label + f":\n\n{sub_text}",
                        signature=_sig_update("core_screen", update.component),
                        subject_key=update.entity_id,
                    )
                    return _sr.outcome, _sr.stuck_reason

                for _batch_idx, _batch_text in enumerate(_batches):
                    if not _batch_text.strip():
                        continue
                    _bh = _batch_hash(_batch_text)
                    if _bh in _rpt.screening_batch_results:
                        # Already carried from prev report; inject results into executor
                        # so get_screening_results() totals are correct.
                        _stored = _rpt.screening_batch_results[_bh]
                        for _sf in _stored.get("flags", []):
                            executor._finish_change_screening(
                                [_sf], [], batch_complete=True
                            )
                        for _sh in _stored.get("highlights", []):
                            executor._finish_change_screening(
                                [], [_sh], batch_complete=True
                            )
                        log.info(
                            "screening_batch_reused",
                            batch=_batch_idx + 1,
                            total=len(_batches),
                        )
                        _batches_total += 1
                        _batches_done += 1
                        _prev_flags_len, _prev_hls_len = len(
                            executor.get_screening_results()[0]
                        ), len(executor.get_screening_results()[1])
                        continue
                    _batches_total += 1
                    _screen_wq = get_work_queue_or_none()
                    if _screen_wq is not None:
                        _screen_wq.set_running_detail(
                            f"screening batch {_batch_idx + 1} of {len(_batches)}"
                        )
                    log.info(
                        "screening_batch_started",
                        batch=_batch_idx + 1,
                        total=len(_batches),
                    )
                    _batch_label = (
                        f"HA Core {update.latest_version} — batch"
                        f" {_batch_idx + 1} of {len(_batches)}"
                    )
                    _batch_outcome = "failed"
                    _batch_stuck = ""
                    _screen_t0 = time.monotonic()
                    for _attempt in range(2):
                        _screen_t0 = time.monotonic()
                        try:
                            _batch_outcome, _batch_stuck = (
                                await _run_one_screening_sub_batch(
                                    _batch_text, _batch_label
                                )
                            )
                            _screen_elapsed = round(time.monotonic() - _screen_t0, 1)
                            log.info(
                                "screening_batch_done",
                                batch=_batch_idx + 1,
                                total=len(_batches),
                                elapsed=_screen_elapsed,
                                outcome=_batch_outcome,
                                attempt=_attempt + 1,
                            )
                            if _batch_outcome == "success":
                                break
                            # Truncation: the model ran out of num_predict — a
                            # retry of the identical batch won't help.  Skip it
                            # and go straight to the split path.
                            if _batch_stuck == "output_truncated":
                                break
                            if _attempt == 0:
                                log.warning(
                                    "screening_batch_incomplete_retrying",
                                    batch=_batch_idx + 1,
                                    outcome=_batch_outcome,
                                )
                        except Exception as _se:
                            _screen_elapsed = round(time.monotonic() - _screen_t0, 1)
                            log.warning(
                                "screening_batch_failed",
                                batch=_batch_idx + 1,
                                attempt=_attempt + 1,
                                error=str(_se),
                            )
                            log.info(
                                "screening_batch_done",
                                batch=_batch_idx + 1,
                                total=len(_batches),
                                elapsed=_screen_elapsed,
                                outcome="failed",
                                attempt=_attempt + 1,
                            )

                    if _batch_outcome == "success":
                        _batches_done += 1
                        # Store delta flags/highlights for per-batch reuse.
                        _cur_flags, _cur_hls, _ = executor.get_screening_results()
                        _delta_flags = list(_cur_flags[_prev_flags_len:])
                        _delta_hls = list(_cur_hls[_prev_hls_len:])
                        _rpt.screening_batch_results[_bh] = {
                            "flags": _delta_flags,
                            "highlights": _delta_hls,
                        }
                        _prev_flags_len = len(_cur_flags)
                        _prev_hls_len = len(_cur_hls)
                    else:
                        # Split and retry halves (at most once each).
                        _sub_batches = _split_batch_at_sections(_batch_text)
                        if len(_sub_batches) > 1:
                            log.warning(
                                "screening_batch_splitting",
                                batch=_batch_idx + 1,
                                parts=len(_sub_batches),
                            )
                        _split_all_ok = True
                        for _si, _sub_text in enumerate(_sub_batches):
                            _sub_hash = _batch_hash(_sub_text)
                            _sub_outcome = "failed"
                            _sub_t0 = time.monotonic()
                            try:
                                _sub_outcome, _ = await _run_one_screening_sub_batch(
                                    _sub_text,
                                    f"{_batch_label} part {_si + 1}/{len(_sub_batches)}",
                                )
                            except Exception as _sub_exc:
                                log.warning(
                                    "screening_split_batch_failed",
                                    batch=_batch_idx + 1,
                                    part=_si + 1,
                                    error=str(_sub_exc),
                                )
                            _sub_elapsed = round(time.monotonic() - _sub_t0, 1)
                            log.info(
                                "screening_split_batch_done",
                                batch=_batch_idx + 1,
                                part=_si + 1,
                                elapsed=_sub_elapsed,
                                outcome=_sub_outcome,
                            )
                            if _sub_outcome == "success":
                                _cur_flags, _cur_hls, _ = (
                                    executor.get_screening_results()
                                )
                                _delta_flags = list(_cur_flags[_prev_flags_len:])
                                _delta_hls = list(_cur_hls[_prev_hls_len:])
                                _rpt.screening_batch_results[_sub_hash] = {
                                    "flags": _delta_flags,
                                    "highlights": _delta_hls,
                                }
                                _prev_flags_len = len(_cur_flags)
                                _prev_hls_len = len(_cur_hls)
                            else:
                                _split_all_ok = False
                                _unscreened = _batch_domains(_sub_text)
                                _rpt.screening_unscreened_domains.extend(
                                    d
                                    for d in _unscreened
                                    if d not in _rpt.screening_unscreened_domains
                                )
                        if _split_all_ok:
                            _batches_done += 1
                        else:
                            _all_complete = False
                            log.warning(
                                "screening_batch_incomplete",
                                batch=_batch_idx + 1,
                                outcome=_batch_outcome,
                                unscreened=_rpt.screening_unscreened_domains,
                            )

                # One summary timeline row for the whole screening pass.
                try:
                    from utils.core.timeline import write_timeline_event as _wtl

                    if _all_complete:
                        _tl_msg = f"Screening {_batches_done}/{_batches_total} batches"
                        _tl_level = "INFO"
                    else:
                        _tl_msg = (
                            f"Screening {_batches_done}/{_batches_total} batches, "
                            f"{len(_rpt.screening_unscreened_domains)} domains unscreened"
                        )
                        _tl_level = "WARN"
                    _wtl(
                        _tl_level,
                        "update_check",
                        _tl_msg,
                        {
                            "batches_done": _batches_done,
                            "batches_total": _batches_total,
                            "complete": _all_complete,
                        },
                    )
                except Exception:  # nosec B110
                    pass

                # Persist screening results to report
                _screen_dropped = 0
                if not _screening_reused:
                    _flags, _hls, _sc = executor.get_screening_results()
                    (
                        _rpt.screening_flags,
                        _rpt.screening_highlights,
                        _screen_dropped,
                    ) = coerce_screening_items(_rpt, _flags, _hls)
                    _rpt.screening_complete = _all_complete
                    _rpt.screening_batches_total = _batches_total
                    _rpt.screening_batches_done = _batches_done
                # completeness stays the deterministic notes status: a stuck screening
                # batch must not make the card claim the notes were missing (#1148).
                try:
                    _report_dir = _get_dirs().state_dir / "update_reports"
                    _report_dir.mkdir(parents=True, exist_ok=True)
                    (_report_dir / f"core_{update.latest_version}.json").write_text(
                        _rpt.model_dump_json(indent=2), encoding="utf-8"
                    )
                    log.info(
                        "core_release_report_screening_persisted",
                        version=update.latest_version,
                        flags=len(_rpt.screening_flags),
                        highlights=len(_rpt.screening_highlights),
                        dropped=_screen_dropped,
                        complete=_rpt.screening_complete,
                        reused=_screening_reused,
                    )
                except Exception as _persist_exc:
                    log.warning(
                        "core_release_report_persist_failed",
                        error=str(_persist_exc),
                    )

                # Step 3 (new): BC evidence builder — gather entity/dashboard facts per BC
                try:
                    from utils.ha.update_bc_evidence import (
                        build_bc_evidence as _build_bc_ev,
                    )

                    _bc_ev, _flag_ev = await _build_bc_ev(
                        _rpt,
                        ws_client=_ws_client,
                        rest_client=ha_rest_client,
                        ssh_client=_ssh,
                        config_yaml_top_keys=(
                            _profile.config_yaml_top_keys if _profile else []
                        ),
                    )
                    if _bc_ev or _flag_ev:
                        _rpt.bc_evidence = _bc_ev
                        _rpt.flag_evidence = _flag_ev
                        _ev_path = (
                            _get_dirs().state_dir
                            / "update_reports"
                            / f"core_{update.latest_version}.json"
                        )
                        _ev_path.write_text(
                            _rpt.model_dump_json(indent=2), encoding="utf-8"
                        )
                        log.info(
                            "core_bc_evidence_built",
                            version=update.latest_version,
                            bcs=len(_bc_ev),
                            flags=len(_flag_ev),
                        )
                except Exception as _ev_exc:
                    log.warning("core_bc_evidence_failed", error=str(_ev_exc))

                # Step 3b: related instance events — 30-day lookback per patch domain (#1308)
                try:
                    from utils.ha.update_bc_evidence import (
                        recent_instance_events_for_domains as _recent_ev,
                    )
                    import sqlite3 as _sqlite3

                    _patch_domains = list(_rpt.patch_changes_by_domain.keys())
                    if _patch_domains:

                        def _query_related(
                            domains: list = _patch_domains,
                        ) -> dict:
                            with _sqlite3.connect(DB_PATH) as _conn:
                                return _recent_ev(_conn, domains)

                        _related = await asyncio.to_thread(_query_related)
                        if _related:
                            _rpt.related_instance_events = _related
                            _ev_path2 = (
                                _get_dirs().state_dir
                                / "update_reports"
                                / f"core_{update.latest_version}.json"
                            )
                            if _ev_path2.exists():
                                try:
                                    _ev_path2.write_text(
                                        _rpt.model_dump_json(indent=2),
                                        encoding="utf-8",
                                    )
                                except Exception:  # nosec B110
                                    pass
                            log.info(
                                "core_related_instance_events_built",
                                version=update.latest_version,
                                domains_with_events=len(_related),
                            )
                except Exception as _rel_exc:
                    log.warning(
                        "core_related_instance_events_failed", error=str(_rel_exc)
                    )

            # Step 4 (new): per-BC assessment pass
            if _rpt is not None and (list(_rpt.bc_installed) + list(_rpt.bc_general)):
                from utils.agent.tool_registry import build_bc_assessment_registry
                from utils.knowledge.runbook_signature import (
                    sig_update as _sig_update_bc,
                )

                executor.clear_bc_assessment_state()
                _all_bcs = list(_rpt.bc_installed) + list(_rpt.bc_general)

                # Carry over stored verdicts whose BC text and evidence are unchanged,
                # and assess only the rest.  A retry or re-run then repeats no finished
                # session; deleting the report file forces a full pass (#1221).
                if _prev_rpt is not None:
                    for _v in carry_over_bc_verdicts(_prev_rpt, _rpt):
                        executor._bc_assessments[_v["bc"]] = _v  # type: ignore[attr-defined]
                if executor._bc_assessments:  # type: ignore[attr-defined]
                    log.info(
                        "bc_assessment_reusing_stored_verdicts",
                        count=len(executor._bc_assessments),  # type: ignore[attr-defined]
                        total=len(_all_bcs),
                    )
                for _bc_idx, _bc_entry in enumerate(_all_bcs):
                    if _bc_entry.name in executor._bc_assessments:  # type: ignore[attr-defined]
                        continue
                    _assess_wq = get_work_queue_or_none()
                    if _assess_wq is not None:
                        _assess_wq.set_running_detail(
                            f"assessing BC {_bc_idx + 1} of {len(_all_bcs)}"
                        )
                    executor._current_bc_name = _bc_entry.name  # type: ignore[attr-defined]
                    executor._current_bc_evidence = _rpt.bc_evidence.get(  # type: ignore[attr-defined]
                        _bc_entry.name
                    )
                    executor._bc_rejection_note = ""  # type: ignore[attr-defined]
                    _ev_block = ""
                    if _rpt.bc_evidence.get(_bc_entry.name):
                        from utils.knowledge.ha_release_report import (
                            _evidence_lines,
                        )

                        _ev_lines = _evidence_lines(_rpt.bc_evidence[_bc_entry.name])
                        if _ev_lines:
                            _ev_block = "\n\nEvidence:\n" + "\n".join(
                                f"- {l}" for l in _ev_lines
                            )
                    _is_installed_bc = _bc_entry in _rpt.bc_installed
                    _install_note = ""
                    if not _is_installed_bc and _profile and _profile.os_version:
                        _install_note = (
                            "\n\nInstall type: HAOS (Home Assistant Operating System)"
                        )
                    _bc_context = (
                        f"HA Core {update.latest_version} breaking change assessment:\n\n"
                        f"**{_bc_entry.name}**"
                        f"{' (installed integration)' if _is_installed_bc else ' (general)'}"
                        f"{_install_note}"
                        f"\n\n{_bc_entry.body or '(no body)'}"
                        f"{_ev_block}"
                    )
                    _assess_outcome = "failed"
                    _assess_num_predict = 500
                    for _attempt in range(2):
                        _assess_t0 = time.monotonic()
                        try:
                            _assess_prompt = load_agent_prompt(
                                "bc_assessment", "finish_bc_assessment"
                            )
                            _assess_llm = make_llm_client()  # pragma: no cover
                            _assess_loop = AgentLoop(
                                llm_client=_assess_llm,
                                tool_executor=executor,
                                tool_registry=build_bc_assessment_registry(),
                                system_prompt=_assess_prompt,
                                terminal_tool_name="finish_bc_assessment",
                                trigger="update_poll",
                                activity_type="bc_assessment",
                                db_path=DB_PATH,
                                knowledge_store=knowledge_store,
                                capture_llm=True,
                                max_tool_calls=1,
                                distill=False,
                                think=False,
                                limit_review=False,
                                num_predict=_assess_num_predict,
                                exclude_prior_session_types=list(
                                    _BC_EXCLUDED_PRIOR_SESSION_TYPES
                                ),
                            )
                            # A retry after an ungrounded action_needed is told why
                            # the first answer was rejected (#1223).
                            _retry_note = executor._bc_rejection_note  # type: ignore[attr-defined]
                            _assess_result = await _assess_loop.run(
                                _bc_context
                                + (f"\n\nNote: {_retry_note}" if _retry_note else ""),
                                signature=_sig_update_bc(
                                    "core_bc",
                                    (
                                        _bc_entry.domains[0]
                                        if _bc_entry.domains
                                        else "core"
                                    ),
                                ),
                                subject_key=update.entity_id,
                            )
                            _assess_elapsed = round(time.monotonic() - _assess_t0, 1)
                            _assess_outcome = _bc_session_outcome(
                                _assess_result.outcome,
                                _bc_entry.name,
                                executor._bc_assessments,  # type: ignore[attr-defined]
                            )
                            log.info(
                                "bc_assessment_done",
                                bc=_bc_entry.name,
                                elapsed=_assess_elapsed,
                                outcome=_assess_outcome,
                                attempt=_attempt + 1,
                            )
                            if _assess_outcome == "success":
                                break
                            if _attempt == 0:
                                log.warning(
                                    "bc_assessment_incomplete_retrying",
                                    bc=_bc_entry.name,
                                    outcome=_assess_outcome,
                                )
                                # Truncation: double num_predict for the retry.
                                if _assess_result.stuck_reason == "output_truncated":
                                    _assess_num_predict = _assess_num_predict * 2
                        except Exception as _ae:
                            _assess_elapsed = round(time.monotonic() - _assess_t0, 1)
                            log.warning(
                                "bc_assessment_failed",
                                bc=_bc_entry.name,
                                attempt=_attempt + 1,
                                error=str(_ae),
                            )
                    if _assess_outcome != "success":
                        # Mark gap: verdict will be unknown + card prefix
                        executor._bc_assessment_gap = True  # type: ignore[attr-defined]
                        # Store unknown fallback so BC appears in the verdict table
                        executor._bc_assessments[_bc_entry.name] = {  # type: ignore[attr-defined]
                            "bc": _bc_entry.name,
                            "verdict": "not_assessed",
                            "reason": (
                                "answered action_needed without evidence that"
                                " this install is affected"
                                if executor._bc_rejection_note  # type: ignore[attr-defined]
                                else "assessment did not complete"
                            ),
                        }
                        log.warning(
                            "bc_assessment_incomplete",
                            bc=_bc_entry.name,
                            outcome=_assess_outcome,
                        )

                # Persist verdicts to report JSON
                if executor._bc_assessments:  # type: ignore[attr-defined]
                    _rpt.bc_verdicts = list(
                        executor._bc_assessments.values()  # type: ignore[attr-defined]
                    )
                    try:
                        _report_dir = _get_dirs().state_dir / "update_reports"
                        _report_dir.mkdir(parents=True, exist_ok=True)
                        (_report_dir / f"core_{update.latest_version}.json").write_text(
                            _rpt.model_dump_json(indent=2), encoding="utf-8"
                        )
                        log.info(
                            "bc_assessment_verdicts_persisted",
                            version=update.latest_version,
                            count=len(executor._bc_assessments),  # type: ignore[attr-defined]
                        )
                    except Exception as _persist_exc:
                        log.warning(
                            "bc_assessment_persist_failed",
                            error=str(_persist_exc),
                        )

        # ── Step 4b: pueo_impact verdict sessions (#1235) ─────────────────────
        # One one-shot session per dependency term that has hits in the report.
        # Runs after BC assessment so both passes share the same WorkItem and the
        # no-concurrent-LLM rule is satisfied.
        if _rpt is not None and _rpt.pueo_dependency_hits:
            from utils.knowledge.ha_release_report import (
                carry_over_pueo_verdicts,
            )
            from utils.ha.pueo_dependencies import PUEO_HA_DEPENDENCIES

            executor.clear_pueo_impact_state()

            # Group hits by dependency term.
            _dep_hits: dict[str, list] = {}
            for _hit in _rpt.pueo_dependency_hits:
                _dep_hits.setdefault(_hit.dependency, []).append(_hit)

            # Carry over verdicts whose snippet set is unchanged.
            if _prev_rpt is not None:
                for _pv in carry_over_pueo_verdicts(_prev_rpt, _rpt):
                    executor._pueo_verdicts[_pv["dependency"]] = _pv  # type: ignore[attr-defined]
            if executor._pueo_verdicts:  # type: ignore[attr-defined]
                log.info(
                    "pueo_impact_reusing_stored_verdicts",
                    count=len(executor._pueo_verdicts),  # type: ignore[attr-defined]
                    total=len(_dep_hits),
                )

            await _run_pueo_impact_sessions(
                executor,
                _dep_hits,
                PUEO_HA_DEPENDENCIES,
                "core_pueo",
                update.entity_id,
                knowledge_store,
            )

            # Persist pueo_verdicts to report JSON.
            if executor._pueo_verdicts:  # type: ignore[attr-defined]
                _rpt.pueo_verdicts = list(
                    executor._pueo_verdicts.values()  # type: ignore[attr-defined]
                )
                try:
                    _report_dir = _get_dirs().state_dir / "update_reports"
                    _report_dir.mkdir(parents=True, exist_ok=True)
                    (_report_dir / f"core_{update.latest_version}.json").write_text(
                        _rpt.model_dump_json(indent=2), encoding="utf-8"
                    )
                    log.info(
                        "pueo_impact_verdicts_persisted",
                        version=update.latest_version,
                        count=len(executor._pueo_verdicts),  # type: ignore[attr-defined]
                    )
                except Exception as _pp_exc:
                    log.warning("pueo_impact_persist_failed", error=str(_pp_exc))

        # ── Slim path: when BC assessments ran, pre-inject the digest and use the
        # slim registry (no bc_verdicts in the tool schema) so the model writes only
        # summary/highlights.  Also exclude prior update_analysis sessions from
        # the Previous Investigations block to avoid anchoring to stale conclusions.
        _has_assessments = bool(getattr(executor, "_bc_assessments", None))
        from utils.agent.tool_registry import build_update_analysis_slim_registry

        if _has_assessments and _rpt is not None:
            from utils.knowledge.ha_release_report import format_core_release_digest

            _digest = format_core_release_digest(_rpt)
            if _digest:
                initial_context = (
                    initial_context
                    + "\n\n## Pre-computed BC assessment results\n\n"
                    + _digest
                )
                # The model has the notes and is not offered
                # get_update_release_notes, so record them as obtained (#1211) in a
                # way that survives the loop's executor reset (#1219).
                executor.preinject_core_release_report(_rpt)

        _analyse_wq = get_work_queue_or_none()
        if _analyse_wq is not None:
            _analyse_wq.set_running_detail("analysing")
        llm_client = make_llm_client()  # pragma: no cover
        loop = AgentLoop(
            llm_client=llm_client,
            tool_executor=executor,
            tool_registry=(
                build_update_analysis_slim_registry()
                if _has_assessments
                else build_update_analysis_registry()
            ),
            # The slim prompt never names get_update_release_notes (#1219).
            system_prompt=(
                load_agent_prompt("update_slim", terminal_tool)
                if _has_assessments
                else system_prompt
            ),
            terminal_tool_name=terminal_tool,
            trigger="update_poll",
            activity_type="update_analysis",
            db_path=DB_PATH,
            knowledge_store=knowledge_store,
            timeline_callback=make_activity_timeline_callback(
                "update_analysis",
                trigger=f"Update: {update.component} → {update.latest_version}",
            ),
            capture_llm=True,
            think=False,
            num_predict=1000,
            exclude_prior_session_types=(
                ["update_analysis"] if _has_assessments else []
            ),
        )
        _knowledge_query = (
            f"{update.component} "
            f"{update.installed_version} → {update.latest_version} "
            "update breaking changes"
        )
        from utils.knowledge.runbook_signature import sig_update

        _update_type = _update_type_early
        _result: "AgentLoopResult | None" = None
        increment_active_agent()
        try:
            _result = await loop.run(
                initial_context,
                knowledge_query=_knowledge_query,
                signature=sig_update(_update_type, update.component),
                subject_key=update.entity_id,
            )
        except Exception as _exc:
            # An unhandled exception from loop.run leaves no suppression or analyzed
            # key, so the next poll would immediately retry.  Write the same backoff
            # row that a stuck/failed outcome would produce to enforce a 30-minute
            # quiet period.
            import sqlite3 as _sqlite3
            from utils.hitl.hitl_tracker import mark_investigation_backoff

            _backoff_key = f"update_analysis_backoff:{update.entity_id}"
            try:
                with _sqlite3.connect(DB_PATH) as _conn:
                    mark_investigation_backoff(_conn, _backoff_key)
            except Exception:  # nosec B110
                pass
            log.error(
                "update_analysis_exception_backoff",
                component=update.component,
                error=str(_exc),
            )
            raise
        else:
            if _result.outcome != "success":
                import sqlite3 as _sqlite3
                from utils.hitl.hitl_tracker import mark_investigation_backoff

                _backoff_key = f"update_analysis_backoff:{update.entity_id}"
                with _sqlite3.connect(DB_PATH) as _conn:
                    mark_investigation_backoff(_conn, _backoff_key)
                log.warning(
                    "update_analysis_stuck_backoff",
                    outcome=_result.outcome,
                    component=update.component,
                )
            elif executor._pending_auto_apply:
                # Gate (tool_executor.py) already enforces the L4+high-confidence
                # requirement for core/OS/supervisor (ADR 035); trust it here.
                log.info(
                    "update_auto_apply_start",
                    component=update.component,
                    version=update.latest_version,
                )
                _entities_executing_update.add(update.entity_id)
                try:
                    _exec_result = await execute_update(update, _ssh, _notifier, gate)
                    from agents.ha_log_monitor import _update_mark_auto_applied
                    from utils.hitl.card_types import CARD_TYPE_UPDATE

                    suppression_key = f"update:{update.entity_id}"
                    await asyncio.to_thread(
                        _update_mark_auto_applied,
                        suppression_key,
                        CARD_TYPE_UPDATE,
                        f"Auto-applied: {update.component} {update.latest_version}",
                    )
                    # Verify the analysis session outcome only when the result is
                    # conclusive (installed = success; regression = failure).
                    # Install-mechanism failures (service_error, precondition,
                    # install_timeout) are not evidence the analysis was wrong.
                    try:
                        from agents.ha_agent_advanced import resolve_session_outcome

                        if _exec_result.stage == "installed":
                            _verif: Optional[str] = "success"
                        elif _exec_result.stage == "regression":
                            _verif = "failure"
                        else:
                            _verif = None
                        if _verif is not None:
                            await asyncio.to_thread(
                                resolve_session_outcome,
                                update.entity_id,
                                _verif,
                                "system",
                            )
                        if _verif == "success":
                            await _enqueue_distillation_for_subject(
                                update.entity_id, "success"
                            )
                    except Exception:  # nosec B110
                        pass
                except Exception as _exc:
                    log.error(
                        "update_auto_apply_failed",
                        component=update.component,
                        error=str(_exc),
                    )
                    try:
                        from agents.ha_agent_advanced import resolve_session_outcome

                        await asyncio.to_thread(
                            resolve_session_outcome,
                            update.entity_id,
                            "failure",
                            "system",
                        )
                    except Exception:  # nosec B110
                        pass
                    await _notifier.send(
                        subject=f"Auto-update failed: {update.component} {update.latest_version}",
                        body=f"Error: {_exc}",
                        payload={},
                    )
                finally:
                    _entities_executing_update.discard(update.entity_id)
        finally:
            decrement_active_agent()
            try:
                from utils.agent.supervisor import publish_activity_done

                publish_activity_done(
                    "update_analysis",
                    _result.outcome if _result is not None else "failed",
                )
            except Exception:  # nosec B110 — best-effort SSE
                pass

    async def _coro_with_backoff() -> None:
        # The Core pre-pass (report, screening, BC evidence, BC assessment) runs
        # before the main loop's own handler, so a failure there would otherwise
        # leave no backoff row and be retried on every poll.
        try:
            await _coro()
        except Exception as _exc:
            import sqlite3 as _sqlite3
            from utils.hitl.hitl_tracker import mark_investigation_backoff

            try:
                with _sqlite3.connect(DB_PATH) as _conn:
                    mark_investigation_backoff(
                        _conn, f"update_analysis_backoff:{update.entity_id}"
                    )
            except Exception:  # nosec B110
                pass
            log.error(
                "update_analysis_failed_backoff",
                component=update.component,
                exc_type=type(_exc).__name__,
                error=str(_exc),
            )
            raise

    _wq = get_work_queue_or_none()
    if _wq is not None:
        return await _wq.submit(
            WorkItem(
                priority=PRIORITY_NORMAL,
                activity_type="update_analysis",
                description=f"Update analysis: {update.component} → {update.latest_version}",
                dedup_key=f"update_analysis:{update.entity_id}",
                suppress_while_running=frozenset(),
                coro_factory=_coro_with_backoff,
            )
        )
    else:
        await _coro_with_backoff()
        return True


# ── Pueo Self-Check (item 37) ─────────────────────────────────────────────────

# NetAlertX add-on slug used in self-check smoke test.
_NETALERTX_SLUG = "db21ed7f_netalertx_fa"
# Disk buffer beyond the warn threshold needed to run the backup smoke test.
_BACKUP_SMOKE_DISK_BUFFER_GB = 2.0


@dataclass
class PueoSelfCheckResult:
    """Results of Pueo's post-Core-update self-check."""

    core_check_ok: bool
    core_info_ok: bool
    apps_list_ok: bool
    netalertx_info_ok: bool
    backup_smoke_ok: Optional[bool]  # None = skipped (disk constrained)
    command_risks: list[str] = field(default_factory=list)

    @property
    def all_commands_ok(self) -> bool:
        return (
            self.core_check_ok
            and self.core_info_ok
            and self.apps_list_ok
            and self.netalertx_info_ok
        )


async def run_pueo_self_check(
    ssh_client: SSHClientProtocol,
    version: str,
    disk_free_gb: Optional[float] = None,
) -> PueoSelfCheckResult:
    """Run CLI smoke tests after a Core update."""
    # ── CLI smoke tests ────────────────────────────────────────────────────────
    core_check_ok = False
    try:
        ec, _, _ = await ssh_client.run("ha core check", check=False)
        core_check_ok = ec == 0
    except Exception as exc:
        log.warning("self_check_core_check_failed", error=str(exc))

    core_info_ok = False
    try:
        ec, stdout, _ = await ssh_client.run("ha core info --raw-json", check=False)
        core_info_ok = ec == 0 and bool(stdout.strip())
    except Exception as exc:
        log.warning("self_check_core_info_failed", error=str(exc))

    apps_list_ok = False
    try:
        ec, _, _ = await ssh_client.run("ha apps list", check=False)
        apps_list_ok = ec == 0
    except Exception as exc:
        log.warning("self_check_apps_list_failed", error=str(exc))

    netalertx_info_ok = False
    try:
        ec, _, _ = await ssh_client.run(f"ha apps info {_NETALERTX_SLUG}", check=False)
        netalertx_info_ok = ec == 0
    except Exception as exc:
        log.warning("self_check_netalertx_info_failed", error=str(exc))

    # ── Optional backup smoke test ─────────────────────────────────────────────
    backup_smoke_ok: Optional[bool] = None
    disk_ok = (
        disk_free_gb is not None
        and disk_free_gb > HA_DISK_WARN_GB + _BACKUP_SMOKE_DISK_BUFFER_GB
    )
    if disk_ok:
        try:
            from .ha_agent_advanced import _extract_backup_slug

            _, bk_out, _ = await ssh_client.run(
                'ha backup new --name "pueo_selfcheck_DELETE_ME"', check=False
            )
            slug = _extract_backup_slug(bk_out.strip())
            if slug:
                await ssh_client.run(f"ha backup remove {slug}", check=False)
                backup_smoke_ok = True
            else:
                backup_smoke_ok = False
        except Exception as exc:
            log.warning("self_check_backup_smoke_failed", error=str(exc))
            backup_smoke_ok = False

    command_risks: list[str] = []

    result = PueoSelfCheckResult(
        core_check_ok=core_check_ok,
        core_info_ok=core_info_ok,
        apps_list_ok=apps_list_ok,
        netalertx_info_ok=netalertx_info_ok,
        backup_smoke_ok=backup_smoke_ok,
        command_risks=command_risks,
    )
    log.info(
        "self_check_complete",
        version=version,
        all_commands_ok=result.all_commands_ok,
        command_risks=len(command_risks),
    )
    return result


# ── Update Execution (item 36) ────────────────────────────────────────────────

_CORE_UPDATE_TIMEOUT = 480  # seconds
_OS_UPDATE_TIMEOUT = 480
_ADDON_UPDATE_TIMEOUT = 480  # matches Core/OS; Docker image pulls take 3-4 min
_POLL_INTERVAL_CORE = 15
_POLL_INTERVAL_OS = 15
_POLL_INTERVAL_ADDON = 10


_DISK_CHECK_EVERY_N_POLLS = 4  # check disk every ~60 s during a Core update poll


async def _poll_core_version(
    target_version: str,
    ssh_client: SSHClientProtocol,
    timeout_seconds: int = _CORE_UPDATE_TIMEOUT,
    interval: int = _POLL_INTERVAL_CORE,
    _sleep: Optional[Callable] = None,
    _get_disk: Optional[Callable] = None,
) -> bool:
    """Poll `ha core info` every ``interval`` seconds until version matches target or timeout."""
    from utils.disk.resource import get_resource_status

    sleep_fn = _sleep or asyncio.sleep
    get_disk_fn = _get_disk or get_resource_status
    elapsed = 0
    poll_count = 0
    while elapsed < timeout_seconds:
        try:
            _, stdout, _ = await ssh_client.run("ha core info --raw-json", check=False)
            data = json.loads(stdout)
            info = data.get("data", data)
            if not isinstance(info.get("version"), str):
                log.error("ha_core_info_schema_unexpected", keys=list(info.keys()))
            current = info.get("version", "")
            if current == target_version:
                return True
        except Exception as exc:
            log.warning("poll_core_version_error", error=str(exc))
        poll_count += 1
        if poll_count % _DISK_CHECK_EVERY_N_POLLS == 0:
            disk_status = get_disk_fn()
            if (
                disk_status is not None
                and disk_status.disk_free_gb < HA_DISK_CRITICAL_GB
            ):
                log.warning(
                    "core_update_disk_critical_during_poll",
                    disk_free_gb=round(disk_status.disk_free_gb, 2),
                    elapsed=elapsed,
                )
        await sleep_fn(interval)
        elapsed += interval
    return False


async def _poll_os_online(
    ha_host: str,
    ha_port: int,
    timeout_seconds: int = _OS_UPDATE_TIMEOUT,
    interval: int = _POLL_INTERVAL_OS,
    _sleep: Optional[Callable] = None,
    _connect: Optional[Callable] = None,
) -> bool:
    """Poll TCP connect to ha_host:ha_port until success or timeout."""
    sleep_fn = _sleep or asyncio.sleep
    connect_fn = _connect or asyncio.open_connection
    elapsed = 0
    while elapsed < timeout_seconds:
        try:
            reader, writer = await connect_fn(ha_host, ha_port)
            writer.close()
            await writer.wait_closed()
            return True
        except (
            Exception
        ):  # nosec B110 — intentional: any connection error means HA not yet up
            pass
        await sleep_fn(interval)
        elapsed += interval
    return False


async def _wait_for_ha_down(
    ha_host: str,
    ha_port: int,
    timeout_seconds: int = 60,
    _sleep: Optional[Callable] = None,
    _connect: Optional[Callable] = None,
) -> bool:
    """Poll TCP until connection is refused (HA has started shutting down)."""
    sleep_fn = _sleep or asyncio.sleep
    connect_fn = _connect or asyncio.open_connection
    deadline = asyncio.get_event_loop().time() + timeout_seconds
    while asyncio.get_event_loop().time() < deadline:
        try:
            reader, writer = await connect_fn(ha_host, ha_port)
            writer.close()
            await writer.wait_closed()
        except (ConnectionRefusedError, OSError):
            return True
        await sleep_fn(2)
    return False


async def _poll_ha_api_ready(
    ha_host: str,
    ha_port: int,
    token: str,
    timeout_seconds: int = 120,
    interval: int = 5,
    _sleep: Optional[Callable] = None,
    _get: Optional[Callable] = None,
) -> bool:
    """Poll GET /api/ until HA HTTP API returns 200 or 401 (API layer is up)."""
    sleep_fn = _sleep or asyncio.sleep
    url = f"http://{ha_host}:{ha_port}/api/"
    headers = {"Authorization": f"Bearer {token}"}
    elapsed = 0
    while elapsed < timeout_seconds:
        try:
            if _get is not None:
                status = await _get(url, headers)
            else:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.get(url, headers=headers)
                    status = resp.status_code
            if status in (200, 401):
                return True
        except Exception:  # nosec B110 — connection errors expected during boot
            pass
        await sleep_fn(interval)
        elapsed += interval
    return False


async def _poll_addon_version(
    slug: str,
    target_version: str,
    ssh_client: SSHClientProtocol,
    timeout_seconds: int = _ADDON_UPDATE_TIMEOUT,
    interval: int = _POLL_INTERVAL_ADDON,
    _sleep: Optional[Callable] = None,
) -> bool:
    """Poll `ha apps info <slug>` until version matches and state=started or timeout."""
    sleep_fn = _sleep or asyncio.sleep
    elapsed = 0
    while elapsed < timeout_seconds:
        try:
            _, stdout, _ = await ssh_client.run(
                f"ha apps info {slug} --raw-json", check=False
            )
            data = json.loads(stdout)
            info = data.get("data", data)
            version = info.get("version", "")
            state = info.get("state", "")
            if version == target_version and state == "started":
                return True
        except Exception as exc:
            log.warning("poll_addon_version_error", slug=slug, error=str(exc))
        await sleep_fn(interval)
        elapsed += interval
    return False


async def _poll_addon_update_via_rest(
    entity_id: str,
    ha_rest_client: HARestClientProtocol,
    timeout_seconds: int = _ADDON_UPDATE_TIMEOUT,
    interval: int = _POLL_INTERVAL_ADDON,
    _sleep: Optional[Callable] = None,
) -> bool:
    """Poll the HA REST update entity until state flips to 'off' (update applied)."""
    sleep_fn = _sleep or asyncio.sleep
    elapsed = 0
    while elapsed < timeout_seconds:
        try:
            entity = await ha_rest_client.get_state(entity_id)
            state = entity.get("state", "on")
            in_progress = bool(entity.get("attributes", {}).get("in_progress", False))
            if state == "off" and not in_progress:
                log.info("poll_addon_rest_success", entity_id=entity_id)
                return True
        except Exception as exc:
            log.warning("poll_addon_rest_error", entity_id=entity_id, error=str(exc))
        await sleep_fn(interval)
        elapsed += interval
    return False


async def _check_hacs_install_via_ws(
    ws_client: Optional[HAWebSocketClientProtocol],
    ssh_client: "SSHClientProtocol",
) -> bool:
    """Return True if repairs/list_issues shows a hacs or marketplace restart_required.

    HACS/Marketplace downloads leave a restart_required repair instead of
    flipping the update entity to "off". This is the reliable install-success
    signal when the REST poll times out.  Tries WS first; falls back to SSH
    ha resolution info if ws_client is not available.
    """
    if ws_client is not None:
        try:
            issues = await ws_client.get_repair_issues()
            return any(
                issue.get("domain") in {"hacs", "marketplace"}
                and "restart_required" in (issue.get("issue_id") or "")
                for issue in issues
            )
        except Exception as exc:
            log.warning("hacs_install_ws_check_failed", error=str(exc)[:200])
    # SSH fallback for callers without a ws_client.
    try:
        _, stdout, _ = await ssh_client.run(
            "ha resolution info --raw-json", check=False
        )
        data = json.loads(stdout.strip())
        issues = data.get("data", data).get("issues") or []
        return any(
            issue.get("domain") in {"hacs", "marketplace"}
            and "restart_required" in (issue.get("issue_id") or "")
            for issue in issues
        )
    except Exception as exc:
        log.warning("hacs_install_ssh_check_failed", error=str(exc))
        return False


async def _send_post_update_card(
    update: UpdateStatus,
    notifier: "NotifierProtocol",
    success: bool,
    config_check_output: str,
    log_triage_summary: str,
    notification_id: Optional[str] = None,
    self_check: Optional["PueoSelfCheckResult"] = None,
    advisor_regressions: Optional[list] = None,
    stage: str = "",
    error: str = "",
    disk_dip_gb: Optional[float] = None,
    link_check: Optional[Any] = None,
) -> None:
    """Send an informational result card after an update attempt.

    *link_check* is a ``NetAlertXLinkCheck`` from the post-update check of an
    add-on Pueo depends on (#1426).
    """
    nid = notification_id or str(uuid.uuid4())
    if update.component == "restart":
        subject = "HA Core restarted" if success else "Restart failed — check HA UI"
        outcome = "restarted" if success else "did not come back online"
    elif update.component == "reboot":
        subject = "HA host rebooted" if success else "Reboot failed — check HA UI"
        outcome = "rebooted" if success else "did not come back online"
    else:
        if success:
            outcome = "succeeded"
        elif stage == "service_error":
            outcome = "failed — service error"
        elif stage == "precondition":
            outcome = "blocked — precondition not met"
        elif stage == "regression":
            outcome = "installed but regression detected"
        else:
            outcome = "timed out — check HA UI"
        subject = f"Update {outcome}: {update.component} → {update.latest_version}"
        if link_check is not None and not link_check.ok:
            subject += " — Pueo's NetAlertX link broken"
    body_lines = [
        f"Component: {update.component}",
        f"Version: {update.installed_version} → {update.latest_version}",
        f"Outcome: {outcome}",
    ]
    if error:
        body_lines.append(f"HA error: {error[:300]}")
    if config_check_output:
        body_lines.append(f"Config check: {config_check_output[:200]}")
    if log_triage_summary:
        body_lines.append(f"Log triage: {log_triage_summary}")
    if self_check is not None:
        sc_status = "OK" if self_check.all_commands_ok else "DEGRADED"
        body_lines.append(f"Pueo self-check: {sc_status}")
        if self_check.command_risks:
            body_lines.append(
                f"Command risks: {'; '.join(self_check.command_risks[:3])}"
            )
    if advisor_regressions:
        body_lines.append(
            f"Upgrade advisor regressions ({len(advisor_regressions)}): "
            + "; ".join(advisor_regressions[:3])
        )
    if link_check is not None:
        body_lines.append(link_check.summary())
    if disk_dip_gb is not None:
        body_lines.append(
            f"Disk dipped to {disk_dip_gb:.1f} GB during the update"
            f" (Supervisor floor: {_SUPERVISOR_DISK_FLOOR_GB:.1f} GB)."
        )
    body = "\n".join(body_lines)
    payload: dict = {
        "notification_id": nid,
        "type": "update_result",
        "component": update.component,
        "installed_version": update.installed_version,
        "latest_version": update.latest_version,
        "success": success,
        "stage": stage or ("installed" if success else "install_timeout"),
        "config_check_output": config_check_output,
        "log_triage_summary": log_triage_summary,
    }
    if error:
        payload["ha_error"] = error
    if self_check is not None:
        payload["self_check"] = {
            "core_check_ok": self_check.core_check_ok,
            "core_info_ok": self_check.core_info_ok,
            "apps_list_ok": self_check.apps_list_ok,
            "netalertx_info_ok": self_check.netalertx_info_ok,
            "backup_smoke_ok": self_check.backup_smoke_ok,
            "command_risks": self_check.command_risks,
            "all_commands_ok": self_check.all_commands_ok,
        }
    if advisor_regressions is not None:
        payload["advisor_regressions"] = advisor_regressions
    if disk_dip_gb is not None:
        payload["disk_dip_gb"] = round(disk_dip_gb, 2)
    if link_check is not None:
        payload["pueo_link_check"] = link_check.as_payload()
    log.info(
        "post_update_card_sent",
        component=update.component,
        version=update.latest_version,
        success=success,
        notification_id=nid,
    )
    await notifier.send(subject, body, payload)


async def _send_update_command(
    ssh_client: SSHClientProtocol, command: str, kind: str
) -> str:
    """Run an update command and return stderr; treat a lost connection as non-fatal.

    Core and OS updates restart HA, which drops the SSH session.  Treating that as
    an error would mask successful updates.  Instead we log and fall through so the
    caller's version-poll loop decides success from HA's actual state.
    Backup and offload calls must remain outside this helper (safety invariant).
    """
    try:
        _, _, stderr = await ssh_client.run(command, check=False)
        return stderr
    except (asyncssh.Error, OSError, asyncio.TimeoutError) as exc:
        log.warning(
            "update_command_connection_lost",
            kind=kind,
            error=str(exc),
        )
        return ""


async def _extract_service_error_detail(
    response_text: str,
    entity_id: str,
    ssh_client: SSHClientProtocol,
) -> str:
    """Return the most useful error message from a failed update.install call.

    Tries the HTTP response body first; if it is generic ("500 Internal Server
    Error" or empty), falls back to scanning the last 200 HA log lines for the
    matching ``Error during service call to update.install:`` entry.
    """
    text = response_text.strip()
    is_generic = not text or "Internal Server Error" in text
    if not is_generic:
        try:
            parsed = json.loads(text)
            msg = parsed.get("message") or parsed.get("error") or ""
            if msg:
                return str(msg)[:500]
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass
        return text[:500]
    # Generic body — read HA logs for the specific error message.
    try:
        _, stdout, _ = await ssh_client.run("ha core logs --lines 200", check=False)
        for line in reversed(stdout.splitlines()):
            if "Error during service call" in line and "update.install" in line:
                idx = line.find("Error during service call")
                if idx >= 0:
                    return line[idx : idx + 400].strip()
    except Exception:  # nosec B110
        pass
    return text or "Service call failed with a non-200 response"


async def execute_core_update(
    update: UpdateStatus,
    ssh_client: SSHClientProtocol,
    notifier: "NotifierProtocol",
    gate: "AutonomyGate | FakeAutonomyGate",
    llm_client: Optional[LLMClientProtocol] = None,
    _poll: Optional[Callable] = None,
    disk_free_gb: Optional[float] = None,
    cache_dir: Optional[str] = None,
    ha_rest_client: Optional[HARestClientProtocol] = None,
) -> bool:
    """Execute Core update: backup → ha core update → poll → post-check → result card."""
    from .ha_agent_advanced import (
        execute_remote_backup,
        offload_backup_to_local,
        record_backup_slug,
    )

    log.info("core_update_start", version=update.latest_version)
    _emit_step("Checking disk headroom before backup…")
    _core_pf = await run_execution_disk_preflight(ssh_client)
    if not _core_pf.ok:
        log.warning(
            "core_update_aborted_disk",
            disk_free_gb=round(_core_pf.disk_after_gb, 2),
            headroom_required_gb=round(_core_pf.headroom_required_gb, 2),
        )
        await _send_post_update_card(
            update, notifier, False, _core_pf.message, "", stage="precondition"
        )
        return False
    set_update_in_flight("core", update.latest_version, _core_pf.disk_after_gb)
    _emit_step("Creating pre-update backup…")
    backup_slug = await execute_remote_backup(ssh_client=ssh_client)
    record_backup_slug(backup_slug)
    await offload_backup_to_local(backup_slug, ssh_client=ssh_client)
    log.info("core_update_backup_complete", slug=backup_slug)

    _emit_step("Backup ready — sending Core update command…")
    update_stderr = await _send_update_command(
        ssh_client,
        f"ha core update --version {update.latest_version} --no-progress",
        "core",
    )
    if update_stderr:
        log.warning("core_update_stderr", stderr=update_stderr[:200])

    _emit_step("Waiting for Core update to apply…")
    poll_fn = _poll or _poll_core_version
    success = await poll_fn(
        update.latest_version, ssh_client, timeout_seconds=_CORE_UPDATE_TIMEOUT
    )
    _update_completed_at = time.time() if success else None
    mark_update_in_flight_complete()
    _in_flight_rec = get_update_in_flight()
    _disk_dip_gb: Optional[float] = None
    if _in_flight_rec:
        _dip_before = _in_flight_rec.get("disk_before_gb", 0.0)
        _dip_min = _in_flight_rec.get("min_disk_gb", _dip_before)
        if _dip_before > 0 and _dip_before - _dip_min > 0.2:
            _disk_dip_gb = _dip_min

    config_check_output = ""
    log_triage_summary = ""
    self_check: Optional[PueoSelfCheckResult] = None
    advisor_regressions: Optional[list] = None
    if success:
        _emit_step("Running post-update config check…")
        try:
            _, cc_out, cc_err = await ssh_client.run("ha core check", check=False)
            config_check_output = (cc_out or cc_err or "").strip()
        except Exception as exc:
            log.warning("post_update_config_check_failed", error=str(exc))

        _emit_step("Running post-update health checks…")
        try:
            _, log_out, _ = await ssh_client.run(
                "ha core logs --lines 100", check=False
            )
            if log_out:
                from .ha_log_monitor import analyze_log_line_with_ai

                lines = log_out.splitlines()
                evaluation, _ = await analyze_log_line_with_ai(lines, llm_client)
                log_triage_summary = evaluation.root_cause_summary
                log.info(
                    "post_update_log_triage",
                    actionable=evaluation.is_actionable,
                    confidence=evaluation.confidence_score,
                )
        except Exception as exc:
            log.warning("post_update_log_triage_failed", error=str(exc))

        try:
            self_check = await run_pueo_self_check(
                ssh_client,
                version=update.latest_version,
                disk_free_gb=disk_free_gb,
            )
        except Exception as exc:
            log.warning("post_update_self_check_failed", error=str(exc))

        if ha_rest_client is not None:
            _emit_step("Checking upgrade advisor post-upgrade report…")
            try:
                from utils.ha.upgrade_advisor import read_post_upgrade_report

                post_report = await read_post_upgrade_report(
                    ha_rest_client,
                    update_completed_at=_update_completed_at,
                )
                if post_report is not None:
                    advisor_regressions = post_report.regressions
                    log.info(
                        "post_update_advisor_report",
                        post_upgrade_status=post_report.post_upgrade_status,
                        regression_count=len(post_report.regressions),
                    )
                    if post_report.regressions:
                        log.warning(
                            "post_update_advisor_regressions",
                            count=len(post_report.regressions),
                        )
            except Exception as exc:
                log.warning("post_update_advisor_check_failed", error=str(exc))

        _emit_step("Core update complete")
    else:
        _emit_step("Core update timed out — check HA UI")

    await _send_post_update_card(
        update,
        notifier,
        success,
        config_check_output,
        log_triage_summary,
        self_check=self_check,
        advisor_regressions=advisor_regressions,
        disk_dip_gb=_disk_dip_gb,
    )

    if not success:
        log.warning(
            "core_update_timed_out",
            version=update.latest_version,
            detail="Update may still be in progress — check HA UI",
        )
    return success


async def execute_os_update(
    update: UpdateStatus,
    ssh_client: SSHClientProtocol,
    notifier: "NotifierProtocol",
    gate: "AutonomyGate | FakeAutonomyGate",
    ha_host: Optional[str] = None,
    ha_port: Optional[int] = None,
    _poll: Optional[Callable] = None,
    _api_poll: Optional[Callable] = None,
) -> bool:
    """Execute OS update: backup → ha os update → TCP poll → API readiness → result card."""
    from .ha_agent_advanced import (
        execute_remote_backup,
        offload_backup_to_local,
        record_backup_slug,
    )

    log.info("os_update_start", version=update.latest_version)
    _emit_step("Checking disk headroom before backup…")
    _os_pf = await run_execution_disk_preflight(ssh_client)
    if not _os_pf.ok:
        log.warning(
            "os_update_aborted_disk",
            disk_free_gb=round(_os_pf.disk_after_gb, 2),
            headroom_required_gb=round(_os_pf.headroom_required_gb, 2),
        )
        await _send_post_update_card(
            update, notifier, False, _os_pf.message, "", stage="precondition"
        )
        return False
    set_update_in_flight("os", update.latest_version, _os_pf.disk_after_gb)
    _emit_step("Creating pre-update backup…")
    backup_slug = await execute_remote_backup(ssh_client=ssh_client)
    record_backup_slug(backup_slug)
    await offload_backup_to_local(backup_slug, ssh_client=ssh_client)
    log.info("os_update_backup_complete", slug=backup_slug)

    _emit_step("Backup ready — sending OS update command…")
    await _send_update_command(
        ssh_client,
        f"ha os update --version {update.latest_version} --no-progress",
        "os",
    )

    host = ha_host or HA_HOST
    port = ha_port or HA_API_PORT

    _pause_loops_for_reboot()
    success = False
    try:
        _emit_step("OS update in progress — waiting for HA…")
        poll_fn = _poll or _poll_os_online
        success = await poll_fn(host, port, timeout_seconds=_OS_UPDATE_TIMEOUT)

        if success:
            api_fn = _api_poll or _poll_ha_api_ready
            success = await api_fn(host, port, HA_API_TOKEN, timeout_seconds=120)
            if not success:
                log.warning(
                    "os_update_api_not_ready",
                    detail="TCP up but HTTP API timed out",
                )
    finally:
        _resume_loops_after_reboot()

    mark_update_in_flight_complete()
    _os_in_flight = get_update_in_flight()
    _os_disk_dip_gb: Optional[float] = None
    if _os_in_flight:
        _os_dip_before = _os_in_flight.get("disk_before_gb", 0.0)
        _os_dip_min = _os_in_flight.get("min_disk_gb", _os_dip_before)
        if _os_dip_before > 0 and _os_dip_before - _os_dip_min > 0.2:
            _os_disk_dip_gb = _os_dip_min

    if success:
        _emit_step("HA is back online")
        set_reboot_pending_after_update(True)
        set_post_update_pending("os", "reboot")
        asyncio.create_task(_post_update_repair_scan())
        _os_reboot_note = (
            "HA requires a reboot to complete this update. "
            "Pueo will reboot automatically once the repair notification appears "
            "— no further approval needed."
        )
        await _send_post_update_card(
            update, notifier, True, "", _os_reboot_note, disk_dip_gb=_os_disk_dip_gb
        )
    else:
        _emit_step("OS update timed out — check HA UI")
        await _send_post_update_card(
            update, notifier, False, "", "", disk_dip_gb=_os_disk_dip_gb
        )
        log.warning(
            "os_update_timed_out",
            version=update.latest_version,
            detail="HA did not come back online — check HA UI",
        )
    return success


async def _post_update_link_check(
    update: UpdateStatus,
    ssh_client: SSHClientProtocol,
    slug: str,
    _check: Optional[Callable[..., Any]] = None,
) -> Optional[Any]:
    """Check Pueo's link to an add-on it depends on after that add-on updated (#1426).

    Returns a ``NetAlertXLinkCheck``, or None when the add-on is not a Pueo
    dependency with a link check.  Never raises.
    """
    from utils.ha.pueo_dependencies import addon_dependency_for

    dep = addon_dependency_for(slug or update.component)
    if dep is None or dep[0] != "netalertx":
        return None
    from netalertx.link_check import NetAlertXLinkCheck, check_netalertx_link

    try:
        import config as _cfg

        check = _check or check_netalertx_link
        if _check is None:  # pragma: no cover — real API client
            from netalertx.api_client import NetAlertXAPIClient

            api: Any = NetAlertXAPIClient(
                f"http://{_cfg.NETALERTX_HOST}:{_cfg.NETALERTX_API_PORT}",
                _cfg.NETALERTX_API_TOKEN,
            )
        else:
            api = None
        result = await check(
            ssh_client,
            slug or _cfg.NETALERTX_ADDON_SLUG or update.component,
            api,
            configured_token=_cfg.NETALERTX_API_TOKEN,
        )
        log.info(
            "addon_post_update_link_check",
            component=update.component,
            ok=result.ok,
            failed_step=result.failed_step,
        )
        return result
    except Exception as exc:
        log.warning("addon_post_update_link_check_failed", error=str(exc)[:200])
        return NetAlertXLinkCheck(ok=False, failed_step="check", detail=str(exc)[:200])


async def execute_addon_update(
    update: UpdateStatus,
    ssh_client: SSHClientProtocol,
    notifier: "NotifierProtocol",
    gate: "AutonomyGate | FakeAutonomyGate",
    _poll: Optional[Callable] = None,
    ha_rest_client: Optional[HARestClientProtocol] = None,
    ws_client: Optional[HAWebSocketClientProtocol] = None,
    _link_check: Optional[Callable[..., Any]] = None,
) -> UpdateExecResult:
    """Execute add-on update: backup → update.install REST service → poll → result card.

    After a successful update of an add-on Pueo depends on (NetAlertX), the
    post-update card carries a link check (#1426).  *_link_check* replaces
    ``netalertx.link_check.check_netalertx_link`` in tests.
    """
    global _ssh_transport_update_in_progress
    from .ha_agent_advanced import (
        execute_remote_backup,
        offload_backup_to_local,
        record_backup_slug,
    )

    # Detect transport add-on via entity_picture before touching SSH.
    _ep = getattr(update, "entity_picture", None) or ""
    _ep_match = _HASSIO_ADDON_ICON_RE.match(_ep)
    _is_transport = bool(_ep_match and _ep_match.group(1) in _SSH_TRANSPORT_SLUGS)
    # HACS integrations have a brands.home-assistant.io entity_picture; Supervisor
    # add-ons use /api/hassio/addons/<slug>/icon.  Only HACS integrations trigger a
    # Core restart — regular add-ons restart themselves.
    _is_hacs = not _ep.startswith("/api/hassio/addons/")

    if _is_transport:
        _ssh_transport_update_in_progress = True

    try:
        log.info(
            "addon_update_start", slug=update.component, version=update.latest_version
        )

        def _tl(level: str, msg: str, extra: dict) -> None:  # pragma: no cover
            """Write a timeline event; best-effort, never raises."""
            try:
                from utils.core.timeline import write_timeline_event

                write_timeline_event(level, "update_check", msg, extra)
            except Exception:  # nosec B110
                pass

        # Marketplace precheck (HA 2026.11+): the user must accept the Marketplace
        # notice before update.install works.  Check this BEFORE the backup so we
        # never take a backup for a precondition failure (safety-invariant rule).
        if _is_hacs and ws_client is not None:
            try:
                _mp = await ws_client.marketplace_info()
                if _mp is not None and not _mp.get("warning_accepted", True):
                    _reason = (
                        "Open Settings → Marketplace in HA, accept the notice, "
                        "then press Approve again."
                    )
                    log.warning(
                        "addon_update_marketplace_warning_pending",
                        slug=update.component,
                    )
                    await _send_post_update_card(
                        update,
                        notifier,
                        False,
                        "",
                        "",
                        stage="precondition",
                        error=_reason,
                    )
                    return UpdateExecResult(
                        success=False, stage="precondition", error=_reason
                    )
            except Exception as exc:  # nosec B110
                log.warning(
                    "addon_update_marketplace_precheck_failed", error=str(exc)[:200]
                )

        backup_slug = await execute_remote_backup(ssh_client=ssh_client)
        record_backup_slug(backup_slug)
        await offload_backup_to_local(backup_slug, ssh_client=ssh_client)
        log.info("addon_update_backup_complete", slug=backup_slug)
        await asyncio.to_thread(
            _tl,
            "INFO",
            f"{update.component}: backup created ({backup_slug})",
            {
                "component": update.component,
                "version": update.latest_version,
                "backup_slug": backup_slug,
                "step": "backup_created",
            },
        )
        await asyncio.to_thread(
            _tl,
            "INFO",
            f"{update.component}: install started → {update.latest_version}",
            {
                "component": update.component,
                "version": update.latest_version,
                "step": "install_started",
            },
        )

        rest: HARestClientProtocol
        if ha_rest_client is not None:
            rest = ha_rest_client
        else:
            from utils.ha.ha_rest_client import HARestClient

            rest = HARestClient(HA_HOST, HA_API_PORT, HA_API_TOKEN, timeout=30.0)

        # Guard: re-read the live entity to confirm the target version hasn't moved
        # since analysis. Add-ons have no --version pin, so executing the wrong
        # version would skip the analysis.
        try:
            _live_updates = await get_update_status(rest)
            _live = next(
                (u for u in _live_updates if u.entity_id == update.entity_id), None
            )
            if _live is not None and _live.latest_version != update.latest_version:
                log.warning(
                    "addon_update_version_mismatch",
                    slug=update.component,
                    card_version=update.latest_version,
                    live_version=_live.latest_version,
                )
                await notifier.send(
                    subject=f"Update target moved: {update.component}",
                    body=(
                        f"The card was analysed for {update.latest_version} but HA now "
                        f"offers {_live.latest_version}. Re-analysis will run on the "
                        f"next update check."
                    ),
                    payload={},
                )
                return UpdateExecResult(
                    success=False,
                    stage="precondition",
                    error=f"Target version moved: card={update.latest_version}, live={_live.latest_version}",
                )
        except Exception as exc:  # nosec B110
            log.warning("addon_update_version_check_failed", error=str(exc)[:200])

        try:
            await rest.call_service(
                "update", "install", {"entity_id": update.entity_id}
            )
            log.info(
                "addon_update_install_service_called",
                slug=update.component,
                entity_id=update.entity_id,
            )
        except httpx.TimeoutException:
            # HA holds the connection open while the update runs; a timeout here is expected
            # behaviour, not a failure. The update may already be in progress — proceed to
            # the poll, which will determine the actual outcome.
            log.warning(
                "addon_update_service_timeout",
                slug=update.component,
                entity_id=update.entity_id,
                detail="service call timed out; update may be in progress — proceeding to poll",
            )
        except httpx.HTTPStatusError as exc:
            _err_detail = await _extract_service_error_detail(
                exc.response.text, update.entity_id, ssh_client
            )
            log.warning(
                "addon_update_service_failed",
                slug=update.component,
                status_code=exc.response.status_code,
                error=_err_detail[:200],
            )
            await asyncio.to_thread(
                _tl,
                "WARNING",
                f"{update.component}: update service call failed ({exc.response.status_code})",
                {
                    "component": update.component,
                    "version": update.latest_version,
                    "step": "install_result",
                    "success": False,
                },
            )
            await _send_post_update_card(
                update,
                notifier,
                False,
                "",
                "",
                stage="service_error",
                error=_err_detail,
            )
            return UpdateExecResult(
                success=False, stage="service_error", error=_err_detail
            )
        except Exception as exc:
            _err_detail = str(exc)[:200] or repr(exc)
            log.warning(
                "addon_update_service_failed",
                slug=update.component,
                error=_err_detail,
            )
            await asyncio.to_thread(
                _tl,
                "WARNING",
                f"{update.component}: update service call failed",
                {
                    "component": update.component,
                    "version": update.latest_version,
                    "step": "install_result",
                    "success": False,
                },
            )
            await _send_post_update_card(
                update,
                notifier,
                False,
                "",
                "",
                stage="service_error",
                error=_err_detail,
            )
            return UpdateExecResult(
                success=False, stage="service_error", error=_err_detail
            )

        if _poll is not None:
            success = await _poll(
                update.component,
                update.latest_version,
                ssh_client,
                timeout_seconds=_ADDON_UPDATE_TIMEOUT,
            )
        else:
            success = await _poll_addon_update_via_rest(
                update.entity_id,
                rest,
                timeout_seconds=_ADDON_UPDATE_TIMEOUT,
            )

        # HACS/Marketplace fallback: a successful download produces a
        # hacs/restart_required_* repair within seconds instead of flipping the
        # update entity to "off". Detect this via WS repairs/list_issues.
        if not success and _is_hacs and _poll is None:
            success = await _check_hacs_install_via_ws(ws_client, ssh_client)
            if success:
                log.info(
                    "hacs_install_success_via_ws_fallback",
                    slug=update.component,
                    version=update.latest_version,
                )

        if success:
            _restart_note = ""
            if _is_hacs:
                set_restart_pending_after_update(True)
                set_post_update_pending(update.component, "restart")
                asyncio.create_task(_post_update_repair_scan())
                log.info("addon_update_restart_pending_flag_set", slug=update.component)
                _restart_note = (
                    "HA may require a Core restart to complete this update. "
                    "If so, Pueo will restart automatically — no further approval needed."
                )
            await asyncio.to_thread(
                _tl,
                "INFO",
                f"{update.component}: updated to {update.latest_version} ✓",
                {
                    "component": update.component,
                    "version": update.latest_version,
                    "step": "install_result",
                    "success": True,
                },
            )
            _link = await _post_update_link_check(
                update,
                ssh_client,
                _ep_match.group(1) if _ep_match else "",
                _link_check,
            )
            if _link is not None:
                await asyncio.to_thread(
                    _tl,
                    "INFO" if _link.ok else "WARNING",
                    f"{update.component}: {_link.summary()}",
                    {
                        "component": update.component,
                        "version": update.latest_version,
                        "step": "pueo_link_check",
                        "success": _link.ok,
                        "failed_step": _link.failed_step,
                    },
                )
            await _send_post_update_card(
                update,
                notifier,
                True,
                "",
                _restart_note,
                stage="installed",
                link_check=_link,
            )
            return UpdateExecResult(success=True, stage="installed")
        else:
            await asyncio.to_thread(
                _tl,
                "WARNING",
                f"{update.component}: update timed out — check HA UI",
                {
                    "component": update.component,
                    "version": update.latest_version,
                    "step": "install_result",
                    "success": False,
                },
            )
            await _send_post_update_card(
                update, notifier, False, "", "", stage="install_timeout"
            )
            log.warning(
                "addon_update_timed_out",
                slug=update.component,
                version=update.latest_version,
                detail="Add-on may still be updating — check HA UI",
            )
            return UpdateExecResult(success=False, stage="install_timeout")
    finally:
        if _is_transport:
            _ssh_transport_update_in_progress = False


_UPDATE_PRIORITY: dict[str, int] = {"os": 0, "supervisor": 1, "core": 2}


def _update_priority(component: str) -> int:
    return _UPDATE_PRIORITY.get(component, 3)


def _pending_higher_priority_components(component: str, watch_dir: Path) -> list[str]:
    """Return component names of PENDING update cards with higher priority than ``component``."""
    this_priority = _update_priority(component)
    higher: list[str] = []
    for json_path in watch_dir.glob("*.json"):
        stem = json_path.stem
        if any(
            (watch_dir / f"{stem}.{s}").exists()
            for s in ("approved", "rejected", "deferred", "in_progress")
        ):
            continue
        try:
            other_payload = (
                __import__("json").loads(json_path.read_text()).get("payload", {})
            )
        except Exception:  # nosec B112
            continue
        from utils.hitl.card_types import CARD_TYPE_UPDATE

        if other_payload.get("card_type") != CARD_TYPE_UPDATE:
            continue
        other_component = other_payload.get("component", "")
        if _update_priority(other_component) < this_priority:
            higher.append(other_component)
    higher.sort(key=_update_priority)
    return higher


async def execute_ha_reboot(
    ssh_client: SSHClientProtocol,
    notifier: "NotifierProtocol",
    ha_host: Optional[str] = None,
    ha_port: Optional[int] = None,
    _poll: Optional[Callable] = None,
    _api_poll: Optional[Callable] = None,
    _down_poll: Optional[Callable] = None,
    skip_backup: bool = False,
) -> bool:
    """Reboot HA host: (backup) → reboot → wait for down → TCP poll → API ready → card.

    When skip_backup=True the pre-reboot backup is skipped because a backup was
    already taken immediately before the triggering OS/Supervisor update.
    """
    if skip_backup:
        log.info("ha_reboot_start_skip_backup")
        _emit_step(
            "Using existing update backup — skipping redundant backup",
            activity="reboot_execution",
        )
    else:
        from .ha_agent_advanced import (
            execute_remote_backup,
            offload_backup_to_local,
            record_backup_slug,
        )

        log.info("ha_reboot_start")
        _emit_step("Creating pre-reboot backup…", activity="reboot_execution")
        backup_slug = await execute_remote_backup(ssh_client=ssh_client)
        record_backup_slug(backup_slug)
        await offload_backup_to_local(backup_slug, ssh_client=ssh_client)
        log.info("ha_reboot_backup_complete", slug=backup_slug)

    _emit_step("Sending reboot command to HA…", activity="reboot_execution")
    try:
        import config as _rcfg
        from utils.ha.device_availability import record_pueo_action

        await asyncio.to_thread(
            record_pueo_action, _rcfg.DB_PATH, "host_reboot", "ha host reboot"
        )
    except Exception:  # nosec B110
        pass
    await ssh_client.run("ha host reboot", check=False)

    host = ha_host or HA_HOST
    port = ha_port or HA_API_PORT

    _pause_loops_for_reboot()
    success = False
    try:
        # Wait 10 s for ha-supervisor to begin shutdown, then confirm TCP drops.
        _emit_step("Waiting for HA to shut down…", activity="reboot_execution")
        await asyncio.sleep(10)
        down_fn = _down_poll or _wait_for_ha_down
        await down_fn(host, port, timeout_seconds=60)

        # Wait for TCP to accept connections again.
        _emit_step("HA is down — waiting for restart…", activity="reboot_execution")
        poll_fn = _poll or _poll_os_online
        success = await poll_fn(host, port, timeout_seconds=_OS_UPDATE_TIMEOUT)

        # Confirm the HTTP API layer is actually ready (TCP open ≠ API ready).
        if success:
            _emit_step("Waiting for HA API to be ready…", activity="reboot_execution")
            api_fn = _api_poll or _poll_ha_api_ready
            success = await api_fn(host, port, HA_API_TOKEN, timeout_seconds=120)
            if not success:
                log.warning(
                    "ha_reboot_api_not_ready", detail="TCP up but HTTP API timed out"
                )
    finally:
        _resume_loops_after_reboot()

    reboot_update = UpdateStatus(
        component="reboot",
        entity_id="",
        installed_version="",
        latest_version="rebooted",
        update_available=False,
        release_url=None,
        release_summary=None,
        in_progress=False,
    )
    if success:
        _emit_step("HA is online", activity="reboot_execution")
    else:
        _emit_step(
            "HA did not come back online — check manually",
            activity="reboot_execution",
        )
    await _send_post_update_card(reboot_update, notifier, success, "", "")

    if not success:
        log.warning("ha_reboot_timed_out", detail="HA did not come back online")
    return success


async def execute_ha_core_restart(
    ssh_client: SSHClientProtocol,
    notifier: Optional["NotifierProtocol"],
    _api_poll: Optional[Callable] = None,
    _down_poll: Optional[Callable] = None,
    skip_backup: bool = False,
) -> bool:
    """Restart HA Core: (backup) → ha core restart → wait for down → API ready → card.

    When skip_backup=True the pre-restart backup is skipped because a backup was
    already taken immediately before the triggering integration update.
    """
    if skip_backup:
        log.info("ha_core_restart_start_skip_backup")
        _emit_step(
            "Using existing update backup — skipping redundant backup",
            activity="restart_execution",
        )
    else:
        from .ha_agent_advanced import (
            execute_remote_backup,
            offload_backup_to_local,
            record_backup_slug,
        )

        log.info("ha_core_restart_start")
        _emit_step("Creating pre-restart backup…", activity="restart_execution")
        backup_slug = await execute_remote_backup(ssh_client=ssh_client)
        record_backup_slug(backup_slug)
        await offload_backup_to_local(backup_slug, ssh_client=ssh_client)
        log.info("ha_core_restart_backup_complete", slug=backup_slug)

    _emit_step("Sending restart command to HA Core…", activity="restart_execution")
    try:
        import config as _rcfg
        from utils.ha.device_availability import record_pueo_action

        await asyncio.to_thread(
            record_pueo_action, _rcfg.DB_PATH, "core_restart", "ha core restart"
        )
    except Exception:  # nosec B110
        pass
    down_fn = _down_poll or _wait_for_ha_down

    # Pause loops and start the TCP down-watcher BEFORE the blocking SSH call.
    # `ha core restart` does not return until HA is back online, so anything
    # started after it always sees HA already up and misreports "never went down".
    _pause_loops_for_reboot()
    down_task: "asyncio.Task[bool]" = asyncio.create_task(
        down_fn(HA_HOST, HA_API_PORT, timeout_seconds=60)
    )

    success = False
    try:
        rc, _, _ = await ssh_client.run("ha core restart", check=False)
        # SSH exit 0 is direct evidence that HA went down and came back.
        ssh_exited_zero = rc == 0

        if not down_task.done():
            down_task.cancel()
            try:
                await down_task
            except asyncio.CancelledError:
                pass

        try:
            tcp_went_down = not down_task.cancelled() and bool(down_task.result())
        except Exception:
            tcp_went_down = False

        went_down = ssh_exited_zero or tcp_went_down

        _emit_step("Waiting for HA Core to restart…", activity="restart_execution")
        if not went_down:
            log.warning(
                "ha_core_restart_never_went_down",
                detail="ha core restart returned non-zero and TCP never dropped",
            )
        else:
            api_fn = _api_poll or _poll_ha_api_ready
            success = await api_fn(
                HA_HOST, HA_API_PORT, HA_API_TOKEN, timeout_seconds=120
            )
            if not success:
                log.warning(
                    "ha_core_restart_api_not_ready",
                    detail="HA Core did not respond within timeout",
                )
    finally:
        _resume_loops_after_reboot()

    restart_update = UpdateStatus(
        component="restart",
        entity_id="",
        installed_version="",
        latest_version="restarted",
        update_available=False,
        release_url=None,
        release_summary=None,
        in_progress=False,
    )
    if success:
        _emit_step("HA Core is online", activity="restart_execution")
    else:
        _emit_step(
            "HA Core did not come back online — check manually",
            activity="restart_execution",
        )
    if notifier is None:
        log.warning("ha_core_restart_no_notifier")
    else:
        await _send_post_update_card(restart_update, notifier, success, "", "")

    if not success:
        log.warning(
            "ha_core_restart_timed_out", detail="HA Core did not come back online"
        )
    return success


async def execute_update(
    update: UpdateStatus,
    ssh_client: SSHClientProtocol,
    notifier: "NotifierProtocol",
    gate: "AutonomyGate | FakeAutonomyGate",
    llm_client: Optional[LLMClientProtocol] = None,
    ha_rest_client: Optional[HARestClientProtocol] = None,
    ws_client: Optional[HAWebSocketClientProtocol] = None,
) -> UpdateExecResult:
    """Dispatch update execution by component type."""
    from .ha_agent_advanced import is_reboot_required_active

    if is_reboot_required_active():
        log.warning("update_blocked_reboot_required", component=update.component)
        await notifier.send(
            subject=f"Update blocked: {update.component}",
            body=(
                "HA requires a reboot before this update can proceed. "
                "Approve the reboot repair card first."
            ),
            payload={},
        )
        return UpdateExecResult(
            success=False,
            stage="precondition",
            error="HA requires a reboot before this update can proceed.",
        )

    # Guard: prevent poll_for_updates from closing the card mid-execution.
    # Only register if the entity isn't already tracked (the auto-apply path manages its
    # own entry at a higher level and must not have it removed by our finally).
    _added_to_executing = update.entity_id not in _entities_executing_update
    if _added_to_executing:
        _entities_executing_update.add(update.entity_id)
    try:
        if update.component == "core":
            _core_ok = await execute_core_update(
                update,
                ssh_client,
                notifier,
                gate,
                llm_client,
                ha_rest_client=ha_rest_client,
            )
            if _core_ok:
                _wake_profile_refresh()
            return UpdateExecResult(
                success=_core_ok,
                stage="installed" if _core_ok else "install_timeout",
            )
        if update.component == "os":
            _os_ok = await execute_os_update(update, ssh_client, notifier, gate)
            if _os_ok:
                _wake_profile_refresh()
            return UpdateExecResult(
                success=_os_ok,
                stage="installed" if _os_ok else "install_timeout",
            )
        return await execute_addon_update(
            update,
            ssh_client,
            notifier,
            gate,
            ha_rest_client=ha_rest_client,
            ws_client=ws_client,
        )
    finally:
        if _added_to_executing:
            _entities_executing_update.discard(update.entity_id)


async def reconcile_in_progress_updates(
    ssh_client: SSHClientProtocol,
    notifier: "NotifierProtocol",
    watch_dir: Optional[Path] = None,
) -> None:
    """On startup, resolve any *.in_progress update cards left from a previous run.

    For each in-progress Core update card, queries `ha core info` to determine
    whether the update succeeded. Sends a post-update result card and removes
    the marker so the card does not sit unresolved indefinitely.
    If SSH fails the marker is left in place and retried on next startup.
    """
    from utils.hitl.card_types import CARD_TYPE_UPDATE

    _watch_dir = watch_dir or Path(NOTIFY_WATCH_DIR)
    in_progress_files = list(_watch_dir.glob("*.in_progress"))
    if not in_progress_files:
        return

    for marker in in_progress_files:
        stem = marker.stem
        json_path = _watch_dir / f"{stem}.json"
        if not json_path.exists():
            log.warning("reconcile_update_json_missing", stem=stem)
            continue
        try:
            card_data = json.loads(json_path.read_text())
        except Exception as exc:
            log.warning("reconcile_update_json_parse_error", stem=stem, error=str(exc))
            continue

        payload = card_data.get("payload", {})
        if payload.get("card_type") != CARD_TYPE_UPDATE:
            continue
        component = payload.get("component", "")
        if component != "core":
            continue

        latest_version = payload.get("latest_version", "")
        installed_version = payload.get("installed_version", "")
        log.info(
            "reconcile_core_update_start",
            stem=stem,
            latest_version=latest_version,
        )

        try:
            _, stdout, _ = await ssh_client.run("ha core info --raw-json", check=False)
            data = json.loads(stdout)
            info = data.get("data", data)
            current_version = info.get("version", "")
        except Exception as exc:
            log.warning("reconcile_core_update_ssh_failed", stem=stem, error=str(exc))
            continue

        update = UpdateStatus(
            component="core",
            entity_id=payload.get("entity_id", ""),
            installed_version=installed_version,
            latest_version=latest_version,
            update_available=False,
            release_url=payload.get("release_url"),
            release_summary=payload.get("release_summary"),
            in_progress=False,
        )

        if current_version == latest_version:
            log.info(
                "core_update_reconciled_success",
                stem=stem,
                version=current_version,
            )
            await _send_post_update_card(update, notifier, True, "", "")
        else:
            log.warning(
                "core_update_reconciled_unknown",
                stem=stem,
                expected=latest_version,
                current=current_version,
            )
            await _send_post_update_card(
                update,
                notifier,
                False,
                f"Reconciliation: current version is {current_version or 'unknown'}",
                "",
            )

        marker.unlink(missing_ok=True)


def reconcile_stale_approved_cards(
    watch_dir: Optional[Path] = None,
) -> int:
    """Resolve suppression rows whose card file has an .approved sentinel but DB was not updated.

    Before mark_card_approved() was added to approve(), the /approve endpoint wrote the
    .approved sentinel file but never updated hitl_suppression. This left last_action=NULL,
    resolved_at=NULL, permanently blocking future cards for the same entity.
    Setting resolved_at lets the next poll treat the entity as a fresh occurrence.
    Returns the number of rows resolved.
    """
    from utils.hitl.hitl_tracker import mark_card_resolved, stable_nid

    _watch_dir = watch_dir or Path(NOTIFY_WATCH_DIR)
    resolved = 0
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """SELECT card_key FROM hitl_suppression
               WHERE card_key LIKE 'update:%'
                 AND send_count >= 1
                 AND last_action IS NULL
                 AND resolved_at IS NULL""",
        ).fetchall()
        for (card_key,) in rows:
            nid = stable_nid(card_key)
            approved_path = _watch_dir / f"{nid}.approved"
            if approved_path.exists():
                mark_card_resolved(conn, card_key)
                log.warning(
                    "reconcile_stale_approved_card",
                    card_key=card_key,
                    reason="approved_sentinel",
                )
                resolved += 1
    return resolved
