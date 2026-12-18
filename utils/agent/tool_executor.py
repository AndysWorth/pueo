"""Tool executor — dispatches tool calls to their implementations (item 43).

ToolExecutor is initialized with SSH clients, autonomy gate, and notifier.
Each tool method returns a ToolResult; errors are captured rather than raised.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import shlex
import shutil
import sqlite3
import subprocess  # nosec B404 — commands are fixed CI tools (black, flake8, mypy, pytest), no user input
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

import config as _config_mod
from config import CHAT_MEMORY_TOP_K, CONFIG_REMOTE_PATH, DB_PATH
from paths import get_dirs as _get_dirs
from utils.core.logging import get_correlation_id, get_logger
from utils.agent.tool_registry import ToolCall, ToolResult

if TYPE_CHECKING:
    from interfaces import (
        HARestClientProtocol,
        HAWebSocketClientProtocol,
        KnowledgeStoreClientProtocol,
        LLMClientProtocol,
        SSHClientProtocol,
    )
    from netalertx.api_client import NetAlertXAPIClient
    from utils.agent.autonomy import AutonomyGate
    from utils.ha.ha_environment import HAEnvironmentProfile
    from utils.hitl.notify import NotifierProtocol
    from utils.agent.tool_registry import FixEnrichment

log = get_logger("tool_executor")

_REPO_ROOT = _get_dirs().resources_dir
_SOURCE_ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {".py", ".yaml", ".md", ".toml", ".txt"}
)

_HA_COMMAND_ALLOWLIST: frozenset[str] = frozenset(
    {
        "ha core check",
        "ha core restart",
        "ha core stop",
        "ha core info",
        "ha core info --raw-json",
        "ha core stats",
        "ha core stats --raw-json",
        "ha supervisor stats",
        "ha supervisor stats --raw-json",
        "ha dns stats",
        "ha dns stats --raw-json",
        "ha audio stats",
        "ha audio stats --raw-json",
        "ha multicast stats",
        "ha multicast stats --raw-json",
        "ha observer stats",
        "ha observer stats --raw-json",
        "ha cli stats",
        "ha cli stats --raw-json",
        "ha host info",
        "ha host info --raw-json",
        "ha resolution info",
        "ha resolution info --raw-json",
        "ha resolution healthcheck",
        "ha backups list",
        "ha apps list",
        "ha apps list --raw-json",
        "ha os info",
        "ha os info --raw-json",
        "ha os boards rpi firmware",
        "ha os boards rpi firmware --raw-json",
        "ha os boards raspberrypi firmware",
        "ha os boards raspberrypi firmware --raw-json",
        "ha supervisor repair",
        "ha su repair",
        # Non-gated version-cache refresh (Q1 user decision, ADR 060).
        # Clears Supervisor's stale version cache; treated as read-like (no config writes).
        "ha refresh-updates",
    }
)

# Maps static allowlisted HA commands that change system state to their risk tier.
# Commands absent from this map are read-only and execute directly.
# Parameterized state-changing commands are handled by _ha_command_risk().
_HA_COMMAND_RISK: dict[str, str] = {
    "ha core restart": "MEDIUM",
    "ha core stop": "HIGH",
    "ha supervisor repair": "MEDIUM",
    "ha su repair": "MEDIUM",
    "ha resolution healthcheck": "LOW",
}

# Seconds between get_about() polls after a NetAlertX restart (patchable in tests).
_RESTART_VERIFY_POLL_INTERVAL_S: float = 10.0

# Maximum number of poll attempts before declaring the restart failed.
_RESTART_VERIFY_MAX_ATTEMPTS: int = 12  # 2 minutes total

# Breaking-change config/automation search scope (#1146). Missing paths are
# skipped on the host; files whose names suggest secrets are never read.
_BC_CONFIG_SEARCH_PATHS: tuple[str, ...] = (
    "/config/configuration.yaml",
    "/config/packages",
    "/config/integrations",
)
_BC_AUTOMATION_SEARCH_PATHS: tuple[str, ...] = (
    "/config/automations.yaml",
    "/config/automations",
    "/config/scripts.yaml",
    "/config/scripts",
    "/config/scenes.yaml",
    "/config/packages",
)
_BC_SEARCH_EXCLUDE_WORDS: tuple[str, ...] = (
    "secret",
    "credential",
    "token",
    "password",
    "passwd",
)

# Validates HA app slugs (e.g. "mosquitto", "z-wave-js", "code_server").
# Use \Z (not $) so a trailing newline cannot bypass injection validation.
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]*\Z")
# Validates Supervisor UUIDs: compact 32-char hex or standard dashed UUID4.
_UUID_RE = re.compile(
    r"^(?:[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z"
)
# Validates HA integration domains (e.g. "tuya", "dlna_dmr") for read_logs filtering.
_DOMAIN_RE = re.compile(r"^[a-z0-9_]+$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_LOG_RECORD_START_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")
# Startup progress records list every integration still loading, so they would
# match any domain without saying anything about it.
_BOOTSTRAP_WAIT_RE = re.compile(
    r"\[homeassistant\.bootstrap\] Waiting (?:for|on) integrations"
)


def _coerce_int(value: object, default: int) -> int:
    """Convert *value* to int, tolerating float-shaped strings like '100.0'.

    LLMs occasionally pass integer tool args as floats; plain int() rejects them.
    """
    try:
        return int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _is_ast_constant(node: ast.expr) -> bool:
    """Return True when *node* is a literal constant or an f-string of constants."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.JoinedStr):
        return all(_is_ast_constant(v) for v in node.values)
    if isinstance(node, ast.FormattedValue):
        return _is_ast_constant(node.value)
    return False


def _ts_to_local(ts: str) -> str:
    """Convert an ISO-8601 UTC timestamp to local time with tz offset.

    E.g. '2024-01-01T12:00:00.000+00:00' → '2024-01-01 07:00 -0500'.
    Falls back to a bare truncated string on parse failure.
    """
    import datetime as _dt

    if not ts:
        return ts
    try:
        dt = _dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d %H:%M %z")
    except (ValueError, TypeError):
        return ts[:16].replace("T", " ")


def _filter_log_by_domain(text: str, domain: str, limit: int) -> str:
    """Keep only log records that mention *domain*, with their continuation lines.

    A record starts at a timestamped line; following untimestamped lines (a
    traceback) belong to it.  Returns the last *limit* lines of matching records,
    so an integration's errors aren't drowned out by other integrations'.
    """
    pattern = re.compile(rf"\b{re.escape(domain)}\b", re.I)
    kept: list[str] = []
    record: list[str] = []

    def _flush() -> None:
        if (
            record
            and not _BOOTSTRAP_WAIT_RE.search(record[0])
            and any(pattern.search(line) for line in record)
        ):
            kept.extend(record)

    for line in text.splitlines():
        if _LOG_RECORD_START_RE.match(_ANSI_RE.sub("", line)):
            _flush()
            record = []
        record.append(line)
    _flush()
    if not kept:
        return f"(no log records mentioning {domain!r} in the scanned lines)"
    return "\n".join(kept[-limit:])


_APP_INFO_CMD_RE = re.compile(r"^ha (?:apps|addons) info\b")
_LONG_DESC_OMITTED = "[omitted by Pueo: add-on README text]"


def _strip_long_description(output: str) -> str:
    """Drop the ``long_description`` README block from ``ha apps info`` output.

    It runs to several KB of add-on README prose with no diagnostic signal
    (#1422).  Handles both ``--raw-json`` (JSON ``data.long_description``) and
    the default YAML text form (``long_description: |`` + indented lines).
    """
    stripped = output.lstrip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            return output
        inner = data.get("data") if isinstance(data, dict) else None
        if isinstance(inner, dict) and inner.get("long_description"):
            inner["long_description"] = _LONG_DESC_OMITTED
            return json.dumps(data)
        return output
    lines = output.splitlines()
    out: list[str] = []
    skipping = False
    for line in lines:
        if skipping:
            if not line.strip() or line[0] in " \t":
                continue
            skipping = False
        if line.startswith("long_description:") and line.rstrip().endswith(
            ("|", "|-", "|+", ">", ">-")
        ):
            out.append(f"long_description: {_LONG_DESC_OMITTED}")
            skipping = True
            continue
        out.append(line)
    result = "\n".join(out)
    if output.endswith("\n"):
        result += "\n"
    return result


def _is_ha_command_allowed(normalized: str) -> bool:
    """Return True if a normalized command is in the static allowlist or matches a
    validated parameterized pattern.

    This is the single source of truth for both _run_ha_command and the dashboard
    _execute_ha_command defense-in-depth check.
    """
    if normalized in _HA_COMMAND_ALLOWLIST:
        return True
    parts = normalized.split()
    # ha apps info <slug>
    if len(parts) == 4 and parts[:3] == ["ha", "apps", "info"]:
        return bool(_SLUG_RE.match(parts[3]))
    # ha apps stats <slug> [--raw-json]
    if len(parts) in (4, 5) and parts[:3] == ["ha", "apps", "stats"]:
        return bool(_SLUG_RE.match(parts[3])) and (
            len(parts) == 4 or parts[4] == "--raw-json"
        )
    # ha resolution suggestion apply <uuid>  →  MEDIUM
    if len(parts) == 5 and parts[:4] == ["ha", "resolution", "suggestion", "apply"]:
        return bool(_UUID_RE.match(parts[4]))
    # ha resolution issue dismiss <uuid>  →  LOW
    if len(parts) == 5 and parts[:4] == ["ha", "resolution", "issue", "dismiss"]:
        return bool(_UUID_RE.match(parts[4]))
    # ha apps restart <slug>  →  MEDIUM
    if len(parts) == 4 and parts[:3] == ["ha", "apps", "restart"]:
        return bool(_SLUG_RE.match(parts[3]))
    return False


def _ha_command_risk(normalized: str) -> str | None:
    """Return the risk tier for a command, or None if the command is read-only.

    Handles both static exact matches (_HA_COMMAND_RISK) and parameterized
    state-changing commands validated by _UUID_RE / _SLUG_RE.
    """
    risk = _HA_COMMAND_RISK.get(normalized)
    if risk is not None:
        return risk
    parts = normalized.split()
    if len(parts) == 5 and parts[:4] == ["ha", "resolution", "suggestion", "apply"]:
        if _UUID_RE.match(parts[4]):
            return "MEDIUM"
    if len(parts) == 5 and parts[:4] == ["ha", "resolution", "issue", "dismiss"]:
        if _UUID_RE.match(parts[4]):
            return "LOW"
    if len(parts) == 4 and parts[:3] == ["ha", "apps", "restart"]:
        if _SLUG_RE.match(parts[3]):
            return "MEDIUM"
    return None


_READ_FILE_ALLOWED_PREFIXES: tuple[str, ...] = ("/config/", "/backup/")

_MAX_HA_DOC_FETCH_CHARS: int = 16_000
_MAX_FETCH_URL_CHARS: int = 8_000
_BLOCKED_HOSTNAMES: frozenset[str] = frozenset({"localhost", "homeassistant.local"})


def _ip_is_blocked(ip) -> bool:
    """Return True if ip (IPv4Address or IPv6Address) is in a blocked range."""
    import ipaddress

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped  # treat ::ffff:127.0.0.1 as 127.0.0.1
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_multicast
    )


def _host_is_blocked(hostname: str) -> bool:
    """Return True if hostname is a blocked IP literal or resolves to a blocked address."""
    import ipaddress
    import socket as _socket

    if not hostname:
        return True
    if hostname.lower() in _BLOCKED_HOSTNAMES:
        return True
    # Literal IP (IPv4, IPv6, IPv4-mapped IPv6): parse directly without DNS
    try:
        return _ip_is_blocked(ipaddress.ip_address(hostname))
    except ValueError:
        pass
    # Hostname or non-standard notation (decimal, octal) — resolve and check every result
    try:
        infos = _socket.getaddrinfo(hostname, None, proto=_socket.IPPROTO_TCP)
    except OSError:
        return True  # Cannot resolve → block
    for _fam, _typ, _pro, _can, sockaddr in infos:
        addr = sockaddr[0]
        try:
            if _ip_is_blocked(ipaddress.ip_address(addr)):
                return True
        except ValueError:
            return True  # Unexpected address format → block
    return False


def _ssrf_open(req, timeout: int):
    """Open an HTTP request with SSRF redirect protection (testable entry point)."""
    import urllib.error
    import urllib.parse
    import urllib.request

    class _SSRFRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            redir_host = urllib.parse.urlparse(newurl).hostname or ""
            if _host_is_blocked(redir_host):
                raise urllib.error.URLError(
                    f"Blocked redirect to private/reserved address {redir_host!r}"
                )
            return super().redirect_request(  # type: ignore[misc]
                req, fp, code, msg, headers, newurl
            )

    opener = urllib.request.build_opener(_SSRFRedirectHandler())
    return opener.open(req, timeout=timeout)  # nosec B310


# Files the agent may never patch autonomously — manual edit + security review required.
# All entries must be lowercase so that rel.casefold() comparison catches case variants
# on macOS's case-insensitive filesystem (e.g. "Config.py" → bypasses a plain-string
# frozenset check but is caught by casefold).
_SAFETY_CRITICAL_PATHS: frozenset[str] = frozenset(
    {
        "utils/agent/autonomy.py",
        "interfaces.py",
        "config.py",
        # Files that define the other security guards — patching them would let an
        # agent rewrite the allowlists, SSRF blocklist, service-risk table, or the
        # backup chain at runtime.
        "utils/agent/tool_executor.py",
        "utils/ha/read_only_ssh.py",
        "utils/ha/service_policy.py",
        "agents/ha_agent_sandbox_engine.py",
    }
)

# Function definitions that belong exclusively to the backup invariant chain.
# A patch that introduces one of these definitions would bypass or duplicate
# the invariant, so it is blocked regardless of target file.
_BACKUP_INVARIANT_SYMBOLS: tuple[str, ...] = (
    "def execute_remote_backup",
    "def record_backup_slug",
)


_HOST_KIND_LABELS: dict[str, str] = {
    "resolution_issue": "Supervisor resolution issue",
    "memory_low": "Low memory",
    "disk_low": "Low disk space",
}


def _host_health_description(kind: str, summary: str) -> str:
    """Return a one-line description for a host health card."""
    if summary:
        dot = summary.find(".")
        first = summary[:dot].strip() if 0 < dot < 100 else summary[:100].strip()
        return f"Host health: {first}"
    label = _HOST_KIND_LABELS.get(kind, kind.replace("_", " ").capitalize())
    return f"Host health: {label}"


def _parse_ha_version_tuple(version: str) -> tuple[int, int] | None:
    """Parse an HA version string (YYYY.M[.N][bX]) to (year, month).

    Returns None when the string is absent or unparseable.
    """
    import re

    m = re.match(r"^(\d{4})\.(\d{1,2})", version or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _version_score_multiplier(
    metadata: dict,
    current: tuple[int, int],
) -> float:
    """Return a score multiplier based on how version-current a chunk is.

    1.2  — chunk's version range includes the current HA version or is open-ended after min
    0.5  — chunk is older than 12 months
    1.0  — no version metadata or within the last year but not a direct match
    """
    current_months = current[0] * 12 + current[1]

    v_min_raw = metadata.get("ha_version_min") or metadata.get("scraped_for_ha_version")
    v_max_raw = metadata.get("ha_version_max") or metadata.get("scraped_for_ha_version")

    v_min = _parse_ha_version_tuple(v_min_raw or "")
    if v_min is None:
        return 1.0

    chunk_months = v_min[0] * 12 + v_min[1]
    months_ago = current_months - chunk_months

    if months_ago > 12:
        return 0.5

    v_max = _parse_ha_version_tuple(v_max_raw or "")
    if v_max is None:
        return 1.2
    max_months = v_max[0] * 12 + v_max[1]
    if chunk_months <= current_months <= max_months:
        return 1.2

    return 1.0


def _screening_gap_prefix(
    gap: tuple[int | None, int | None] | None,
    unscreened_domains: list[str] | None = None,
) -> str:
    """Card prefix for complete notes with a partial all-changes screening (#1148)."""
    done, total = gap if gap is not None else (None, None)
    counts = f" ({done} of {total} batches)" if done is not None and total else ""
    if unscreened_domains:
        domain_list = ", ".join(unscreened_domains)
        return (
            f"All-changes screening incomplete{counts} — not screened:"
            f" {domain_list}. "
        )
    return (
        f"All-changes screening incomplete{counts} — some changelog entries"
        " were not reviewed. "
    )


_AFFECTS_TO_VERDICT = {
    "yes": "action_needed",
    "no": "no_action",
    "unknown": "user_check",
}

# Verdicts the model may return from finish_bc_assessment (not_assessed is code-only).
_BC_VERDICTS = frozenset({"action_needed", "no_action", "user_check", "heads_up"})


def _normalize_bc_verdicts(
    bc_verdicts_raw: Optional[list],
    all_bc_names: list[str],
) -> list[dict]:
    """Normalise LLM bc_verdicts against canonical BC names from the report.

    Fuzzy-matches each raw verdict to a canonical name, fills missing BCs as
    not_assessed, and drops verdicts for BCs not in the report.
    Returns entries in report order.

    Accepts both new-style dicts with 'verdict' and old-style with 'affects'
    (backward compat for reports persisted before S3).
    """
    if not all_bc_names:
        return []
    name_lower = {n.lower(): n for n in all_bc_names}
    matched: dict[str, dict] = {}
    for v in bc_verdicts_raw or []:
        raw_bc = str(v.get("bc", "")).strip()
        if not raw_bc:
            continue
        raw_lower = raw_bc.lower()
        if raw_lower in name_lower:
            canonical: Optional[str] = name_lower[raw_lower]
        else:
            canonical = None
            best_len = 0
            for lname, cname in name_lower.items():
                if raw_lower in lname or lname in raw_lower:
                    match_len = min(len(raw_lower), len(lname))
                    if match_len > best_len:
                        best_len = match_len
                        canonical = cname
        if canonical and canonical not in matched:
            # Accept new-style 'verdict' or old-style 'affects' (backward compat).
            if "verdict" in v:
                entry: dict = {
                    "bc": canonical,
                    "verdict": str(v["verdict"]),
                    "reason": str(v.get("reason", "")),
                }
                for opt in ("action", "when", "user_question", "config_fix"):
                    if v.get(opt):
                        entry[opt] = v[opt]
            else:
                entry = {
                    "bc": canonical,
                    "verdict": _AFFECTS_TO_VERDICT.get(
                        str(v.get("affects", "unknown")), "user_check"
                    ),
                    "reason": str(v.get("reason", "")),
                }
            matched[canonical] = entry
    result = []
    for name in all_bc_names:
        if name in matched:
            result.append(matched[name])
        else:
            result.append(
                {"bc": name, "verdict": "not_assessed", "reason": "not assessed"}
            )
    return result


def _is_dev_flag_no_action(flag: Any, flag_verdicts: list[dict]) -> bool:
    """Return True when a flag is developer-audience with a no_action verdict.

    Dev flags with no_action are suppressed from the card's screening_flags list
    because the custom-component scan confirmed no installed integration uses that API.
    """
    if getattr(flag, "audience", "user") != "developer":
        return False
    # Look up this flag's verdict in the scan results.
    change = flag.change
    for v in flag_verdicts:
        if v.get("flag") == change:
            return v.get("verdict") == "no_action"
    # No verdict yet (scan skipped or ssh unavailable) → show the flag.
    return False


def _user_flag_verdict(flag: Any, flag_verdicts: list[dict]) -> Optional[str]:
    """Return the YAML-scan verdict for a user-audience flag, or None if no verdict."""
    if getattr(flag, "audience", "user") != "user":
        return None
    change = flag.change
    for v in flag_verdicts:
        if v.get("flag") == change:
            return v.get("verdict")
    return None


def _include_screening_flag(flag: Any, flag_verdicts: list[dict]) -> bool:
    """Return True when this screening flag should appear on the update card.

    Developer flags: shown when the custom-component scan found a hit (or no scan ran).
    User flags: always shown for user_check verdict; always hidden for no_action verdict;
    severity filter (high/medium) when no YAML-scan verdict is available.
    """
    audience = getattr(flag, "audience", "user")
    if audience == "developer":
        return flag.severity in ("high", "medium") and not _is_dev_flag_no_action(
            flag, flag_verdicts
        )
    # user audience
    verdict = _user_flag_verdict(flag, flag_verdicts)
    if verdict == "user_check":
        return True
    if verdict == "no_action":
        return False
    return flag.severity in ("high", "medium")


def _normalize_flag_verdicts(
    flag_verdicts_raw: Optional[list],
    all_flag_changes: list[str],
) -> list[dict]:
    """Normalise LLM flag_verdicts against canonical flag change texts.

    Fuzzy-matches each raw verdict to a canonical change text, fills missing
    flags as unknown, and drops verdicts for flags not in the report.
    Returns entries in report order.
    """
    if not all_flag_changes:
        return []
    change_lower = {c.lower(): c for c in all_flag_changes}
    matched: dict[str, dict] = {}
    for v in flag_verdicts_raw or []:
        raw_flag = str(v.get("flag", "")).strip()
        if not raw_flag:
            continue
        raw_lower = raw_flag.lower()
        if raw_lower in change_lower:
            canonical: Optional[str] = change_lower[raw_lower]
        else:
            canonical = None
            best_len = 0
            for lname, cname in change_lower.items():
                if raw_lower in lname or lname in raw_lower:
                    match_len = min(len(raw_lower), len(lname))
                    if match_len > best_len:
                        best_len = match_len
                        canonical = cname
        if canonical and canonical not in matched:
            matched[canonical] = {
                "flag": canonical,
                "affects": str(v.get("affects", "unknown")),
                "reason": str(v.get("reason", "")),
            }
    result = []
    for change in all_flag_changes:
        if change in matched:
            result.append(matched[change])
        else:
            result.append(
                {"flag": change, "affects": "unknown", "reason": "not assessed"}
            )
    return result


def _derive_instance_impact(
    bc_verdicts: list[dict],
    flag_verdicts: Optional[list[dict]] = None,
) -> str:
    """Derive instance_impact from normalised bc_verdicts.

    Flags are informational only and never raise impact (ADR 056 S3).

    New verdict semantics (S3/S6):
    - action_needed + before_update (or no when) → high
    - action_needed + after_update only → low
    - user_check or not_assessed only → low
    - all no_action/heads_up → none
    - heads_up: visible change but no action required → treated as no_action for impact

    Old verdict semantics (backward compat via affects field):
    - yes → high, unknown → low, no → none
    """
    has_before = False
    has_after_only = False
    has_user_check = False
    for v in bc_verdicts:
        verdict = v.get("verdict")
        if verdict == "action_needed":
            when = v.get("when")
            if when == "after_update":
                has_after_only = True
            else:
                has_before = True  # before_update or unspecified — conservative
        elif verdict in ("user_check", "not_assessed"):
            has_user_check = True
        # heads_up: visible but no action — no impact raise
    if has_before:
        return "high"
    if has_after_only:
        return "low"
    if has_user_check:
        return "low"
    return "none"


def _derive_recommendation(bc_verdicts: list[dict]) -> str:
    """Derive a human-readable recommendation from normalised bc_verdicts."""
    has_before = any(
        v.get("verdict") == "action_needed" and v.get("when") != "after_update"
        for v in bc_verdicts
    )
    has_after = any(
        v.get("verdict") == "action_needed" and v.get("when") == "after_update"
        for v in bc_verdicts
    )
    has_user_check = any(
        v.get("verdict") in ("user_check", "not_assessed") for v in bc_verdicts
    )
    if has_before:
        return "Fix before updating — see breaking changes below."
    if has_after:
        return "Update, then follow up on action items."
    if has_user_check:
        return "Check the items below before deciding to update."
    return "Safe to update."


def _update_card_is_pending(suppression_key: str, db_path: str) -> bool:
    """Return True when a HITL update card for *suppression_key* is awaiting a decision.

    A card is pending when: send_count > 0 AND last_action IS NULL AND resolved_at IS NULL.
    This is used to block auto-apply when the user has already been presented with a card
    and hasn't responded yet.
    """
    try:
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT send_count, last_action, resolved_at"
                " FROM hitl_suppression WHERE card_key = ?",
                (suppression_key,),
            ).fetchone()
        return row is not None and row[0] > 0 and row[1] is None and row[2] is None
    except sqlite3.OperationalError:
        return False


def _suppression_is_approved(key: str, analyzed_key: str, db_path: str) -> bool:
    """Return True only when THIS version's approval is still active.

    Both conditions must hold:
    - The update:<entity> row has last_action='approved' AND resolved_at IS NULL.
    - An update_analyzed:<entity>:<version> row exists with resolved_at IS NULL.
      dashboard.approve() writes this key, so its presence proves the approval was
      for the same version currently under analysis.
    """
    try:
        with sqlite3.connect(db_path) as conn:
            base = conn.execute(
                "SELECT last_action, resolved_at FROM hitl_suppression WHERE card_key = ?",
                (key,),
            ).fetchone()
            if base is None or base[0] != "approved" or base[1] is not None:
                return False
            analyzed = conn.execute(
                "SELECT resolved_at FROM hitl_suppression WHERE card_key = ?",
                (analyzed_key,),
            ).fetchone()
            return analyzed is not None and analyzed[0] is None
    except sqlite3.OperationalError:
        return False


class ToolExecutor:
    """Executes tool calls on behalf of AgentLoop.

    ha_ssh_client and nax_ssh_client may be the same object when NetAlertX
    runs as a supervisor add-on on the same HA host.
    """

    def __init__(
        self,
        ha_ssh_client: "SSHClientProtocol",
        gate: "AutonomyGate",
        notifier: "NotifierProtocol",
        nax_ssh_client: Optional["SSHClientProtocol"] = None,
        netalertx_api_client: Optional["NetAlertXAPIClient"] = None,
        netalertx_container_name: str = "netalertx",
        ha_ws_client: Optional["HAWebSocketClientProtocol"] = None,
        ha_rest_client: Optional["HARestClientProtocol"] = None,
        knowledge_store: Optional["KnowledgeStoreClientProtocol"] = None,
        db_path: Optional[str] = None,
        llm_client: Optional["LLMClientProtocol"] = None,
        pending_repair_issue: Optional[Any] = None,
        pending_notification: Optional[dict] = None,
        post_update_ssh_client: Optional["SSHClientProtocol"] = None,
    ) -> None:
        self._ha_ssh = ha_ssh_client
        # Used only by finish_repair_issue's post-update auto-reboot/restart.
        # Lets a repair investigation keep an inert ha_ssh_client for its general
        # tools while still being able to execute the pre-approved restart (#846).
        self._post_update_ssh = post_update_ssh_client or ha_ssh_client
        self._nax_ssh = nax_ssh_client
        self._gate = gate
        self._notifier = notifier
        self._api = netalertx_api_client
        self._container = netalertx_container_name
        self._ws_client = ha_ws_client
        self._rest_client = ha_rest_client
        self._knowledge_store = knowledge_store
        # Resolve from module-level DB_PATH (not a cached default arg) so that
        # monkeypatching tool_executor.DB_PATH in tests takes effect.
        self._db_path = db_path if db_path is not None else DB_PATH
        self._llm_client = llm_client
        self._apply_fix_used = False
        self._pending_patch: dict[str, str] = {}
        self._sandbox_passed: bool = False
        self._sandbox_output: str = ""
        self._dynamic_tools: dict[str, Callable[..., Any]] = {}
        self._ha_profile: Optional["HAEnvironmentProfile"] = None
        self._pending_repair_issue = pending_repair_issue
        self._pending_notification = pending_notification
        # Sensor statistics repair group; read by _finish_sensor_stats.
        self._pending_sensor_stats_issues: list[Any] = []
        self._pending_sensor_stats_group_key: str = ""
        # statistic_id → evidence hint + stored unit (#1437).
        self._pending_sensor_stats_hints: dict[str, dict] = {}
        # Recurring log error under investigation (#1132); read by finish_log_investigation.
        self._pending_log_error: Optional[dict] = None
        self._pending_update_status: Optional[Any] = None
        self._host_health_finding: Optional[Any] = None
        self._device_availability_finding: Optional[Any] = None
        self._unmapped_device_ids: list[str] = []
        self._pending_auto_apply: bool = False
        # Advisory line for the card sent when auto-apply is blocked (#976).
        self._auto_apply_advisory: str = ""
        self._release_notes_completeness: str = (
            "none"  # "none" | "incomplete" | "complete"
        )
        self._installed_bc_found: bool = False
        # Accumulated across screening batch sessions; consumed by _get_update_release_notes
        self._screening_flags: list[dict] = []
        self._screening_highlights: list[dict] = []
        self._screening_complete: bool = False
        # Set by the Core report short-circuit when notes are complete but the
        # screening pass was partial: (batches_done, batches_total), either may be
        # None for pre-#1148 reports.  Reset per loop like the completeness flag.
        self._screening_gap: Optional[tuple[Optional[int], Optional[int]]] = None
        # Domains that could not be screened even after split-and-retry.
        self._screening_unscreened_domains: list[str] = []
        # Fallback card highlights ("domain: feature") from the Core report.
        self._report_highlights: list[str] = []
        # Blog URL from CoreReleaseReport (populated when report is loaded); persists
        # across inner loops so _finish_update_analysis can stamp it on the card payload.
        self._core_report_blog_url: Optional[str] = None
        # Report whose digest the update manager put in the initial context; reset()
        # re-adopts it so the notes state survives the loop's session reset (#1219).
        self._preinjected_core_report: Optional[Any] = None
        # Full CoreReleaseReport (populated when report is loaded); used by
        # _finish_update_analysis to normalise bc_verdicts.
        self._core_release_report: Optional[Any] = None
        # Per-BC assessment verdicts accumulated across the BC assessment pass.
        # Keyed by canonical BC name; each value: {bc, affects, reason, config_fix?}.
        # Persists across inner loops (like screening state) — not reset per loop.
        self._bc_assessments: dict[str, dict] = {}
        # Set when any BC assessment session fails twice; triggers card prefix.
        self._bc_assessment_gap: bool = False
        # Name of the BC currently being assessed (set before each assessment loop).
        self._current_bc_name: Optional[str] = None
        # BCEvidence of the BC being assessed; None when no evidence was built.
        # finish_bc_assessment checks an action_needed verdict against it (#1223).
        self._current_bc_evidence: Optional[Any] = None
        # Why the last finish_bc_assessment call was rejected as ungrounded; the
        # update manager puts it in the retry session's context.
        self._bc_rejection_note: str = ""
        # Per-dependency pueo_impact verdicts (#1235).
        self._pueo_verdicts: dict[str, dict] = {}
        # Dependency term currently being assessed by finish_pueo_impact.
        self._current_pueo_dependency: str = ""
        # Snippets for the current pueo_impact session; quote must appear in one.
        self._current_pueo_snippets: list[str] = []
        # Why the last finish_pueo_impact call was rejected; put in retry context.
        self._pueo_rejection_note: str = ""
        self._lovelace_suspicious: list[str] = []
        # entity_id → list of EntityReplacement, pre-fetched by lovelace monitor
        self._lovelace_replacements: dict[str, list] = {}
        self._event_subscriber: Optional[Any] = None
        # Per-session KB tracking (reset in reset())
        self._query_knowledge_had_results: bool = False
        # Per-session runbook usage tracking: strategy_ids seen in pre-inject or query_knowledge
        self._injected_strategy_ids: set[str] = set()
        # Chunk ids that were pre-injected into initial_context by AgentLoop.
        # _query_knowledge replaces any of these with "(already in your context: <id>)".
        self._pre_injected_chunk_ids: set[str] = set()
        # Declared by the model in a finish_* terminal tool call (strategy_id or "none")
        self._declared_runbook_id: Optional[str] = None
        # Entry IDs the model declared it applied, from entries_applied in a finish_* call.
        # In-flight only: used for precise failure blame, not persisted to session_outcomes.
        self._entries_applied: Optional[list[str]] = None
        # Episode ID for the current AgentLoop run (set via set_episode_id before each run)
        self._episode_id: str = ""
        # Session signature (set via set_signature before each run; stamped on memory rows)
        self._session_signature: str = ""
        # Session subject key (set via set_subject_key before each run; stamped on facts)
        self._subject_key: str = ""
        # Set to True when the session sends a HITL card carrying its episode_id; the
        # user's verdict on that card (or its executor) verifies the session (ADR 046).
        # AgentLoop._enqueue_distillation checks this to decide whether to auto-verify.
        self._hitl_card_queued: bool = False
        # True when reload_integration or call_service actually executed this session
        # (not just queued for approval).  Used by device_availability to record whether
        # Pueo took action on a device so recurrence can distinguish explained outages
        # from ones that needed intervention.
        self._pueo_acted: bool = False
        # nid of the last HITL card sent this session (actionable or informational).
        # Stored on session_outcomes.card_id so the sweep holds the row while it is open.
        self._hitl_card_id: Optional[str] = None
        # Successful fetch_url bodies this session, keyed by URL; a repeat is answered
        # from here instead of re-fetching (#945).
        self._fetched_urls: dict[str, str] = {}
        # (tool name, output) of each successful call this session; remember() in an
        # automated session must be grounded in one of these (#993).
        self._session_outputs: list[tuple[str, str]] = []
        # Board context fetched deterministically for OS updates (#1257).
        # Keys: board (str), kernel (str), raw_cpe (str).
        self._os_board_ctx: Optional[dict] = None
        # Per-session cache for domain-filtered read_logs calls: maps
        # (domain, log_source) → (call_number, filtered_output).  When a later call
        # produces identical filtered output, we return a short "same as call N" notice
        # instead of repeating the full text and spending a budget step on it.
        self._read_logs_domain_cache: dict[tuple[str, str], tuple[int, str]] = {}
        self._read_logs_call_num: int = 0
        # Security alert that triggered the update analysis (ADR 060); stamped on card.
        self._security_alert: Optional[dict] = None

    def reset(self) -> None:
        """Reset per-loop state. Called by AgentLoop before each run()."""
        self._apply_fix_used = False
        self._pending_patch = {}
        self._sandbox_passed = False
        self._sandbox_output = ""
        self._query_knowledge_had_results = False
        self._injected_strategy_ids = set()
        self._pre_injected_chunk_ids = set()
        self._declared_runbook_id = None
        self._entries_applied = None
        self._episode_id = ""
        self._session_signature = ""
        self._subject_key = ""
        self._hitl_card_queued = False
        self._pueo_acted = False
        self._hitl_card_id = None
        self._fetched_urls = {}
        self._session_outputs = []
        self._read_logs_domain_cache = {}
        self._read_logs_call_num = 0
        self._release_notes_completeness = "none"
        self._installed_bc_found = False
        self._screening_gap = None
        self._screening_unscreened_domains = []
        self._report_highlights = []
        if self._preinjected_core_report is not None:
            self.adopt_core_release_report(self._preinjected_core_report)
        # Screening state is accumulated across batch loops; not reset here.
        # _dynamic_tools intentionally not reset — registered tools persist across loops

    def _mark_card_queued(self, nid: str) -> None:
        """Record that this session's verification waits on HITL card *nid* (ADR 046)."""
        self._hitl_card_queued = True
        self._hitl_card_id = nid

    def register_dynamic_tool(self, name: str, fn: "Callable[..., Any]") -> None:
        """Register a user-approved dynamic tool callable by name."""
        self._dynamic_tools[name] = fn

    @property
    def ha_profile(self) -> "Optional[HAEnvironmentProfile]":
        return self._ha_profile

    def set_ha_profile(self, profile: "HAEnvironmentProfile") -> None:
        """Cache the HA environment profile so get_ha_profile tool can return it."""
        self._ha_profile = profile

    def get_ha_profile_summary(self) -> str:
        """Return a compact text summary of the cached HA profile for pre-injection."""
        from utils.ha.ha_environment import format_profile_summary

        return format_profile_summary(self._ha_profile)

    def set_ws_client(self, client: "HAWebSocketClientProtocol") -> None:
        """Inject the HA WebSocket client after construction (HA_API_TOKEN may not be
        available at executor creation time). Called from main.py once the client exists.
        """
        self._ws_client = client

    def set_rest_client(self, client: "HARestClientProtocol") -> None:
        """Inject the HA REST client after construction. Called from main.py once the
        client exists. Mirrors set_ws_client.
        """
        self._rest_client = client

    def set_event_subscriber(self, subscriber: Any) -> None:
        """Inject the HA event subscriber after construction."""
        self._event_subscriber = subscriber

    def set_update_status(self, update_status: Any) -> None:
        """Store the pending UpdateStatus so finish_update_analysis can create the card."""
        self._pending_update_status = update_status

    def set_os_board_context(self, ctx: dict) -> None:
        """Store board/kernel info fetched for an OS update (#1257)."""
        self._os_board_ctx = ctx

    def set_security_alert(self, alert: Optional[dict]) -> None:
        """Store the security alert that triggered this update analysis (ADR 060)."""
        self._security_alert = alert

    def _derive_os_applicability(self) -> dict:
        """Derive code-based OS applicability from board context + fetched notes."""
        ctx = self._os_board_ctx
        if not ctx:
            return {}
        board = ctx.get("board", "")
        kernel = ctx.get("kernel", "")
        if not board:
            return {}
        # Collect any release notes text from session outputs.
        notes = ""
        for tool_name, output in self._session_outputs:
            if tool_name in ("get_update_release_notes", "fetch_url"):
                notes += "\n" + output
        if not notes:
            return {
                "board": board,
                "kernel": kernel,
                "applies": "unknown",
                "reason": "Release notes not fetched during this session.",
                "board_sections": [],
                "other_board_sections": [],
            }
        try:
            from utils.ha.os_applicability import os_release_applicability

            result = os_release_applicability(notes, board)
            result["board"] = board
            result["kernel"] = kernel
            return result
        except Exception:  # nosec B110
            return {"board": board, "kernel": kernel, "applies": "unknown"}

    def set_lovelace_suspicious(self, entity_ids: list[str]) -> None:
        """Store entity IDs under investigation so _finish_lovelace_investigation can
        write benign suppression records when findings is empty."""
        self._lovelace_suspicious = list(entity_ids)

    def set_lovelace_replacements(self, replacements: dict[str, list]) -> None:
        """Store pre-fetched replacement candidates keyed by stale entity_id."""
        self._lovelace_replacements = dict(replacements)

    def set_pending_sensor_stats(self, group_key: str, issues: list) -> None:
        """Store the sensor stats group so _finish_sensor_stats can build the card."""
        self._pending_sensor_stats_group_key = group_key
        self._pending_sensor_stats_issues = list(issues)

    def set_sensor_stats_hints(self, hints: dict[str, dict]) -> None:
        """Store per-statistic evidence hints so metadata_fixes can be checked."""
        self._pending_sensor_stats_hints = dict(hints)

    def set_pending_log_error(self, error: dict) -> None:
        """Store the recurring log error so finish_log_investigation can build the card.

        Keys: ``fp`` (recurrence hash), ``logger``, ``exc_class``, ``count``,
        ``window_days``, ``error_block``.
        """
        self._pending_log_error = error

    def set_host_health_finding(self, finding: Any) -> None:
        """Store the HostHealthFinding so _finish_host_health can build the card."""
        self._host_health_finding = finding

    def set_device_availability_finding(self, finding: Any) -> None:
        """Store the OfflineFinding so _finish_device_availability can build the card."""
        self._device_availability_finding = finding

    def set_unmapped_device_ids(self, ids: list) -> None:
        """Store HA device IDs that were unmapped in the presence context."""
        self._unmapped_device_ids = list(ids)

    def set_episode_id(self, episode_id: str) -> None:
        """Set the current AgentLoop episode ID so finish_* cards can include it."""
        self._episode_id = episode_id

    def set_signature(self, signature: str) -> None:
        """Set the current session signature so remember() can stamp it on memory rows."""
        self._session_signature = signature

    def set_subject_key(self, subject_key: str) -> None:
        """Set the current session subject key so remember() can stamp it on memory rows."""
        self._subject_key = subject_key

    # Recorded outputs kept per session for remember() grounding.
    _MAX_SESSION_OUTPUTS = 60

    async def execute(self, tool_call: ToolCall) -> ToolResult:
        result = await self._execute_tool(tool_call)
        if result.success and result.output and tool_call.name != "remember":
            self._session_outputs.append((tool_call.name, result.output))
            del self._session_outputs[: -self._MAX_SESSION_OUTPUTS]
        return result

    async def _execute_tool(self, tool_call: ToolCall) -> ToolResult:
        args = tool_call.arguments
        name = tool_call.name
        log.info("tool_execute", tool=name)
        log.debug(
            "tool_execute_args",
            tool=name,
            tool_args={k: str(v)[:200] for k, v in (args or {}).items()},
        )
        try:
            if name == "read_config":
                return await self._read_config(args.get("path", CONFIG_REMOTE_PATH))
            if name == "read_logs":
                return await self._read_logs(
                    _coerce_int(args.get("lines"), 100),
                    args.get("log_source", "ha_core"),
                    args.get("addon_slug"),
                    args.get("domain"),
                )
            if name == "list_log_sources":
                return await self._list_log_sources()
            if name == "run_ha_command":
                return await self._run_ha_command(
                    args.get("command", ""), args.get("reason", "")
                )
            if name == "trigger_backup":
                return await self._trigger_backup()
            if name == "read_file":
                return await self._read_file(args.get("path", ""))
            if name == "query_netalertx":
                return await self._query_netalertx(args.get("query_type", "health"))
            if name == "get_network_presence":
                return await self._get_network_presence(args.get("identifier", ""))
            if name == "apply_fix":
                return await self._apply_fix(
                    args.get("yaml_content", ""),
                    args.get("description", ""),
                )
            if name == "verify_fix":
                return await self._verify_fix()
            if name == "finish_repair":
                self._capture_declared_runbook(args)
                return ToolResult(
                    tool_name="finish_repair",
                    success=True,
                    output=args.get("summary", "Repair complete"),
                )
            if name == "finish_chat":
                self._capture_declared_runbook(args)
                return ToolResult(
                    tool_name="finish_chat",
                    success=True,
                    output=args.get("summary", ""),
                )
            if name == "finish_investigation":
                self._capture_declared_runbook(args)
                return ToolResult(
                    tool_name="finish_investigation",
                    success=True,
                    output=args.get("summary", "Investigation complete"),
                )
            if name == "query_knowledge":
                return await self._query_knowledge(
                    args.get("query", ""),
                    integration_filter=args.get("integration_filter"),
                    query_type=args.get("query_type"),
                    ha_version=args.get("ha_version"),
                )
            if name == "remember":
                if self._requires_grounded_memory():
                    return await self._remember_grounded(
                        args.get("key", ""),
                        args.get("content", ""),
                        args.get("evidence_tool", ""),
                    )
                return await self._remember(
                    args.get("key", ""),
                    args.get("content", ""),
                    args.get("source", "agent"),
                )
            if name == "recall":
                return await self._recall(args.get("query", ""))
            if name == "get_ha_profile":
                return await self._get_ha_profile(field=args.get("field"))
            if name == "search_integrations":
                return await self._search_integrations(args.get("query", ""))
            if name == "get_entity_history":
                return await self._get_entity_history(
                    args.get("entity_id", ""),
                    float(args.get("hours", 6)),
                )
            if name == "get_logbook":
                return await self._get_logbook(
                    args.get("entity_id", ""),
                    float(args.get("hours", 6)),
                )
            if name == "render_ha_template":
                return await self._render_ha_template(args.get("template", ""))
            if name == "get_system_error_log":
                return await self._get_system_error_log(
                    level=str(args.get("level", "ERROR")),
                    limit=_coerce_int(args.get("limit"), 20),
                    logger_filter=args.get("logger_filter") or None,
                )
            if name == "get_area_layout":
                return await self._get_area_layout(args.get("area") or None)
            if name == "get_automation_traces":
                return await self._get_automation_traces(
                    entity_id=args.get("entity_id", ""),
                    run_id=args.get("run_id") or None,
                )
            if name == "get_integration_diagnostics":
                return await self._get_integration_diagnostics(
                    args.get("domain_or_entry_id", "")
                )
            if name == "reload_integration":
                return await self._reload_integration(
                    domain_or_entry_id=args.get("domain_or_entry_id", ""),
                    reason=args.get("reason", ""),
                )
            if name == "call_service":
                return await self._call_service(
                    domain=args.get("domain", ""),
                    service=args.get("service", ""),
                    data=args.get("data") or {},
                    target=args.get("target") or {},
                    reason=args.get("reason", ""),
                )
            if name == "propose_automation":
                return await self._propose_automation(
                    alias=args.get("alias", ""),
                    description=args.get("description", ""),
                    mode=args.get("mode", "single"),
                    trigger=args.get("trigger") or [],
                    condition=args.get("condition") or [],
                    action=args.get("action") or [],
                )
            if name == "get_recent_events":
                return await self._get_recent_events(
                    event_type=args.get("event_type") or None,
                    entity_id=args.get("entity_id") or None,
                    limit=_coerce_int(args.get("limit"), 20),
                )
            if name == "get_disk_usage":
                return await self._get_disk_usage()
            if name == "get_ollama_status":
                return await self._get_ollama_status()
            if name == "fetch_ha_docs":
                return await self._fetch_ha_docs(
                    args.get("domain", ""), args.get("filename", "")
                )
            if name == "fetch_url":
                return await self._fetch_url(args.get("url", ""))
            if name == "search_ha_docs":
                return await self._search_ha_docs(args.get("query", ""))
            if name == "read_source":
                return await self._read_source(args.get("path", ""))
            if name == "propose_patch":
                return await self._propose_patch(
                    args.get("path", ""), args.get("content", "")
                )
            if name == "sandbox_code":
                return await self._sandbox_code(args.get("description", ""))
            if name == "add_tool":
                return await self._add_tool(
                    args.get("name", ""),
                    args.get("description", ""),
                    args.get("parameters_schema", ""),
                    args.get("code", ""),
                )
            if name == "open_pr":
                return await self._open_pr(
                    args.get("title", ""),
                    args.get("reason", ""),
                    args.get("branch_name"),
                )
            if name == "investigate_device":
                return await self._investigate_device(args.get("ip", ""))
            if name == "get_dashboard_entity_health":
                return await self._get_dashboard_entity_health(
                    args.get("dashboard"), args.get("view")
                )
            if name == "get_dashboard_config":
                return await self._get_dashboard_config(
                    args.get("dashboard"), args.get("view")
                )
            if name == "propose_dashboard_edit":
                return await self._propose_dashboard_edit(
                    dashboard=args.get("dashboard"),
                    old_entity_id=args.get("old_entity_id", ""),
                    new_entity_id=args.get("new_entity_id") or None,
                    reason=args.get("reason", ""),
                    was_switch_as_x=bool(args.get("was_switch_as_x", False)),
                )
            if name == "execute_local_python":
                return await self._execute_local_python(
                    args.get("code", ""), args.get("description", "")
                )
            if name == "switch_model":
                return await self._switch_model(args.get("model_name"))
            if name == "restart_netalertx":
                return await self._restart_netalertx()
            if name == "read_netalertx_conf":
                return await self._read_netalertx_conf()
            if name == "rewrite_netalertx_conf":
                return await self._rewrite_netalertx_conf(args.get("overrides", {}))
            if name == "read_pueo_log":
                return await self._read_pueo_log(
                    _coerce_int(args.get("lines"), 100),
                    args.get("level"),
                    args.get("filename", "pueo.log"),
                    args.get("after"),
                    args.get("before"),
                )
            if name == "search_log":
                return await self._search_log(
                    args.get("log_name", "pueo"),
                    args.get("pattern", ""),
                    _coerce_int(args.get("context_lines"), 2),
                    _coerce_int(args.get("max_matches"), 20),
                    args.get("addon_slug"),
                )
            if name == "summarize_log_window":
                return await self._summarize_log_window(
                    args.get("log_name", "pueo"),
                    args.get("after", ""),
                    args.get("before", ""),
                )
            if name == "request_escalation":
                return await self._request_escalation(
                    args.get("reason", ""),
                    args.get("current_hypothesis", ""),
                )
            if name == "finish_installer_diagnosis":
                return ToolResult(
                    tool_name="finish_installer_diagnosis",
                    success=True,
                    output=args.get("summary", "Installer diagnosis complete"),
                )
            if name == "finish_health_diagnosis":
                return ToolResult(
                    tool_name="finish_health_diagnosis",
                    success=True,
                    output=args.get("summary", "Health diagnosis complete"),
                )
            if name == "finish_diagnosis":
                return ToolResult(
                    tool_name="finish_diagnosis",
                    success=True,
                    output="Config diagnosis complete",
                )
            if name == "finish_impact_analysis":
                return ToolResult(
                    tool_name="finish_impact_analysis",
                    success=True,
                    output=args.get("summary", "Impact analysis complete"),
                )
            if name == "check_entity_status":
                return await self._check_entity_status(args.get("entity_id", ""))
            if name == "get_config_entries_all":
                return await self._get_config_entries_all()
            if name == "get_ha_components":
                return await self._get_ha_components()
            if name == "get_spook_issues":
                return await self._get_spook_issues()
            if name == "get_sentinel_issues":
                return await self._get_sentinel_issues()
            if name == "get_statistics":
                return await self._get_statistics(
                    statistic_ids=args.get("statistic_ids", []),
                    start_time=args.get("start_time", ""),
                    end_time=args.get("end_time") or None,
                    period=args.get("period", "hour"),
                    types=args.get("types", ["mean"]),
                    units=args.get("units") or None,
                )
            if name == "finish_lovelace_investigation":
                self._capture_declared_runbook(args)
                return await self._finish_lovelace_investigation(
                    args.get("findings", []),
                    verification_question=args.get("verification_question"),
                    fact_if_yes=args.get("fact_if_yes"),
                )
            if name == "finish_repair_issue":
                self._capture_declared_runbook(args)
                return await self._finish_repair_issue(
                    human_explanation=args.get("human_explanation", ""),
                    recommended_action=args.get("recommended_action", ""),
                    requires_hitl=bool(args.get("requires_hitl", True)),
                    action=args.get("action", "dismiss"),
                    verification_question=args.get("verification_question"),
                    fact_if_yes=args.get("fact_if_yes"),
                )
            if name == "finish_sensor_stats":
                self._capture_declared_runbook(args)
                return await self._finish_sensor_stats(
                    explanation=args.get("explanation", ""),
                    root_cause=args.get("root_cause", ""),
                    options=args.get("options") or [],
                    requires_hitl=bool(args.get("requires_hitl", True)),
                    metadata_fixes=args.get("metadata_fixes") or [],
                )
            if name == "finish_notification_investigation":
                self._capture_declared_runbook(args)
                return await self._finish_notification_investigation(
                    human_explanation=args.get("human_explanation", ""),
                    recommended_action=args.get("recommended_action", ""),
                    requires_hitl=bool(args.get("requires_hitl", True)),
                    severity_override=args.get("severity_override"),
                    dismiss_now=bool(args.get("dismiss_now", False)),
                    verification_question=args.get("verification_question"),
                    fact_if_yes=args.get("fact_if_yes"),
                )
            if name == "finish_log_investigation":
                self._capture_declared_runbook(args)
                return await self._finish_log_investigation(
                    human_explanation=args.get("human_explanation", ""),
                    recommended_action=args.get("recommended_action", ""),
                    requires_hitl=bool(args.get("requires_hitl", True)),
                    verification_question=args.get("verification_question"),
                    fact_if_yes=args.get("fact_if_yes"),
                )
            if name == "finish_change_screening":
                return self._finish_change_screening(
                    flagged=args.get("flagged") or [],
                    highlights=args.get("highlights") or [],
                    batch_complete=bool(args.get("batch_complete", True)),
                )
            if name == "finish_bc_assessment":
                _bc_known = {
                    "verdict",
                    "reason",
                    "action",
                    "when",
                    "user_question",
                    "config_fix",
                    "affects",
                }
                return self._finish_bc_assessment(
                    verdict=args.get("verdict"),
                    reason=args.get("reason", ""),
                    action=args.get("action"),
                    when=args.get("when"),
                    user_question=args.get("user_question"),
                    config_fix=args.get("config_fix"),
                    affects=args.get("affects"),
                    **{k: v for k, v in args.items() if k not in _bc_known},
                )
            if name == "finish_pueo_impact":
                _verdict = args.get("verdict")
                # Recover when the model embeds the verdict as the value of a
                # malformed key (e.g. "some text<tool_call>verdict": "no_impact").
                # Scan all values; use the match only when exactly one valid
                # verdict appears, so we never guess from ambiguous output.
                if str(_verdict or "") not in {
                    "breaks_pueo",
                    "no_impact",
                    "dev_check",
                }:
                    _VALID = {"breaks_pueo", "no_impact", "dev_check"}
                    _found = [v for v in args.values() if v in _VALID]
                    if len(_found) == 1:
                        log.warning(
                            "pueo_impact_verdict_recovered",
                            original_verdict=str(_verdict or ""),
                            recovered=_found[0],
                        )
                        _verdict = _found[0]
                return self._finish_pueo_impact(
                    verdict=_verdict,
                    quote=args.get("quote", ""),
                    reason=args.get("reason", ""),
                    **{
                        k: v
                        for k, v in args.items()
                        if k not in {"verdict", "quote", "reason"}
                    },
                )
            if name == "get_device_info":
                return await self._get_device_info(args.get("ip", ""))
            if name == "dismiss_notification":
                return await self._dismiss_notification(args.get("notification_id", ""))
            if name == "resolve_hitl_card":
                return await self._resolve_hitl_card(args.get("card_key", ""))
            if name == "get_update_release_notes":
                return await self._get_update_release_notes(
                    args.get("target_version", "")
                )
            if name == "get_pueo_command_catalog":
                return await self._get_pueo_command_catalog()
            if name == "check_config_against_breaking_change":
                return await self._check_config_against_breaking_change(
                    config_key=args.get("config_key", ""),
                    breaking_change_desc=args.get("breaking_change_desc", ""),
                )
            if name == "check_automation_references":
                return await self._check_automation_references(
                    pattern=args.get("pattern", ""),
                    breaking_change_desc=args.get("breaking_change_desc", ""),
                )
            if name == "finish_update_analysis":
                self._capture_declared_runbook(args)
                return await self._finish_update_analysis(
                    safe_to_update=bool(args.get("safe_to_update", True)),
                    breaking_changes=args.get("breaking_changes", []),
                    affected_config_keys=args.get("affected_config_keys", []),
                    pueo_command_risks=args.get("pueo_command_risks", []),
                    recommendation=args.get("recommendation", ""),
                    instance_impact=args.get("instance_impact", "none"),
                    proposed_config_fixes=args.get("proposed_config_fixes", []),
                    create_hitl_card=bool(args.get("create_hitl_card", True)),
                    prerequisites=args.get("prerequisites"),
                    deprecations=args.get("deprecations"),
                    new_features=args.get("new_features"),
                    risk_score=args.get("risk_score"),
                    confidence=args.get("confidence"),
                    verification_question=args.get("verification_question"),
                    highlights=args.get("highlights"),
                    bc_verdicts=args.get("bc_verdicts"),
                    flag_verdicts=args.get("flag_verdicts"),
                )
            if name == "finish_host_health":
                self._capture_declared_runbook(args)
                return await self._finish_host_health(
                    summary=args.get("summary", ""),
                    root_cause=args.get("root_cause", ""),
                    outcome=args.get("outcome", "needs_action"),
                    recommended_actions=args.get("recommended_actions", []),
                    verification_question=args.get("verification_question"),
                    fact_if_yes=args.get("fact_if_yes"),
                    prediction=args.get("prediction"),
                )
            if name == "finish_device_availability":
                self._capture_declared_runbook(args)
                return await self._finish_device_availability(
                    summary=args.get("summary", ""),
                    root_cause=args.get("root_cause", ""),
                    outcome=args.get("outcome", "needs_action"),
                    recommended_actions=args.get("recommended_actions", []),
                    verification_question=args.get("verification_question"),
                    fact_if_yes=args.get("fact_if_yes"),
                    prediction=args.get("prediction"),
                )
            if name == "finish_setup_plan":
                self._capture_declared_runbook(args)
                return await self._finish_setup_plan(args)
            if name == "inspect_custom_integration":
                return await self._inspect_custom_integration(args.get("domain", ""))
            if name == "probe_config_flow":
                return await self._probe_config_flow(args.get("domain", ""))
            if name == "discard_result":
                reason = args.get("reason", "")
                log.info("discard_result", extra={"reason": reason[:200]})
                return ToolResult(
                    tool_name="discard_result",
                    success=True,
                    output=f"Discarded. Reason: {reason}",
                    discard_previous=True,
                )
            if name in self._dynamic_tools:
                result = await self._dynamic_tools[name](args)
                if isinstance(result, ToolResult):
                    return result
                return ToolResult(tool_name=name, success=True, output=str(result))
            return ToolResult(
                tool_name=name,
                success=False,
                output="",
                error=f"Unknown tool: {name!r}",
            )
        except Exception as exc:
            log.error("tool_execute_error", tool=name, error=str(exc))
            log.debug(
                "tool_execute_result", tool=name, output_preview="", success=False
            )
            return ToolResult(tool_name=name, success=False, output="", error=str(exc))

    # ------------------------------------------------------------------
    # HA tools
    # ------------------------------------------------------------------

    async def _read_config(self, path: str) -> ToolResult:
        try:
            content = await self._ha_ssh.read_file(path)
            return ToolResult(tool_name="read_config", success=True, output=content)
        except Exception as exc:
            # asyncssh SFTPNoSuchFile stringifies to the bare path, making it
            # indistinguishable from file content to the LLM. Always include
            # the path and a readable description so the model knows it failed.
            detail = str(exc) or "unknown error"
            if detail.strip() == path.strip():
                detail = "file not found"
            return ToolResult(
                tool_name="read_config",
                success=False,
                output="",
                error=f"could not read {path}: {detail}",
            )

    _HA_LOG_CMDS = {
        "ha_core": "ha core logs --lines {lines}",
        "ha_supervisor": "ha supervisor logs --lines {lines}",
        "ha_os": "ha host logs --lines {lines}",  # HAOS has no `ha os logs`
        "ha_host": "ha host logs --lines {lines}",
        # Tail of the previous boot's journal: why the host went down (#993).
        "ha_host_prev_boot": "ha host logs --boot -1 --lines {lines}",
    }

    async def _read_logs(
        self,
        lines: int,
        log_source: str = "ha_core",
        addon_slug: Optional[str] = None,
        domain: Optional[str] = None,
    ) -> ToolResult:
        lines = min(lines, 500)
        if domain is not None and not _DOMAIN_RE.match(domain):
            return ToolResult(
                tool_name="read_logs",
                success=False,
                output="",
                error=f"Invalid domain: {domain!r} (use an integration domain like 'tuya')",
            )
        # With a domain filter, scan a wider tail so older domain-specific records
        # are not missed, then filter down to the domain's own entries.
        fetch = 3000 if domain else lines
        if log_source == "ha_app":
            if not addon_slug:
                return ToolResult(
                    tool_name="read_logs",
                    success=False,
                    output="",
                    error="addon_slug is required when log_source='ha_app'",
                )
            if not _SLUG_RE.match(addon_slug):
                return ToolResult(
                    tool_name="read_logs",
                    success=False,
                    output="",
                    error=f"Invalid addon_slug: {addon_slug!r}",
                )
            cmd = f"ha apps logs {addon_slug} -n {fetch}"
        else:
            cmd_tmpl = self._HA_LOG_CMDS.get(log_source, self._HA_LOG_CMDS["ha_core"])
            cmd = cmd_tmpl.format(lines=fetch)
        try:
            exit_code, stdout, stderr = await self._ha_ssh.run(cmd, check=False)
            if exit_code != 0:
                return ToolResult(
                    tool_name="read_logs",
                    success=False,
                    output="",
                    error=f"exit {exit_code}: {(stderr or stdout or '(no output)')[:500]}",
                )
            if domain:
                filtered = _filter_log_by_domain(stdout or "", domain, lines)
                self._read_logs_call_num += 1
                call_key = (domain, log_source)
                prior = self._read_logs_domain_cache.get(call_key)
                if prior is not None and prior[1] == filtered:
                    return ToolResult(
                        tool_name="read_logs",
                        success=True,
                        output=(f"[Same as call {prior[0]}; no new {domain} lines]"),
                    )
                self._read_logs_domain_cache[call_key] = (
                    self._read_logs_call_num,
                    filtered,
                )
                return ToolResult(
                    tool_name="read_logs",
                    success=True,
                    output=filtered,
                )
            return ToolResult(
                tool_name="read_logs", success=True, output=stdout or "(no output)"
            )
        except Exception as exc:
            return ToolResult(
                tool_name="read_logs", success=False, output="", error=str(exc)
            )

    async def _list_log_sources(self) -> ToolResult:
        system_sources = [
            {"log_name": "ha_core", "description": "HA Core container journal"},
            {"log_name": "ha_supervisor", "description": "HA Supervisor daemon"},
            {"log_name": "ha_os", "description": "Alias of ha_host (HAOS journal)"},
            {
                "log_name": "ha_host",
                "description": "HAOS host journal (systemd, kernel, OS)",
            },
            {
                "log_name": "ha_host_prev_boot",
                "description": "End of the previous boot's host journal (read_logs only)",
            },
        ]
        app_sources: list[dict] = []
        if self._ha_ssh is not None:
            try:
                _, stdout, _ = await self._ha_ssh.run(
                    "ha apps list --raw-json", check=False
                )
                apps = json.loads(stdout or "[]")
                app_sources = [
                    {
                        "log_name": "ha_app",
                        "addon_slug": a["slug"],
                        "name": a.get("name", a["slug"]),
                    }
                    for a in apps
                    if "slug" in a
                ]
            except (
                json.JSONDecodeError,
                KeyError,
                Exception,
            ):  # nosec B110 — best-effort
                pass
        output = {"system_sources": system_sources, "app_sources": app_sources}
        return ToolResult(
            tool_name="list_log_sources",
            success=True,
            output=json.dumps(output, indent=2),
        )

    async def _run_ha_command(self, command: str, reason: str = "") -> ToolResult:
        # Collapse all internal whitespace (including \n/\t) so the string validated
        # by split() is identical to the string executed over SSH.
        normalized = " ".join(command.split())
        if not _is_ha_command_allowed(normalized):
            log.warning("run_ha_command_rejected", command=normalized)
            return ToolResult(
                tool_name="run_ha_command",
                success=False,
                output="",
                error=f"Command not in allowlist: {normalized!r}",
            )

        risk_name = _ha_command_risk(normalized)
        if risk_name is not None:
            from utils.agent.autonomy import RiskLevel
            from utils.hitl.card_types import CARD_TYPE_HA_COMMAND

            risk = RiskLevel[risk_name]
            nid = get_correlation_id() or str(uuid.uuid4())
            approved = await self._gate.queue_for_approval(
                subject=f"Pueo: run_ha_command — {normalized}",
                body=(
                    f"Command: {normalized}\n"
                    f"Risk: {risk_name}\n" + (f"Reason: {reason}" if reason else "")
                ),
                payload={
                    "notification_id": nid,
                    "episode_id": self._episode_id,
                    "card_type": CARD_TYPE_HA_COMMAND,
                    "command": normalized,
                    "risk": risk_name,
                    "reason": reason,
                },
                notifier=self._notifier,
                risk=risk,
            )
            if not approved:
                self._mark_card_queued(nid)
                log.info("run_ha_command_queued_for_hitl", nid=nid, command=normalized)
                return ToolResult(
                    tool_name="run_ha_command",
                    success=False,
                    output=f"Command queued for approval (id={nid}); agent loop exiting",
                    awaiting_approval=True,
                )

        try:
            exit_code, stdout, stderr = await self._ha_ssh.run(normalized, check=False)
            if exit_code != 0:
                return ToolResult(
                    tool_name="run_ha_command",
                    success=False,
                    output=stdout,
                    error=(
                        f"exit {exit_code}: "
                        f"{(stderr.strip() or stdout.strip() or '(no output)')[:500]}"
                    ),
                )
            if stdout and _APP_INFO_CMD_RE.match(normalized):
                stdout = _strip_long_description(stdout)
            return ToolResult(
                tool_name="run_ha_command",
                success=True,
                output=stdout or stderr or "(no output)",
            )
        except Exception as exc:
            return ToolResult(
                tool_name="run_ha_command", success=False, output="", error=str(exc)
            )

    async def _trigger_backup(self) -> ToolResult:
        from agents.ha_agent_advanced import (
            enforce_ha_retention,
            execute_remote_backup,
            offload_backup_to_local,
            purge_local_backups,
            record_backup_slug,
        )

        try:
            slug = await execute_remote_backup(ssh_client=self._ha_ssh)
        except Exception as exc:
            return ToolResult(
                tool_name="trigger_backup", success=False, output="", error=str(exc)
            )
        record_backup_slug(slug)
        offloaded = await offload_backup_to_local(slug, ssh_client=self._ha_ssh)
        try:
            await enforce_ha_retention(ssh_client=self._ha_ssh)
            purge_local_backups()
        except Exception:  # nosec B110 — retention errors don't invalidate the backup
            pass
        return ToolResult(
            tool_name="trigger_backup",
            success=True,
            output=f"Backup created slug={slug}, offloaded={offloaded}",
        )

    async def _read_file(self, path: str) -> ToolResult:
        if not any(path.startswith(p) for p in _READ_FILE_ALLOWED_PREFIXES):
            log.warning("read_file_rejected", path=path)
            return ToolResult(
                tool_name="read_file",
                success=False,
                output="",
                error=f"Path not in allowed directories: {path!r}",
            )
        try:
            content = await self._ha_ssh.read_file(path)
            return ToolResult(tool_name="read_file", success=True, output=content)
        except FileNotFoundError:
            hint = await self._read_file_sibling_hint(path)
            error = f"File not found: {path!r}"
            if hint:
                error += f"\n{hint}"
            return ToolResult(
                tool_name="read_file", success=False, output="", error=error
            )
        except Exception as exc:
            return ToolResult(
                tool_name="read_file", success=False, output="", error=str(exc)
            )

    async def _read_file_sibling_hint(self, path: str) -> str:
        """Return a 'Did you mean: …' hint by listing the parent directory."""
        import difflib
        import posixpath

        from utils.ha.read_only_ssh import is_readable_path

        parent = posixpath.dirname(path)
        if not parent or not any(
            parent.startswith(p.rstrip("/")) for p in _READ_FILE_ALLOWED_PREFIXES
        ):
            return ""
        try:
            entries = await self._ha_ssh.listdir(parent)
        except Exception:
            return ""
        readable = [e for e in entries if is_readable_path(posixpath.join(parent, e))][
            :20
        ]
        if not readable:
            return ""
        target = posixpath.basename(path)
        close = difflib.get_close_matches(target, readable, n=3, cutoff=0.4)
        if close:
            return "Did you mean: " + ", ".join(f"'{c}'" for c in close)
        return "Files in " + parent + ": " + ", ".join(sorted(readable)[:10])

    @staticmethod
    def _knowledge_authority_label(
        collection: str, metadata: dict, chunk_id: str = ""
    ) -> str:
        """Return a human-readable trust label for a knowledge chunk.

        For strategies chunks, appends [id=<chunk_id>] so the model can declare
        which runbook it followed in the runbook_followed terminal-tool field.
        """
        if metadata.get("instance_fact"):
            return "[INSTANCE FACT]"
        if metadata.get("procedure_note"):
            return "[PROCEDURE NOTES]"
        if metadata.get("exact_match"):
            label = "[RUNBOOK FOR THIS EXACT SYMPTOM]"
            if chunk_id:
                label += f" [id={chunk_id}]"
            return label
        if collection in (
            "ha_integration_docs",
            "ha_concepts",
            "ha_release_notes",
            "ha_developer_docs",
        ):
            return "[OFFICIAL]"
        if collection == "strategies":
            src = metadata.get("source", "")
            runbook_type = metadata.get("runbook_type", "")
            kb_type = metadata.get("kb_type", "")
            if runbook_type == "gap" or kb_type == "gap":
                label = "[KNOWN GAP – prior attempt unresolved]"
            elif src == "home_profile" or runbook_type == "instance_profile":
                label = "[HA INSTANCE PROFILE]"
            elif src == "seed_prompt" or runbook_type == "seed":
                label = "[SEED RUNBOOK]"
            elif runbook_type == "validated":
                label = "[VALIDATED RUNBOOK]"
            elif runbook_type == "candidate":
                label = "[CANDIDATE RUNBOOK – unreviewed]"
            elif src == "pueo_kb":
                if metadata.get("kb_state") == "candidate":
                    label = "[COMMUNITY CANDIDATE]"
                else:
                    label = "[COMMUNITY RUNBOOK]"
            else:
                label = "[CANDIDATE RUNBOOK – unreviewed]"
            if chunk_id and runbook_type != "gap" and kb_type != "gap":
                label += f" [id={chunk_id}]"
            return label
        if collection == "repair_history":
            return "[PAST REPAIR]"
        if collection == "ha_best_practices":
            return "[BEST PRACTICE]"
        return "[COMMUNITY]"

    # Collections queried per query_type; None → all collections (default behaviour).
    # strategies is included in every route so Phase 1 ("retrieve plan") always has access
    # to seed runbooks. hacs_changelogs is added to diagnostic and version_check for
    # integration-specific breaking-change context.
    _QUERY_TYPE_COLLECTIONS: dict[str, list[str]] = {
        "diagnostic": [
            "strategies",
            "repair_history",
            "ha_release_notes",
            "hacs_changelogs",
            "ha_integration_docs",
            "ha_best_practices",
        ],
        "procedural": [
            "strategies",
            "ha_developer_docs",
            "ha_concepts",
            "ha_integration_docs",
            "ha_best_practices",
        ],
        "generative": [
            "strategies",
            "ha_concepts",
            "ha_integration_docs",
            "ha_best_practices",
        ],
        "version_check": [
            "strategies",
            "ha_release_notes",
            "hacs_changelogs",
        ],
    }

    # Session families whose query_knowledge results are limited to their own runbooks.
    # Chat (and unsigned triggers) see every runbook.
    _SCOPED_FAMILIES: frozenset[str] = frozenset(
        {
            "device",
            "host",
            "repair",
            "update",
            "notification",
            "lovelace",
            "log",
            "setup",
        }
    )

    def _session_family(self) -> str:
        """Signature family of an automated session ('device', 'host', …), else ''."""
        sig = self._session_signature
        family = sig.split(":", 1)[0] if ":" in sig else ""
        return family if family in self._SCOPED_FAMILIES else ""

    def _scope_strategy_chunks(self, chunks: list) -> list:
        """Drop strategies chunks written for another kind of session (#993).

        A Tuya device session must not be handed the host-health or add-on update
        runbook.  General (unscoped) runbooks and other collections pass through.

        Within the same family, signed seeds/runbooks whose signature does not
        match the session signature are also dropped (#1019): an update:addon:*
        seed must not reach an update:os:* session even though both are "update".
        Unsigned seeds (no signature metadata) and wildcard-only signatures pass.
        """
        from utils.knowledge.runbook_distiller import _sig_specificity
        from utils.knowledge.strategy_seeder import strategy_family

        family = self._session_family()
        sig = self._session_signature
        if not family:
            return chunks
        kept = []
        for c in chunks:
            if c.collection == "strategies":
                cf = strategy_family(c.metadata or {}, getattr(c, "chunk_id", ""))
                if cf is not None and cf != family:
                    log.debug(
                        "query_knowledge_out_of_scope",
                        chunk_id=getattr(c, "chunk_id", ""),
                        chunk_family=cf,
                        session_family=family,
                    )
                    continue
                # Within the same family, drop signed sibling symptoms.
                if ":" in sig:
                    stored_sig = str((c.metadata or {}).get("signature") or "")
                    if stored_sig and stored_sig != "*" and ":" in stored_sig:
                        matches, _ = _sig_specificity(stored_sig, sig)
                        if not matches:
                            log.debug(
                                "query_knowledge_sibling_signature",
                                chunk_id=getattr(c, "chunk_id", ""),
                                stored_sig=stored_sig,
                                session_sig=sig,
                            )
                            continue
            kept.append(c)
        return kept

    async def _query_knowledge(
        self,
        query: str,
        integration_filter: list[str] | None = None,
        query_type: str | None = None,
        ha_version: str | None = None,
    ) -> ToolResult:
        if self._knowledge_store is None:
            return ToolResult(
                tool_name="query_knowledge",
                success=False,
                output="",
                error="Knowledge store not configured (run --mode rag-refresh first)",
            )
        from config import RAG_MIN_SCORE, RAG_TOP_K

        collections = self._QUERY_TYPE_COLLECTIONS.get(query_type or "", None)
        # Scoping drops other families' runbooks, so fetch extra to keep top_k results.
        fetch_k = RAG_TOP_K * 2 if self._session_family() else RAG_TOP_K

        if integration_filter:
            # The `strategies` collection has no `impacted_integration` metadata, so
            # applying the filter drops every runbook.  Query strategies unfiltered
            # and merge with the filtered results from the other collections.
            from utils.knowledge.knowledge_store import COLLECTIONS as _ALL_COLS

            all_target = collections or list(_ALL_COLS)
            has_strat = "strategies" in all_target
            other_target = [c for c in all_target if c != "strategies"]
            where = {"impacted_integration": {"$in": integration_filter}}
            chunk_lists: list = []
            if has_strat:
                chunk_lists.extend(
                    await asyncio.to_thread(
                        self._knowledge_store.query,
                        query,
                        top_k=fetch_k,
                        collections=["strategies"],
                        min_score=RAG_MIN_SCORE,
                    )
                )
            if other_target:
                chunk_lists.extend(
                    await asyncio.to_thread(
                        self._knowledge_store.query,
                        query,
                        top_k=fetch_k,
                        collections=other_target,
                        where=where,
                        min_score=RAG_MIN_SCORE,
                    )
                )
            chunk_lists.sort(
                key=lambda c: c.authority_score * 0.3 + c.score * 0.7, reverse=True
            )
            chunks = chunk_lists
        else:
            chunks = await asyncio.to_thread(
                self._knowledge_store.query,
                query,
                top_k=fetch_k,
                collections=collections,
                min_score=RAG_MIN_SCORE,
            )

        chunks = self._scope_strategy_chunks(chunks)[:RAG_TOP_K]

        # Version-aware score boosting: use explicit ha_version or auto-detect from profile.
        effective_version = ha_version
        if not effective_version and self._ha_profile is not None:
            effective_version = self._ha_profile.ha_version or None
        if effective_version:
            current = _parse_ha_version_tuple(effective_version)
            if current is not None:
                for chunk in chunks:
                    multiplier = _version_score_multiplier(chunk.metadata, current)
                    if multiplier != 1.0:
                        chunk.score = chunk.score * multiplier
                chunks.sort(
                    key=lambda c: c.authority_score * 0.3 + c.score * 0.7, reverse=True
                )

        # Success-rate ranking boost: runbooks with a strong usage record rank higher.
        # Only applied when the DB is available (unit tests use FakeKnowledgeStore with
        # no DB, so this path is skipped silently).
        strategy_sids = [
            c.metadata.get("strategy_id") or c.chunk_id
            for c in chunks
            if c.collection == "strategies"
        ]
        if strategy_sids and self._db_path:
            try:
                rates = await asyncio.to_thread(
                    self._get_strategy_success_rates, strategy_sids
                )
                for chunk in chunks:
                    if chunk.collection == "strategies":
                        sid = chunk.metadata.get("strategy_id") or chunk.chunk_id
                        rate = rates.get(sid)
                        if rate is not None:
                            # Boost score proportionally: a 1.0-rate runbook gets +0.1,
                            # a 0.0-rate runbook gets -0.05 (small penalty for bad track).
                            chunk.score = max(0.0, chunk.score + (rate - 0.5) * 0.2)
                chunks.sort(
                    key=lambda c: c.authority_score * 0.3 + c.score * 0.7, reverse=True
                )
            except Exception as exc:  # nosec B110
                log.debug("success_rate_boost_failed", error=str(exc))

        if not chunks:
            return ToolResult(
                tool_name="query_knowledge",
                success=True,
                output=(
                    "No relevant knowledge found (no chunk above relevance floor). "
                    "Record this as a knowledge gap."
                ),
            )

        self._query_knowledge_had_results = True
        # Collect strategy_ids for usage tracking at session end.
        for _c in chunks:
            if _c.collection == "strategies":
                _sid = _c.metadata.get("strategy_id") or _c.chunk_id
                if _sid:
                    self._injected_strategy_ids.add(_sid)
        # Runbook hits (strategies collection) go first so the agent sees the plan before evidence.
        runbook_chunks = [c for c in chunks if c.collection == "strategies"]
        other_chunks = [c for c in chunks if c.collection != "strategies"]
        ordered = runbook_chunks + other_chunks

        # Replace chunks that were already pre-injected into initial_context so the model
        # isn't asked to read the same runbook twice (S2 dedup).
        parts: list[str] = []
        for c in ordered:
            cid = getattr(c, "chunk_id", "")
            if cid and cid in self._pre_injected_chunk_ids:
                parts.append(f"(already in your context: {cid})")
            else:
                parts.append(
                    f"{self._knowledge_authority_label(c.collection, c.metadata, cid)} "
                    f"[{c.collection} | {c.source}]\n{c.text}"
                )
        output = "\n\n".join(parts)
        return ToolResult(tool_name="query_knowledge", success=True, output=output)

    # ------------------------------------------------------------------
    # Conversational memory tools
    # ------------------------------------------------------------------

    async def _remember(self, key: str, content: str, source: str) -> ToolResult:
        log.debug("tool_remember", key=key, value_preview=str(content)[:200])
        sig = self._session_signature or None
        subj = self._subject_key or None
        try:
            with sqlite3.connect(self._db_path) as conn:
                conn.execute(
                    "INSERT INTO agent_memory"
                    " (key, content, source, ts, signature, subject_key)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (key, content, source, time.time(), sig, subj),
                )
            return ToolResult(
                tool_name="remember", success=True, output=f"Remembered: {key}"
            )
        except Exception as exc:
            return ToolResult(
                tool_name="remember", success=False, output="", error=str(exc)
            )

    def _requires_grounded_memory(self) -> bool:
        """True for automated sessions (scoped signature family); chat is unchanged."""
        return bool(self._session_family())

    async def _remember_grounded(
        self, key: str, content: str, evidence_tool: str
    ) -> ToolResult:
        """remember() for automated sessions: the fact must appear in a tool output.

        A Tuya session once stored an invented cause as a fact, and later sessions
        read it back as truth (#993).  The fact is checked with the distiller's
        _fact_is_grounded against every output of *evidence_tool* this session.
        """
        from utils.knowledge.runbook_distiller import _fact_is_grounded

        if not evidence_tool:
            return ToolResult(
                tool_name="remember",
                success=False,
                output="",
                error=(
                    "evidence_tool is required: name the tool you called this session "
                    "whose output shows this fact"
                ),
            )
        evidence = "\n".join(o for n, o in self._session_outputs if n == evidence_tool)
        if not evidence:
            return ToolResult(
                tool_name="remember",
                success=False,
                output="",
                error=(
                    f"no successful {evidence_tool} output this session; cite a tool "
                    "you already called, or don't store the fact"
                ),
            )
        if not _fact_is_grounded(content, evidence):
            log.info(
                "remember_rejected_ungrounded",
                key=key,
                evidence_tool=evidence_tool,
                content_preview=content[:200],
            )
            return ToolResult(
                tool_name="remember",
                success=False,
                output="",
                error=(
                    f"Not stored: the {evidence_tool} output does not show this fact. "
                    "Only remember what a tool output states, using its exact names "
                    "and values; leave out causes you inferred."
                ),
            )
        return await self._remember(key, content, "agent")

    async def _recall(self, query: str) -> ToolResult:
        try:
            tokens = [t for t in re.split(r"\W+", query.lower()) if len(t) >= 3]
            with sqlite3.connect(self._db_path) as conn:
                if tokens:
                    cond = " OR ".join(["(content LIKE ? OR key LIKE ?)"] * len(tokens))
                    params: list = [p for t in tokens for p in (f"%{t}%", f"%{t}%")]
                    params.append(CHAT_MEMORY_TOP_K * 3)
                    rows = conn.execute(
                        f"SELECT key, content, source, ts FROM agent_memory "  # nosec B608
                        f"WHERE {cond} ORDER BY ts DESC LIMIT ?",
                        params,
                    ).fetchall()

                    def _score(row: tuple) -> int:
                        text = (row[0] + " " + row[1]).lower()
                        return sum(1 for t in tokens if t in text)

                    rows.sort(key=_score, reverse=True)
                    rows = rows[:CHAT_MEMORY_TOP_K]
                else:
                    rows = []
            log.debug("tool_recall", query=query, results_count=len(rows))
            if not rows:
                return ToolResult(
                    tool_name="recall", success=True, output="Nothing found."
                )
            from utils.core.timefmt import format_age

            # Show each fact's age so a superseded fact isn't restated as current (#1412).
            lines = [
                f"[{r[0]}] ({r[2]}, recorded {format_age(r[3]) or 'at unknown time'}) "
                f"{r[1]}"
                for r in rows
            ]
            return ToolResult(tool_name="recall", success=True, output="\n".join(lines))
        except Exception as exc:
            return ToolResult(
                tool_name="recall", success=False, output="", error=str(exc)
            )

    async def _get_ha_profile(self, field: Optional[str] = None) -> ToolResult:
        from utils.ha.ha_environment import format_profile_summary

        if self._ha_profile is None:
            return ToolResult(
                tool_name="get_ha_profile",
                success=True,
                output=(
                    "HA environment profile not yet available. "
                    "Restart the supervisor to build it."
                ),
            )
        _VALID_FIELDS = (
            "installed_integrations",
            "hacs_integrations",
            "config_entries",
        )
        if field is None:
            return ToolResult(
                tool_name="get_ha_profile",
                success=True,
                output=format_profile_summary(self._ha_profile),
            )
        if field not in _VALID_FIELDS:
            return ToolResult(
                tool_name="get_ha_profile",
                success=False,
                output="",
                error=f"Unknown field {field!r}. Valid fields: {', '.join(_VALID_FIELDS)}",
            )
        value = getattr(self._ha_profile, field)
        return ToolResult(
            tool_name="get_ha_profile",
            success=True,
            output=json.dumps(value, indent=2),
        )

    async def _search_integrations(self, query: str) -> ToolResult:
        if self._ha_profile is None:
            return ToolResult(
                tool_name="search_integrations",
                success=True,
                output="HA environment profile not yet available. Restart the supervisor to build it.",
            )
        q = query.lower()
        installed = [
            name
            for name in (self._ha_profile.installed_integrations or [])
            if q in name.lower()
        ]
        hacs = [
            name
            for name in (self._ha_profile.hacs_integrations or [])
            if q in name.lower()
        ]
        lines = []
        if installed:
            lines.append(f"Installed ({len(installed)}): {', '.join(installed)}")
        if hacs:
            lines.append(f"HACS ({len(hacs)}): {', '.join(hacs)}")
        # Augment with service names from the REST client when available
        if self._rest_client and (installed or hacs):
            try:
                all_services = await self._rest_client.get_services()
                service_names: list[str] = []
                for svc_group in all_services:
                    domain = svc_group.get("domain", "")
                    if q in domain.lower():
                        service_names.extend(
                            f"{domain}.{s}" for s in svc_group.get("services", {})
                        )
                if service_names:
                    lines.append(
                        f"Services ({len(service_names)}): {', '.join(service_names[:20])}"
                    )
            except Exception:  # nosec B110 — service fetch is best-effort augmentation
                pass
        if not lines:
            return ToolResult(
                tool_name="search_integrations",
                success=True,
                output=await self._no_integration_hint(query),
            )
        return ToolResult(
            tool_name="search_integrations",
            success=True,
            output="\n".join(lines),
        )

    _MAX_ENTITY_HINTS = 10

    async def _no_integration_hint(self, query: str) -> str:
        """Explain that search_integrations wants a domain, and list entity matches.

        Agents often pass a device name ("tuya top light strip"); the entity
        registry maps that name to entity_ids and their integration domain.
        """
        matches: list[dict] = []
        if self._ws_client is not None:
            try:
                registry = await self._ws_client.get_entity_registry()
            except Exception:  # nosec B110 — hint is best-effort
                registry = []
            words = query.lower().split()
            for e in registry:
                hay = " ".join(
                    str(e.get(k) or "")
                    for k in ("entity_id", "name", "original_name", "platform")
                ).lower()
                if words and all(w in hay for w in words):
                    matches.append(e)
        example = (
            matches[0].get("platform")
            if matches and matches[0].get("platform")
            else "vesync"
        )
        out = [
            f"No integration named {query!r} — pass an integration domain "
            f"(e.g. {example})."
        ]
        if matches:
            shown = matches[: self._MAX_ENTITY_HINTS]
            out.append(f"Entities matching {query!r} ({len(matches)}):")
            for e in shown:
                label = e.get("name") or e.get("original_name") or ""
                out.append(
                    f"  {e.get('entity_id')}"
                    + (f" ({label})" if label else "")
                    + f" — integration {e.get('platform') or '?'}"
                )
        return "\n".join(out)

    _MAX_HISTORY_ROWS = 200
    _MAX_LOGBOOK_ROWS = 100
    _MAX_TEMPLATE_BYTES = 2048

    async def _get_entity_history(self, entity_id: str, hours: float) -> ToolResult:
        if not self._rest_client:
            return ToolResult(
                tool_name="get_entity_history",
                success=False,
                output="",
                error="REST client not available — set HA_API_TOKEN in config",
            )
        hours = min(max(hours, 0.1), 48.0)
        try:
            states = await self._rest_client.get_history(entity_id, hours)
        except Exception as exc:
            return ToolResult(
                tool_name="get_entity_history",
                success=False,
                output="",
                error=f"history fetch failed: {exc}",
            )
        if not states:
            return ToolResult(
                tool_name="get_entity_history",
                success=True,
                output=f"No history for {entity_id} in the last {hours:.0f}h.",
            )
        # Compact: only emit a row when state changes
        rows: list[str] = []
        prev_state: str | None = None
        for entry in states[: self._MAX_HISTORY_ROWS]:
            state = entry.get("state", "")
            ts = entry.get("last_changed") or entry.get("last_updated", "")
            ts = _ts_to_local(ts) if ts else ""
            if state != prev_state:
                rows.append(f"{ts}  {state}")
                prev_state = state
        truncated = len(states) > self._MAX_HISTORY_ROWS
        output = "\n".join(rows)
        if truncated:
            output += f"\n… ({len(states) - self._MAX_HISTORY_ROWS} more rows omitted)"
        return ToolResult(tool_name="get_entity_history", success=True, output=output)

    async def _get_logbook(self, entity_id: str, hours: float) -> ToolResult:
        if not self._rest_client:
            return ToolResult(
                tool_name="get_logbook",
                success=False,
                output="",
                error="REST client not available — set HA_API_TOKEN in config",
            )
        hours = min(max(hours, 0.1), 48.0)
        try:
            entries = await self._rest_client.get_logbook(entity_id, hours)
        except Exception as exc:
            return ToolResult(
                tool_name="get_logbook",
                success=False,
                output="",
                error=f"logbook fetch failed: {exc}",
            )
        if not entries:
            return ToolResult(
                tool_name="get_logbook",
                success=True,
                output=f"No logbook entries for {entity_id} in the last {hours:.0f}h.",
            )
        rows: list[str] = []
        for entry in entries[: self._MAX_LOGBOOK_ROWS]:
            when = _ts_to_local(entry.get("when") or "")
            name = entry.get("name") or entry.get("domain", "")
            message = entry.get("message", "")
            rows.append(f"{when}  {name}: {message}")
        truncated = len(entries) > self._MAX_LOGBOOK_ROWS
        output = "\n".join(rows)
        if truncated:
            output += (
                f"\n… ({len(entries) - self._MAX_LOGBOOK_ROWS} more entries omitted)"
            )
        return ToolResult(tool_name="get_logbook", success=True, output=output)

    async def _render_ha_template(self, template: str) -> ToolResult:
        if not self._rest_client:
            return ToolResult(
                tool_name="render_ha_template",
                success=False,
                output="",
                error="REST client not available — set HA_API_TOKEN in config",
            )
        if len(template.encode()) > self._MAX_TEMPLATE_BYTES:
            return ToolResult(
                tool_name="render_ha_template",
                success=False,
                output="",
                error=f"Template too large (max {self._MAX_TEMPLATE_BYTES} bytes)",
            )
        if not template.strip():
            return ToolResult(
                tool_name="render_ha_template",
                success=False,
                output="",
                error="Template must not be empty",
            )
        try:
            result = await self._rest_client.render_template(template)
        except Exception as exc:
            return ToolResult(
                tool_name="render_ha_template",
                success=False,
                output="",
                error=f"template render failed: {exc}",
            )
        return ToolResult(
            tool_name="render_ha_template",
            success=True,
            output=result[:4000],
        )

    async def _get_system_error_log(
        self,
        level: str,
        limit: int,
        logger_filter: str | None,
    ) -> ToolResult:
        if not self._ws_client:
            return ToolResult(
                tool_name="get_system_error_log",
                success=False,
                output="",
                error="WS client not available",
            )
        _VALID_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        level = level.upper()
        if level not in _VALID_LEVELS:
            level = "ERROR"
        limit = min(max(limit, 1), 100)
        try:
            entries = await self._ws_client.get_system_log()
        except Exception as exc:
            return ToolResult(
                tool_name="get_system_error_log",
                success=False,
                output="",
                error=f"system_log fetch failed: {exc}",
            )
        _LEVEL_ORDER = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3, "CRITICAL": 4}
        min_level = _LEVEL_ORDER.get(level, 3)
        filtered = [
            e
            for e in entries
            if _LEVEL_ORDER.get((e.get("level") or "").upper(), 0) >= min_level
        ]
        if logger_filter:
            lf = logger_filter.lower()
            filtered = [e for e in filtered if lf in (e.get("logger") or "").lower()]
        if not filtered:
            return ToolResult(
                tool_name="get_system_error_log",
                success=True,
                output=f"No {level}+ entries in the HA system log.",
            )
        import collections
        import datetime

        def _ts(ts: float) -> str:
            try:
                return datetime.datetime.fromtimestamp(
                    ts, tz=datetime.timezone.utc
                ).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                return str(ts)

        groups: dict[str, list[dict]] = collections.defaultdict(list)
        for entry in filtered:
            groups[entry.get("logger", "unknown")].append(entry)

        rows: list[str] = []
        for logger, group_entries in sorted(
            groups.items(),
            key=lambda kv: -sum(e.get("count", 1) for e in kv[1]),
        ):
            total_count = sum(e.get("count", 1) for e in group_entries)
            first = min(
                e.get("first_occurred", e.get("timestamp", 0.0)) for e in group_entries
            )
            last = max(e.get("timestamp", 0.0) for e in group_entries)
            latest = max(group_entries, key=lambda e: e.get("timestamp", 0.0))
            msgs = latest.get("message", [])
            msg = msgs[0] if isinstance(msgs, list) and msgs else str(msgs)
            if len(msg) > 200:
                msg = msg[:200] + "…"
            rows.append(
                f"{logger}  (count={total_count}  "
                f"first={_ts(first)}  last={_ts(last)})\n  {msg}"
            )
        output = "\n".join(rows[:limit])
        return ToolResult(
            tool_name="get_system_error_log",
            success=True,
            output=output,
        )

    async def _get_area_layout(self, area: str | None) -> ToolResult:
        if not self._ws_client:
            return ToolResult(
                tool_name="get_area_layout",
                success=False,
                output="",
                error="WS client not available",
            )
        try:
            areas = await self._ws_client.get_area_registry()
            floors = await self._ws_client.get_floor_registry()
            labels = await self._ws_client.get_label_registry()
            devices = await self._ws_client.get_device_registry()
            entities = await self._ws_client.get_entity_registry()
        except Exception as exc:
            return ToolResult(
                tool_name="get_area_layout",
                success=False,
                output="",
                error=f"registry fetch failed: {exc}",
            )

        label_by_id: dict[str, str] = {
            lbl.get("label_id", ""): lbl.get("name", lbl.get("label_id", ""))
            for lbl in labels
        }
        floor_by_id: dict[str, str] = {
            fl.get("floor_id", ""): fl.get("name", fl.get("floor_id", ""))
            for fl in floors
        }

        if area:
            target = area.lower()
            matched = next(
                (a for a in areas if a.get("name", "").lower() == target), None
            )
            if not matched:
                return ToolResult(
                    tool_name="get_area_layout",
                    success=True,
                    output=f"No area named '{area}' found in the registry.",
                )
            aid = matched.get("area_id", "")
            area_devices = [d for d in devices if d.get("area_id") == aid]
            area_entities = [e for e in entities if e.get("area_id") == aid]
            rows: list[str] = [f"Area: {matched.get('name', aid)}"]
            if floor_id := matched.get("floor_id"):
                rows.append(f"Floor: {floor_by_id.get(floor_id, floor_id)}")
            area_label_ids = matched.get("labels", []) or []
            if area_label_ids:
                area_label_names = [label_by_id.get(lid, lid) for lid in area_label_ids]
                rows.append(f"Labels: {', '.join(area_label_names)}")
            rows.append(f"\nDevices ({len(area_devices)}):")
            for d in area_devices[:30]:
                rows.append(f"  {d.get('name') or d.get('id', '?')}")
            if len(area_devices) > 30:
                rows.append(f"  … {len(area_devices) - 30} more")
            rows.append(f"\nEntities ({len(area_entities)}):")
            for e in area_entities[:50]:
                eid = e.get("entity_id", "?")
                elabels = e.get("labels", []) or []
                label_str = (
                    f"  [{', '.join(label_by_id.get(l, l) for l in elabels)}]"
                    if elabels
                    else ""
                )
                rows.append(f"  {eid}{label_str}")
            if len(area_entities) > 50:
                rows.append(f"  … {len(area_entities) - 50} more")
            return ToolResult(
                tool_name="get_area_layout", success=True, output="\n".join(rows)
            )

        # Overview: floors → areas → counts
        area_by_id: dict[str, dict] = {a.get("area_id", ""): a for a in areas}
        dev_count: dict[str, int] = {}
        ent_count: dict[str, int] = {}
        for d in devices:
            if aid := d.get("area_id"):
                dev_count[aid] = dev_count.get(aid, 0) + 1
        for e in entities:
            if aid := e.get("area_id"):
                ent_count[aid] = ent_count.get(aid, 0) + 1

        rows = []
        # Group areas by floor
        floored: dict[str | None, list[dict]] = {}
        for a in areas:
            fid: str | None = a.get("floor_id") or None
            floored.setdefault(fid, []).append(a)

        for fl in floors:
            fid = fl.get("floor_id", "")
            fname = fl.get("name", fid)
            level = fl.get("level")
            level_str = f" (level {level})" if level is not None else ""
            rows.append(f"Floor: {fname}{level_str}")
            for a in floored.get(fid, []):
                aid = a.get("area_id", "")
                aname = a.get("name", aid)
                dc = dev_count.get(aid, 0)
                ec = ent_count.get(aid, 0)
                rows.append(f"  Area: {aname}  devices={dc}  entities={ec}")
            floored.pop(fid, None)

        # Areas not assigned to a floor
        unassigned = floored.get(None, [])
        if unassigned:
            rows.append("(no floor)")
            for a in unassigned:
                aid = a.get("area_id", "")
                aname = a.get("name", aid)
                dc = dev_count.get(aid, 0)
                ec = ent_count.get(aid, 0)
                rows.append(f"  Area: {aname}  devices={dc}  entities={ec}")

        if not rows:
            return ToolResult(
                tool_name="get_area_layout",
                success=True,
                output="No areas defined in HA.",
            )
        return ToolResult(
            tool_name="get_area_layout", success=True, output="\n".join(rows)
        )

    async def _get_automation_traces(
        self, entity_id: str, run_id: str | None
    ) -> ToolResult:
        if not self._ws_client:
            return ToolResult(
                tool_name="get_automation_traces",
                success=False,
                output="",
                error="WS client not available",
            )
        if not entity_id:
            return ToolResult(
                tool_name="get_automation_traces",
                success=False,
                output="",
                error="entity_id is required",
            )

        # Parse domain and item_id from entity_id
        parts = entity_id.split(".", 1)
        if len(parts) != 2 or parts[0] not in ("automation", "script"):
            return ToolResult(
                tool_name="get_automation_traces",
                success=False,
                output="",
                error=(
                    f"entity_id must be automation.* or script.*, got: {entity_id!r}"
                ),
            )
        domain, item_id = parts[0], entity_id

        ws = self._ws_client
        try:
            if run_id is None:
                return await self._list_automation_runs(ws, domain, item_id)
            return await self._get_automation_run_detail(ws, domain, item_id, run_id)
        except Exception as exc:
            return ToolResult(
                tool_name="get_automation_traces",
                success=False,
                output="",
                error=f"trace fetch failed: {exc}",
            )

    async def _list_automation_runs(
        self, ws: "Any", domain: str, item_id: str
    ) -> ToolResult:
        runs = await ws.list_traces(domain, item_id)
        if not runs:
            return ToolResult(
                tool_name="get_automation_traces",
                success=True,
                output=f"No trace runs found for {item_id}.",
            )
        # Sort most recent first; cap at 10.
        runs = sorted(
            runs, key=lambda r: r.get("timestamp", {}).get("start", ""), reverse=True
        )[:10]
        rows = [f"Traces for {item_id} (most recent first):"]
        for r in runs:
            ts_start = r.get("timestamp", {}).get("start", "unknown")
            state = r.get("state", "?")
            script_exec = r.get("script_execution", "?")
            rid = r.get("run_id", "?")
            error = r.get("error") or ""
            err_str = f"  error: {error}" if error else ""
            rows.append(
                f"  run_id={rid}  start={ts_start}  state={state}"
                f"  script_execution={script_exec}{err_str}"
            )
        return ToolResult(
            tool_name="get_automation_traces", success=True, output="\n".join(rows)
        )

    async def _get_automation_run_detail(
        self, ws: "Any", domain: str, item_id: str, run_id: str
    ) -> ToolResult:
        trace_data = await ws.get_trace(domain, item_id, run_id)
        if not trace_data:
            return ToolResult(
                tool_name="get_automation_traces",
                success=True,
                output=f"No trace found for run_id={run_id}.",
            )
        rows = [f"Trace for {item_id} run_id={run_id}:"]
        state = trace_data.get("state", "?")
        error = trace_data.get("error") or ""
        rows.append(f"  state: {state}")
        if error:
            rows.append(f"  error: {error}")

        trace_steps: dict = trace_data.get("trace", {})
        # Emit steps in key order: trigger/*, condition/*, action/*
        for key in sorted(trace_steps.keys()):
            step = trace_steps[key]
            if not isinstance(step, dict):
                continue
            # Strip variables and context blobs to stay within token budget
            result = step.get("result", {})
            changed_vars: dict = {}
            if isinstance(result, dict):
                changed_vars = {
                    k: v
                    for k, v in result.items()
                    if k not in ("variables", "context", "params")
                }
            changed_vars_str = f"  {changed_vars}" if changed_vars else ""
            rows.append(f"  {key}:{changed_vars_str}")

        return ToolResult(
            tool_name="get_automation_traces", success=True, output="\n".join(rows)
        )

    # Regex to match sensitive key names (case-insensitive).
    _SENSITIVE_KEY_RE = __import__("re").compile(
        r"token|password|api_key|secret", __import__("re").IGNORECASE
    )

    @classmethod
    def _redact_sensitive(cls, data: object, depth: int = 0) -> object:
        """Recursively redact values whose keys match _SENSITIVE_KEY_RE."""
        if depth > 10:
            return data
        if isinstance(data, dict):
            return {
                k: (
                    "[REDACTED]"
                    if isinstance(v, str) and cls._SENSITIVE_KEY_RE.search(k)
                    else cls._redact_sensitive(v, depth + 1)
                )
                for k, v in data.items()
            }
        if isinstance(data, list):
            return [cls._redact_sensitive(item, depth + 1) for item in data]
        return data

    async def _resolve_entry_id(self, domain_or_entry_id: str) -> str | None:
        """Return a config entry_id. If domain_or_entry_id looks like a UUID, return it
        directly. Otherwise treat it as a domain and pick the best entry."""
        entry_id, _ = await self._resolve_entry_id_or_error(domain_or_entry_id)
        return entry_id

    async def _resolve_entry_id_or_error(
        self, domain_or_entry_id: str
    ) -> tuple[str | None, str | None]:
        """Return (entry_id, None) on success or (None, error_message) on failure.

        Resolution order for a domain lookup:
        1. If the session has a subject config entry (from the device-availability finding)
           whose domain matches, return it.
        2. If the domain has exactly one entry, return it.
        3. If the domain has multiple entries, return an error listing each one — the
           caller must pass an explicit entry_id.
        """
        import re

        if re.fullmatch(r"[0-9a-f]{32}", domain_or_entry_id.replace("-", "")):
            return domain_or_entry_id, None
        if not self._ws_client:
            return None, None
        try:
            entries = await self._ws_client.get_all_config_entries()
        except Exception:
            return None, None
        # Newer entries use ULID ids, which the hex check above does not catch.
        for entry in entries:
            if entry.get("entry_id") == domain_or_entry_id:
                return domain_or_entry_id, None

        domain_entries = [e for e in entries if e.get("domain") == domain_or_entry_id]
        if not domain_entries:
            return None, None

        # Prefer the session's subject config entry (device-availability finding).
        subject_entry_id = (
            getattr(self._device_availability_finding, "config_entry_id", None)
            if self._device_availability_finding is not None
            else None
        )
        if subject_entry_id:
            for entry in domain_entries:
                if entry.get("entry_id") == subject_entry_id:
                    return subject_entry_id, None

        if len(domain_entries) == 1:
            return domain_entries[0].get("entry_id"), None

        # Multiple entries with no subject — require an explicit entry_id.
        lines = [
            "  ".join(
                filter(
                    None,
                    [
                        e.get("entry_id", ""),
                        e.get("title") or e.get("domain", ""),
                        e.get("state", ""),
                    ],
                )
            )
            for e in domain_entries
        ]
        error = (
            f"Domain {domain_or_entry_id!r} has {len(domain_entries)} config entries. "
            f"Pass the entry_id directly:\n" + "\n".join(f"  {l}" for l in lines)
        )
        return None, error

    async def _entry_domain(self, domain_or_entry_id: str, entry_id: str) -> str | None:
        """Best-effort integration domain for an entry, for user-facing messages."""
        if domain_or_entry_id != entry_id:
            return domain_or_entry_id
        if not self._ws_client:
            return None
        try:
            entries = await self._ws_client.get_all_config_entries()
        except Exception:
            return None
        for entry in entries:
            if entry.get("entry_id") == entry_id:
                return entry.get("domain")
        return None

    async def _get_integration_diagnostics(self, domain_or_entry_id: str) -> ToolResult:
        if not self._rest_client:
            return ToolResult(
                tool_name="get_integration_diagnostics",
                success=False,
                output="",
                error="REST client not available",
            )
        if not domain_or_entry_id:
            return ToolResult(
                tool_name="get_integration_diagnostics",
                success=False,
                output="",
                error="domain_or_entry_id is required",
            )
        entry_id = await self._resolve_entry_id(domain_or_entry_id)
        if not entry_id:
            return ToolResult(
                tool_name="get_integration_diagnostics",
                success=False,
                output="",
                error=(
                    f"No config entry found for {domain_or_entry_id!r}. "
                    "Pass the integration domain (e.g. 'tuya'); device ids and "
                    "entity ids are not config entry ids. Use search_integrations "
                    "to find the domain."
                ),
            )
        try:
            raw = await self._rest_client.get_config_entry_diagnostics(entry_id)
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 404:
                domain = await self._entry_domain(domain_or_entry_id, entry_id)
                return ToolResult(
                    tool_name="get_integration_diagnostics",
                    success=False,
                    output="",
                    error=(
                        f"{domain or 'This integration'} does not provide "
                        "diagnostics (HTTP 404). Use get_entity_history, "
                        "get_logbook or read_logs(domain=...) instead."
                    ),
                )
            return ToolResult(
                tool_name="get_integration_diagnostics",
                success=False,
                output="",
                error=f"Diagnostics fetch failed: {exc}",
            )
        clean = self._redact_sensitive(raw)
        import json

        text = json.dumps(clean, indent=2)
        # Cap to 4000 chars to stay within token budget
        if len(text) > 4000:
            text = text[:4000] + "\n... [truncated]"
        return ToolResult(
            tool_name="get_integration_diagnostics", success=True, output=text
        )

    async def _read_back_entry_state(self, entry_id: str) -> str:
        """Return 'state (reason)' for an entry, or empty string if unavailable."""
        if not self._ws_client:
            return ""
        try:
            entries = await self._ws_client.get_all_config_entries()
        except Exception:
            return ""
        for entry in entries:
            if entry.get("entry_id") == entry_id:
                state = entry.get("state", "unknown")
                reason = entry.get("reason") or entry.get(
                    "error_reason_translation_key"
                )
                return f"{state} ({reason})" if reason else state
        return ""

    async def _poll_entities_until_online(
        self, entry_id: str, timeout_seconds: float
    ) -> str:
        """Poll entities belonging to entry_id until none are unavailable, or timeout.

        Returns a one-line status string describing what was found.
        """
        if not self._ws_client or not self._rest_client:
            return ""
        import asyncio

        deadline = asyncio.get_event_loop().time() + timeout_seconds
        poll_interval = 5.0
        entity_ids: list[str] = []
        try:
            registry = await self._ws_client.get_entity_registry()
            entity_ids = [
                e["entity_id"]
                for e in registry
                if e.get("config_entry_id") == entry_id and e.get("entity_id")
            ]
        except Exception:  # nosec B110 — registry fetch is best-effort
            pass
        if not entity_ids:
            return ""

        last_states: dict[str, str] = {}
        while asyncio.get_event_loop().time() < deadline:
            try:
                states = await self._rest_client.get_states()
                state_map = {s["entity_id"]: s["state"] for s in states}
                unavailable = [
                    eid for eid in entity_ids if state_map.get(eid) == "unavailable"
                ]
                last_states = {eid: state_map.get(eid, "unknown") for eid in entity_ids}
                if not unavailable:
                    pairs = [f"{eid}: {last_states[eid]}" for eid in entity_ids[:3]]
                    suffix = (
                        f" (+{len(entity_ids) - 3} more)" if len(entity_ids) > 3 else ""
                    )
                    return "fixed: " + ", ".join(pairs) + suffix
            except Exception:  # nosec B110 — state poll is best-effort
                pass
            await asyncio.sleep(poll_interval)

        pairs = [f"{eid}: {last_states.get(eid, 'unknown')}" for eid in entity_ids[:3]]
        suffix = f" (+{len(entity_ids) - 3} more)" if len(entity_ids) > 3 else ""
        return "still unavailable after reload: " + ", ".join(pairs) + suffix

    async def _subject_device_entity_ids(self) -> list[str]:
        """Return entity ids for all subject devices from the device-availability finding."""
        finding = self._device_availability_finding
        if finding is None:
            return []
        return [
            eid
            for dev in getattr(finding, "devices", [])
            for eid in (dev.get("entity_ids") or [])
        ]

    async def _reload_integration(
        self, domain_or_entry_id: str, reason: str
    ) -> ToolResult:
        if not self._rest_client:
            return ToolResult(
                tool_name="reload_integration",
                success=False,
                output="",
                error="REST client not available",
            )
        if not domain_or_entry_id:
            return ToolResult(
                tool_name="reload_integration",
                success=False,
                output="",
                error="domain_or_entry_id is required",
            )
        entry_id, ambig_error = await self._resolve_entry_id_or_error(
            domain_or_entry_id
        )
        if not entry_id:
            return ToolResult(
                tool_name="reload_integration",
                success=False,
                output="",
                error=ambig_error
                or f"No config entry found for {domain_or_entry_id!r}",
            )

        # Stale-finding guard: if every subject-device entity is already online,
        # a reload would only disrupt the now-working integration.
        if (
            self._ws_client is not None
            and self._device_availability_finding is not None
        ):
            _subject_eids = await self._subject_device_entity_ids()
            if _subject_eids:
                try:
                    _live = await self._ws_client.get_states()
                    _live_by_id = {s["entity_id"]: s for s in _live}
                    _not_real = frozenset({"unavailable", "unknown"})
                    if all(
                        _live_by_id.get(eid, {}).get("state", "") not in _not_real
                        for eid in _subject_eids
                    ):
                        _recovered_at = max(
                            (
                                _live_by_id[eid].get("last_changed", "")
                                for eid in _subject_eids
                                if eid in _live_by_id
                            ),
                            default="",
                        )
                        return ToolResult(
                            tool_name="reload_integration",
                            success=False,
                            output="",
                            error=(
                                f"device recovered at {_recovered_at}; reload not needed"
                            ),
                        )
                except Exception:  # nosec B110
                    pass

        from utils.agent.autonomy import RiskLevel
        from utils.hitl.card_types import CARD_TYPE_CONFIG_ENTRY_RELOAD

        nid = get_correlation_id() or str(uuid.uuid4())
        approved = await self._gate.queue_for_approval(
            subject=f"Pueo: reload_integration — {domain_or_entry_id}",
            body=(
                f"Reload config entry {entry_id} ({domain_or_entry_id}).\n"
                f"Reason: {reason}"
            ),
            payload={
                "notification_id": nid,
                "episode_id": self._episode_id,
                "card_type": CARD_TYPE_CONFIG_ENTRY_RELOAD,
                "entry_id": entry_id,
                "domain_or_entry_id": domain_or_entry_id,
                "reason": reason,
            },
            notifier=self._notifier,
            risk=RiskLevel.MEDIUM,
        )
        if not approved:
            self._mark_card_queued(nid)
            log.info("reload_integration_queued_for_hitl", nid=nid)
            return ToolResult(
                tool_name="reload_integration",
                success=False,
                output=f"Reload queued for approval (id={nid}); agent loop exiting",
                awaiting_approval=True,
            )

        import config as _cfg

        stuck_seconds = float(getattr(_cfg, "HA_RELOAD_STUCK_SECONDS", 600))
        try:
            await self._rest_client.reload_config_entry(
                entry_id, stuck_seconds=stuck_seconds
            )
        except Exception as exc:
            exc_type = type(exc).__name__
            status = getattr(getattr(exc, "response", None), "status_code", None)
            body = ""
            if hasattr(exc, "response") and exc.response is not None:
                try:
                    body = exc.response.text[:200]
                except Exception:  # nosec B110 — response body read is best-effort
                    pass
            status_part = f" HTTP {status}" if status else ""
            body_part = f" — {body}" if body else ""
            return ToolResult(
                tool_name="reload_integration",
                success=False,
                output="",
                error=f"Reload failed ({exc_type}{status_part}): {exc}{body_part}",
            )

        log.info("reload_integration_executed", entry_id=entry_id)
        self._pueo_acted = True

        # Read back the entry state so the model can see setup_error / setup_retry.
        entry_state = await self._read_back_entry_state(entry_id)
        state_note = f"\nEntry state after reload: {entry_state}" if entry_state else ""

        # Poll entities to verify recovery (up to 60 s before reporting partial result).
        entity_status = await self._poll_entities_until_online(
            entry_id, timeout_seconds=60
        )
        entity_note = f"\n{entity_status}" if entity_status else ""

        success = not (
            entry_state.startswith("setup_error")
            or entry_state.startswith("setup_retry")
        )
        output = (
            f"Config entry {entry_id} ({domain_or_entry_id}) reloaded."
            + state_note
            + entity_note
        )
        return ToolResult(
            tool_name="reload_integration",
            success=success,
            output=output,
            error="" if success else f"Reload left entry in {entry_state}",
        )

    async def _call_service(
        self,
        domain: str,
        service: str,
        data: dict,
        target: dict,
        reason: str,
    ) -> ToolResult:
        if not domain or not service:
            return ToolResult(
                tool_name="call_service",
                success=False,
                output="",
                error="domain and service are required",
            )
        if self._rest_client is None:
            return ToolResult(
                tool_name="call_service",
                success=False,
                output="",
                error="REST client not available",
            )

        from utils.ha.service_policy import classify_service_risk

        risk = classify_service_risk(domain, service)
        if risk is None:
            return ToolResult(
                tool_name="call_service",
                success=False,
                output="",
                error=(
                    f"{domain}.{service} is permanently blocked. "
                    "Use a dedicated tool (e.g. run_ha_command) for this operation."
                ),
            )

        from utils.agent.autonomy import RiskLevel
        from utils.hitl.card_types import CARD_TYPE_SERVICE_CALL

        nid = get_correlation_id() or str(uuid.uuid4())
        payload_dict: dict = dict(data) if data else {}
        if target:
            payload_dict["target"] = target

        approved = await self._gate.queue_for_approval(
            subject=f"Pueo: call_service — {domain}.{service}",
            body=(
                f"Service: {domain}.{service}\n"
                f"Risk: {risk.name}\n"
                f"Reason: {reason}\n"
                + (f"Data: {data}\n" if data else "")
                + (f"Target: {target}" if target else "")
            ),
            payload={
                "notification_id": nid,
                "episode_id": self._episode_id,
                "card_type": CARD_TYPE_SERVICE_CALL,
                "domain": domain,
                "service": service,
                "data": data,
                "target": target,
                "reason": reason,
                "risk": risk.name,
            },
            notifier=self._notifier,
            risk=risk,
        )
        if not approved:
            self._mark_card_queued(nid)
            log.info(
                "call_service_queued_for_hitl", nid=nid, domain=domain, service=service
            )
            return ToolResult(
                tool_name="call_service",
                success=False,
                output=f"Service call queued for approval (id={nid}); agent loop exiting",
                awaiting_approval=True,
            )

        try:
            await self._rest_client.call_service(domain, service, payload_dict)
        except Exception as exc:
            return ToolResult(
                tool_name="call_service",
                success=False,
                output="",
                error=f"Service call failed: {exc}",
            )
        log.info("call_service_executed", domain=domain, service=service)
        self._pueo_acted = True
        return ToolResult(
            tool_name="call_service",
            success=True,
            output=f"{domain}.{service} called successfully.",
        )

    async def _propose_automation(
        self,
        alias: str,
        description: str,
        mode: str,
        trigger: list,
        condition: list,
        action: list,
    ) -> ToolResult:
        """Validate, then raise a HITL card to create a new HA automation."""
        import re

        if not alias or not trigger or not action:
            return ToolResult(
                tool_name="propose_automation",
                success=False,
                output="",
                error="alias, trigger, and action are required",
            )
        if self._ws_client is None:
            return ToolResult(
                tool_name="propose_automation",
                success=False,
                output="",
                error="WebSocket client not available",
            )

        # Step 1: validate via WS before raising the card
        try:
            validation = await self._ws_client.validate_automation_config(
                trigger=trigger,
                condition=condition if condition else None,
                action=action,
            )
        except Exception as exc:
            return ToolResult(
                tool_name="propose_automation",
                success=False,
                output="",
                error=f"validate_config failed: {exc}",
            )

        errors = [
            f"{component}: {info.get('error')}"
            for component, info in validation.items()
            if not info.get("valid")
        ]
        if errors:
            return ToolResult(
                tool_name="propose_automation",
                success=False,
                output="",
                error="Automation validation failed — fix these errors before re-submitting:\n"
                + "\n".join(errors),
            )

        # Step 2: generate unique_id using pueo_auto_ prefix
        slug = re.sub(r"[^a-z0-9]+", "_", alias.lower()).strip("_")[:40]
        short_uuid = uuid.uuid4().hex[:8]
        unique_id = f"pueo_auto_{slug}_{short_uuid}"

        from utils.agent.autonomy import RiskLevel
        from utils.hitl.card_types import CARD_TYPE_AUTOMATION_CREATE

        automation_config = {
            "alias": alias,
            "description": description,
            "mode": mode,
            "trigger": trigger,
            "action": action,
        }
        if condition:
            automation_config["condition"] = condition

        nid = get_correlation_id() or str(uuid.uuid4())
        approved = await self._gate.queue_for_approval(
            subject=f"Pueo: create automation — {alias}",
            body=(
                f"Alias: {alias}\n"
                f"Description: {description}\n"
                f"Mode: {mode}\n"
                f"Unique ID: {unique_id}\n"
                f"Validation: all components valid"
            ),
            payload={
                "notification_id": nid,
                "episode_id": self._episode_id,
                "card_type": CARD_TYPE_AUTOMATION_CREATE,
                "unique_id": unique_id,
                "alias": alias,
                "description": description,
                "mode": mode,
                "trigger": trigger,
                "condition": condition,
                "action": action,
                "validation_result": validation,
            },
            notifier=self._notifier,
            risk=RiskLevel.MEDIUM,
        )
        if not approved:
            self._mark_card_queued(nid)
            log.info("propose_automation_queued_for_hitl", nid=nid, alias=alias)
            return ToolResult(
                tool_name="propose_automation",
                success=False,
                output=f"Automation creation queued for approval (id={nid}); agent loop exiting",
                awaiting_approval=True,
            )

        return ToolResult(
            tool_name="propose_automation",
            success=True,
            output=f"Automation '{alias}' approved and queued for creation (id={nid}).",
        )

    async def _get_recent_events(
        self,
        event_type: Optional[str],
        entity_id: Optional[str],
        limit: int,
    ) -> ToolResult:
        """Query the HA event subscriber ring buffer for recent filtered events."""
        if self._event_subscriber is None:
            return ToolResult(
                tool_name="get_recent_events",
                success=False,
                output=(
                    "Event subscriber not available — "
                    "HA_EVENT_SUBSCRIBE is disabled or HA_API_TOKEN is not set."
                ),
            )
        limit = min(max(1, limit), 100)
        events = self._event_subscriber.get_events(
            event_type=event_type,
            entity_id=entity_id,
            limit=limit,
        )
        if not events:
            parts = ["No events in buffer"]
            if event_type:
                parts.append(f"for type '{event_type}'")
            if entity_id:
                parts.append(f"for entity '{entity_id}'")
            return ToolResult(
                tool_name="get_recent_events",
                success=True,
                output=" ".join(parts) + ".",
            )

        import datetime

        lines = []
        if not self._event_subscriber.is_connected():
            lines.append(
                "[WARNING: event subscriber is disconnected — buffer may be stale]"
            )
        for ev in events:
            ts = ev.get("time", 0.0)
            dt = datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")
            etype = ev.get("event_type", "unknown")
            eid = ev.get("entity_id", "")
            data_preview = str(ev.get("data", {}))[:200]
            line = f"[{dt}] {etype}"
            if eid:
                line += f" {eid}"
            line += f": {data_preview}"
            lines.append(line)
        return ToolResult(
            tool_name="get_recent_events",
            success=True,
            output="\n".join(lines),
        )

    async def _get_disk_usage(self) -> ToolResult:
        """Return disk breakdown — use cached if fresh enough, else fetch via SSH."""
        import time

        from utils.disk.disk_usage import fetch_disk_breakdown, get_disk_breakdown

        cached = get_disk_breakdown()
        age = time.time() - (cached.fetched_at if cached is not None else 0)
        if cached is not None and age < 300:
            breakdown = cached
        else:
            breakdown = await fetch_disk_breakdown(self._ha_ssh)

        lines = [
            f"Disk: {breakdown.disk_used_gb:.1f} GB used / "
            f"{breakdown.disk_total_gb:.1f} GB total "
            f"({breakdown.disk_used_pct:.1f}% full, "
            f"{breakdown.disk_free_gb:.1f} GB free)",
            "",
        ]
        for section in breakdown.sections:
            if section.items:
                lines.append(f"{section.title}: {section.total_human}")
                for item in section.items[:10]:
                    lines.append(
                        f"  {item.name}: {item.size_human} ({item.pct_of_section:.0f}%)"
                    )
                lines.append("")
        if breakdown.container_images_estimated_gb is not None:
            lines.append(
                f"OS + container images: ~{breakdown.container_images_estimated_gb:.1f} GB"
                " (estimated)"
            )
        return ToolResult(
            tool_name="get_disk_usage",
            success=True,
            output="\n".join(lines),
        )

    async def _get_ollama_status(self) -> ToolResult:
        """Return current Ollama loaded models and active calls."""
        import config as _cfg
        from utils.llm.ollama_monitor import poll_ollama_ps

        models = await asyncio.to_thread(poll_ollama_ps, _cfg.OLLAMA_ENDPOINT)
        if not models:
            output = (
                "Ollama: no models currently loaded in memory (idle or unreachable)."
            )
        else:
            lines = ["Ollama loaded models:"]
            for m in models:
                gb = m.size_bytes / 1073741824
                lines.append(f"  {m.name}  —  {gb:.1f} GB  [{m.attribution}]")
            output = "\n".join(lines)
        return ToolResult(tool_name="get_ollama_status", success=True, output=output)

    # ------------------------------------------------------------------
    # Code sandbox tools (item 70)
    # ------------------------------------------------------------------

    def _resolve_repo_path(self, path: str) -> "Path | str":
        """Resolve a repo-relative path. Returns Path on success, error string on failure."""
        try:
            resolved = (_REPO_ROOT / path).resolve()
        except Exception as exc:
            return str(exc)
        if not resolved.is_relative_to(_REPO_ROOT.resolve()):
            return f"Path traversal rejected: {path!r}"
        if resolved.suffix not in _SOURCE_ALLOWED_EXTENSIONS:
            allowed = sorted(_SOURCE_ALLOWED_EXTENSIONS)
            return f"Extension not allowed: {resolved.suffix!r} (allowed: {allowed})"
        return resolved

    async def _read_source(self, path: str) -> ToolResult:
        result = self._resolve_repo_path(path)
        if isinstance(result, str):
            return ToolResult(
                tool_name="read_source", success=False, output="", error=result
            )
        try:
            content = result.read_text()
            if len(content) > 8000:
                content = content[:8000]
            return ToolResult(tool_name="read_source", success=True, output=content)
        except Exception as exc:
            return ToolResult(
                tool_name="read_source", success=False, output="", error=str(exc)
            )

    async def _fetch_ha_docs(self, domain: str, filename: str) -> ToolResult:
        """Return HA component source from cache; fetch live only in cloud/both mode."""
        from utils.knowledge.ha_source_cache import (
            cache_path_for,
            fetch_and_cache,
        )

        # Path-traversal guard on domain and filename
        if "/" in domain or ".." in domain or "/" in filename or ".." in filename:
            return ToolResult(
                tool_name="fetch_ha_docs",
                success=False,
                output="",
                error="Path traversal rejected",
            )

        cache_dir = Path(
            getattr(
                _config_mod,
                "HA_SOURCE_CACHE_DIR",
                str(_get_dirs().cache_dir / "ha_source"),
            )
        )
        cache_path = cache_path_for(cache_dir, domain, filename)

        if cache_path.exists():
            try:
                content = cache_path.read_text(encoding="utf-8")
                return ToolResult(
                    tool_name="fetch_ha_docs", success=True, output=content
                )
            except OSError as exc:
                return ToolResult(
                    tool_name="fetch_ha_docs",
                    success=False,
                    output="",
                    error=str(exc),
                )

        provider = getattr(_config_mod, "LLM_PROVIDER", "local")
        if provider == "local":
            return ToolResult(
                tool_name="fetch_ha_docs",
                success=False,
                output="",
                error=(
                    f"Cache miss for {domain}/{filename} and LLM_PROVIDER=local "
                    "(no WAN allowed). Run rag-refresh to pre-populate, "
                    "or use query_knowledge for available docs."
                ),
            )

        # cloud or both — fetch live using the shared helper
        ok = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: fetch_and_cache(domain, filename, cache_dir),
        )
        if not ok:
            return ToolResult(
                tool_name="fetch_ha_docs",
                success=False,
                output="",
                error=f"Fetch failed for {domain}/{filename}",
            )
        try:
            content = cache_path.read_text(encoding="utf-8")
        except OSError as exc:
            return ToolResult(
                tool_name="fetch_ha_docs",
                success=False,
                output="",
                error=str(exc),
            )
        return ToolResult(tool_name="fetch_ha_docs", success=True, output=content)

    async def _inspect_custom_integration(self, domain: str) -> ToolResult:
        """Read manifest, hacs.json, and translations for a custom component."""
        import json as _json

        if "/" in domain or ".." in domain:
            return ToolResult(
                tool_name="inspect_custom_integration",
                success=False,
                output="",
                error="Invalid domain name",
            )

        base = f"/config/custom_components/{domain}"
        parts: list[str] = []

        # manifest.json — required
        try:
            raw = await self._ha_ssh.read_file(f"{base}/manifest.json")
            m = _json.loads(raw)
            parts.append(f"=== {base}/manifest.json ===")
            parts.append(f"domain: {m.get('domain', domain)}")
            if m.get("version"):
                parts.append(f"version: {m['version']}")
            if m.get("homeassistant"):
                parts.append(f"min_ha_version (manifest): {m['homeassistant']}")
            parts.append(f"config_flow: {m.get('config_flow', False)}")
            if m.get("iot_class"):
                parts.append(f"iot_class: {m['iot_class']}")
            if m.get("requirements"):
                parts.append(f"requirements: {', '.join(m['requirements'])}")
            if m.get("dependencies"):
                parts.append(f"dependencies: {', '.join(m['dependencies'])}")
        except Exception as exc:
            return ToolResult(
                tool_name="inspect_custom_integration",
                success=False,
                output="",
                error=f"Could not read manifest.json: {exc}",
            )

        # hacs.json — optional, may carry its own min_ha_version
        try:
            raw = await self._ha_ssh.read_file(f"{base}/hacs.json")
            h = _json.loads(raw)
            if h.get("homeassistant"):
                parts.append(f"min_ha_version (hacs.json): {h['homeassistant']}")
        except Exception:  # nosec B110 — hacs.json is optional
            pass

        # translations: strings.json or translations/en.json
        translations: dict | None = None
        for tpath in (f"{base}/strings.json", f"{base}/translations/en.json"):
            try:
                raw = await self._ha_ssh.read_file(tpath)
                translations = _json.loads(raw)
                parts.append(f"\n=== {tpath} ===")
                break
            except Exception:  # nosec B110
                pass

        if translations is not None:
            steps = translations.get("config", {}).get("step", {})
            if steps:
                parts.append("Config flow steps:")
                for step_id, step_data in steps.items():
                    parts.append(f"  {step_id}:")
                    for opt_key, opt_label in step_data.get("menu_options", {}).items():
                        parts.append(f"    menu_option: {opt_key} → {opt_label}")
                    for field_key, field_label in step_data.get("data", {}).items():
                        parts.append(f"    field: {field_key} → {field_label}")

        output = "\n".join(parts)
        if len(output) > 8000:
            output = output[:8000]
        return ToolResult(
            tool_name="inspect_custom_integration", success=True, output=output
        )

    async def _probe_config_flow(self, domain: str) -> ToolResult:
        """Start a config flow, return the first step summary, always abort."""
        if "/" in domain or ".." in domain:
            return ToolResult(
                tool_name="probe_config_flow",
                success=False,
                output="",
                error="Invalid domain name",
            )

        if not self._rest_client:
            return ToolResult(
                tool_name="probe_config_flow",
                success=False,
                output="",
                error="REST client not available",
            )

        import json as _json

        from utils.ha.config_flow_driver import summarize_flow_step

        flow_id = ""
        try:
            resp = await self._rest_client.start_config_flow(domain)
            flow_id = resp.get("flow_id", "")

            # Load translations for labelled step summary when SSH is available
            translations: dict | None = None
            base = f"/config/custom_components/{domain}"
            for tpath in (f"{base}/strings.json", f"{base}/translations/en.json"):
                try:
                    raw = await self._ha_ssh.read_file(tpath)
                    translations = _json.loads(raw)
                    break
                except Exception:  # nosec B110
                    pass

            summary = summarize_flow_step(resp, translations)
            return ToolResult(
                tool_name="probe_config_flow",
                success=True,
                output=f"First step (flow_id={flow_id!r}):\n{summary}",
            )
        except Exception as exc:
            return ToolResult(
                tool_name="probe_config_flow",
                success=False,
                output="",
                error=str(exc),
            )
        finally:
            if flow_id and self._rest_client:
                try:
                    await self._rest_client.abort_config_flow(flow_id)
                except Exception:  # nosec B110
                    pass

    async def _finish_setup_plan(self, args: dict) -> ToolResult:
        """Send an integration setup plan card and mark the investigation complete."""
        import sqlite3 as _sqlite3

        from utils.hitl.card_types import CARD_TYPE_INTEGRATION_SETUP
        from utils.hitl.hitl_tracker import mark_card_sent, stable_nid

        domain = args.get("domain", "")
        summary = args.get("summary", "")
        outcome = args.get("outcome", "plan_ready")
        create_hitl_card = args.get("create_hitl_card", True)
        steps = args.get("steps", [])
        needs_user_input = args.get("needs_user_input") or []
        additional_entries = args.get("additional_entries") or []
        options = args.get("options") or {}
        post_setup = args.get("post_setup") or []
        prerequisites_met = args.get("prerequisites_met", True)
        blocked_reason = args.get("prerequisites_blocked_reason", "")
        verification_question = args.get("verification_question")
        entry_action = args.get("entry_action", "add")
        entry_id = args.get("entry_id", "")

        if not create_hitl_card:
            return ToolResult(
                tool_name="finish_setup_plan",
                success=True,
                output=summary or f"Setup plan complete for {domain}.",
            )

        card_key = f"integration_setup:{domain}"
        _db = self._db_path
        if _db:
            with _sqlite3.connect(_db) as _conn:
                mark_card_sent(
                    _conn,
                    card_key,
                    CARD_TYPE_INTEGRATION_SETUP,
                    f"Integration setup plan: {domain}",
                )

        _payload: dict = {
            "notification_id": stable_nid(card_key),
            "card_type": CARD_TYPE_INTEGRATION_SETUP,
            "suppression_key": card_key,
            "domain": domain,
            "outcome": outcome,
            "prerequisites_met": prerequisites_met,
            "steps": steps,
            "needs_user_input": needs_user_input,
            "additional_entries": additional_entries,
            "options": options,
            "post_setup": post_setup,
            "episode_id": self._episode_id,
            "entry_action": entry_action,
        }
        if entry_id:
            _payload["entry_id"] = entry_id
        if not prerequisites_met and blocked_reason:
            _payload["prerequisites_blocked_reason"] = blocked_reason
        if verification_question and outcome == "plan_ready":
            _payload["verification_question"] = verification_question
            _payload["signature"] = self._session_signature

        _my_ha_link = (
            f"https://my.home-assistant.io/redirect/config_flow_start/?domain={domain}"
        )
        _payload["my_ha_link"] = _my_ha_link

        subject = f"Pueo: Integration setup plan — {domain}"
        await self._notifier.send(
            subject=subject,
            body=summary,
            payload=_payload,
        )
        self._mark_card_queued(_payload["notification_id"])
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "setup_investigation",
                f"Integration setup plan: {domain} — {outcome}",
                {"domain": domain, "outcome": outcome},
            )
        except Exception:  # nosec B110
            pass
        return ToolResult(
            tool_name="finish_setup_plan",
            success=True,
            output=summary,
            awaiting_approval=True,
        )

    async def _fetch_url(self, url: str) -> ToolResult:
        """GET an external URL for diagnostic verification (read-only, private IPs blocked)."""
        import urllib.parse
        import urllib.request

        allow_wan = getattr(_config_mod, "ALLOW_DIAGNOSTIC_WAN", True)
        if not allow_wan:
            return ToolResult(
                tool_name="fetch_url",
                success=False,
                output="",
                error="ALLOW_DIAGNOSTIC_WAN is disabled in config.",
            )

        if not url.startswith(("http://", "https://")):
            return ToolResult(
                tool_name="fetch_url",
                success=False,
                output="",
                error="Only http:// and https:// URLs are allowed.",
            )

        from agents.ha_update_manager import (
            _is_alert_only,
            _rewrite_github_release_url,
        )

        # A github.com release page is ~200 KB of markup with the notes far past
        # the output cap; the API form returns just the notes body (#1029).
        if url.startswith(("https://github.com/", "http://github.com/")) and (
            "/releases/tag/" in url
        ):
            url = _rewrite_github_release_url(url)
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname or ""
        if _host_is_blocked(hostname):
            return ToolResult(
                tool_name="fetch_url",
                success=False,
                output="",
                error=f"Blocked: {hostname!r} is a private/reserved address.",
            )

        if url in self._fetched_urls:
            return ToolResult(
                tool_name="fetch_url",
                success=True,
                output=(
                    "[Already fetched this URL in this session — same content as before."
                    " Do not fetch it again; use what you have.]\n"
                    + self._fetched_urls[url]
                ),
            )

        timeout = int(getattr(_config_mod, "DIAGNOSTIC_WAN_TIMEOUT_SECONDS", 60))
        req = urllib.request.Request(url, headers={"User-Agent": "pueo-diagnostic/1.0"})
        try:

            def _do_fetch() -> tuple[str, bytes]:
                resp = _ssrf_open(req, timeout)
                ct = resp.headers.get("Content-Type", "")
                return ct, resp.read()

            content_type, raw = await asyncio.get_event_loop().run_in_executor(
                None, _do_fetch
            )
        except Exception as exc:
            return ToolResult(
                tool_name="fetch_url",
                success=False,
                output="",
                error=str(exc),
            )

        text = raw.decode("utf-8", errors="replace")
        # For GitHub API release JSON the full payload can be 80 KB+ with the
        # assets array appearing before the body field.  Extract just the fields
        # the agent needs so body is never truncated by the 8 000-char cap.
        if hostname == "api.github.com":
            import json as _json

            try:
                _data = _json.loads(text)
                text = _json.dumps(
                    {
                        k: _data.get(k, "")
                        for k in ("tag_name", "name", "published_at", "body")
                    },
                    indent=2,
                )
                # Real notes for the pending update's release count as obtained.
                _pending = self._pending_update_status
                _pending_url = getattr(_pending, "release_url", None)
                if (
                    _pending_url
                    and _rewrite_github_release_url(_pending_url) == url
                    and not _is_alert_only(str(_data.get("body") or ""))
                ):
                    self._release_notes_completeness = "complete"
            except Exception:  # nosec B110
                pass
        elif "text/html" in content_type:
            from utils.knowledge.ha_blog_scraper import html_to_text as _html_to_text

            fragment = parsed.fragment or ""
            extracted = _html_to_text(text, fragment=fragment)
            if extracted:
                text = extracted
        text = text[:_MAX_FETCH_URL_CHARS]
        self._fetched_urls[url] = text
        return ToolResult(tool_name="fetch_url", success=True, output=text)

    async def _search_ha_docs(self, query: str) -> ToolResult:
        """Search the HA documentation site via Algolia (WAN-gated)."""
        import json
        import urllib.parse
        import urllib.request

        allow_wan = getattr(_config_mod, "ALLOW_DIAGNOSTIC_WAN", True)
        if not allow_wan:
            return ToolResult(
                tool_name="search_ha_docs",
                success=False,
                output="",
                error="search_ha_docs requires ALLOW_DIAGNOSTIC_WAN=true in config.",
            )

        # HA docs use Algolia; query the public search-only API key endpoint.
        algolia_app = "LVNQ19NOSP"
        algolia_key = "c7cd23ba07a1e3cdda21d29ae0a53e98"
        algolia_index = "home-assistant"
        url = (
            f"https://{algolia_app}-dsn.algolia.net/1/indexes/{algolia_index}/query"
            f"?x-algolia-application-id={algolia_app}"
            f"&x-algolia-api-key={algolia_key}"
        )
        payload = json.dumps(
            {
                "query": query,
                "hitsPerPage": 5,
                "attributesToRetrieve": ["hierarchy", "url", "content"],
                "attributesToHighlight": [],
            }
        ).encode()
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "pueo-diagnostic/1.0",
            },
            method="POST",
        )
        try:
            raw = await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: urllib.request.urlopen(req, timeout=15).read(),  # nosec B310
            )
        except Exception as exc:
            return ToolResult(
                tool_name="search_ha_docs",
                success=False,
                output="",
                error=str(exc),
            )

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            return ToolResult(
                tool_name="search_ha_docs",
                success=False,
                output="",
                error=f"Failed to parse search response: {exc}",
            )

        hits = data.get("hits") or []
        if not hits:
            return ToolResult(
                tool_name="search_ha_docs",
                success=True,
                output=f"No results found for {query!r}.",
            )

        lines: list[str] = []
        for hit in hits[:5]:
            hier = hit.get("hierarchy") or {}
            title = (
                hier.get("lvl2") or hier.get("lvl1") or hier.get("lvl0") or "HA Docs"
            )
            hit_url = hit.get("url", "")
            snippet = (hit.get("content") or "")[:200].replace("\n", " ")
            lines.append(f"- {title}\n  URL: {hit_url}\n  {snippet}")

        output = "\n".join(lines)[:2000]
        return ToolResult(tool_name="search_ha_docs", success=True, output=output)

    async def _propose_patch(self, path: str, content: str) -> ToolResult:
        result = self._resolve_repo_path(path)
        if isinstance(result, str):
            return ToolResult(
                tool_name="propose_patch", success=False, output="", error=result
            )
        # Safety-critical file block list (item 85): derive canonical relative path
        # so that path aliases ("./config.py", "config.py") all hit the same check.
        # casefold() catches case variants on macOS case-insensitive FS
        # ("Config.py" → "config.py"); all frozenset entries are lowercase.
        try:
            rel = str(result.relative_to(_REPO_ROOT.resolve()))
        except ValueError:
            rel = path
        if rel.casefold() in _SAFETY_CRITICAL_PATHS:
            return ToolResult(
                tool_name="propose_patch",
                success=False,
                output="",
                error=(
                    f"Patching {rel!r} is blocked — safety-critical file. "
                    "Manual edit and security review required."
                ),
            )
        # Backup invariant chain protection (item 85): block patches that introduce
        # a new definition of backup-invariant functions — calling them is fine;
        # redefining them could silently bypass the invariant.
        for symbol in _BACKUP_INVARIANT_SYMBOLS:
            if symbol in content:
                return ToolResult(
                    tool_name="propose_patch",
                    success=False,
                    output="",
                    error=(
                        f"Patch redefines {symbol!r} — backup invariant chain is "
                        "protected. Manual edit and security review required."
                    ),
                )
        self._pending_patch[path] = content
        self._sandbox_passed = False
        self._sandbox_output = ""
        return ToolResult(
            tool_name="propose_patch",
            success=True,
            output=f"Patch staged for {path!r}. Call sandbox_code to validate.",
        )

    async def _sandbox_code(self, description: str) -> ToolResult:
        if not self._pending_patch:
            return ToolResult(
                tool_name="sandbox_code",
                success=False,
                output="",
                error="No pending patch. Call propose_patch first.",
            )
        tmpdir = Path(tempfile.mkdtemp(prefix="pueo_sandbox_"))
        try:
            shutil.copytree(
                str(_REPO_ROOT),
                str(tmpdir),
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(
                    ".venv", "__pycache__", ".git", "*.pyc", "chromadb_data"
                ),
            )
            for rel_path, file_content in self._pending_patch.items():
                target = tmpdir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(file_content)

            combined: list[str] = []
            all_passed = True

            for rel_path in self._pending_patch:
                patched_file = str(tmpdir / rel_path)
                for cmd in [
                    [sys.executable, "-m", "black", "--check", patched_file],
                    [
                        sys.executable,
                        "-m",
                        "flake8",
                        "--count",
                        "--select=E9,F63,F7,F82",
                        "--show-source",
                        "--statistics",
                        patched_file,
                    ],
                    [
                        sys.executable,
                        "-m",
                        "mypy",
                        "--ignore-missing-imports",
                        patched_file,
                    ],
                ]:
                    label = " ".join(cmd[2:])
                    try:
                        proc = await asyncio.wait_for(
                            asyncio.to_thread(
                                subprocess.run,
                                cmd,
                                capture_output=True,
                                text=True,
                                timeout=60,
                                cwd=str(tmpdir),
                            ),
                            timeout=65,
                        )
                        out = (proc.stdout + proc.stderr).strip()
                        if out:
                            combined.append(f"$ {label}\n{out}")
                        if proc.returncode != 0:
                            all_passed = False
                    except asyncio.TimeoutError:
                        combined.append(f"$ {label}\nTimeout after 60s")
                        all_passed = False

            pytest_cmd = [
                sys.executable,
                "-m",
                "pytest",
                "tests/",
                "--tb=short",
                "--ignore=tests/integration",
                "-x",
                "-q",
            ]
            try:
                proc = await asyncio.wait_for(
                    asyncio.to_thread(
                        subprocess.run,
                        pytest_cmd,
                        capture_output=True,
                        text=True,
                        timeout=60,
                        cwd=str(tmpdir),
                    ),
                    timeout=65,
                )
                out = (proc.stdout + proc.stderr).strip()
                if out:
                    combined.append(f"$ pytest tests/\n{out}")
                if proc.returncode != 0:
                    all_passed = False
            except asyncio.TimeoutError:
                combined.append("$ pytest tests/\nTimeout after 60s")
                all_passed = False

            full_output = "\n\n".join(combined)
            if len(full_output) > 3000:
                full_output = full_output[:3000]

            self._sandbox_passed = all_passed
            self._sandbox_output = full_output
            return ToolResult(
                tool_name="sandbox_code", success=all_passed, output=full_output
            )
        finally:
            shutil.rmtree(str(tmpdir), ignore_errors=True)

    async def _add_tool(
        self, name: str, description: str, parameters_schema: str, code: str
    ) -> ToolResult:
        from config import CHAT_ALLOW_TOOL_REGISTRATION, DEVELOPMENT_MODE

        if not DEVELOPMENT_MODE:
            return ToolResult(
                tool_name="add_tool",
                success=False,
                output="",
                error="Code proposals require development_mode: true in config.yaml",
            )
        if not CHAT_ALLOW_TOOL_REGISTRATION:
            return ToolResult(
                tool_name="add_tool",
                success=False,
                output="",
                error="CHAT_ALLOW_TOOL_REGISTRATION is disabled; enable it in config to register tools",
            )
        try:
            compile(code, "<string>", "exec")
        except SyntaxError as exc:
            return ToolResult(
                tool_name="add_tool",
                success=False,
                output="",
                error=f"Syntax error in proposed code: {exc}",
            )
        if not self._sandbox_passed:
            return ToolResult(
                tool_name="add_tool",
                success=False,
                output="",
                error="Run sandbox_code first and ensure all CI checks pass",
            )
        from utils.hitl.card_types import CARD_TYPE_CODE_PROPOSAL

        nid = get_correlation_id() or str(uuid.uuid4())
        await self._notifier.send(
            subject=f"Pueo: add_tool approval required — {name}",
            body=f"Register new tool: {name}\n\n{description}",
            payload={
                "notification_id": nid,
                "card_type": CARD_TYPE_CODE_PROPOSAL,
                "tool_name": name,
                "tool_description": description,
                "parameters_schema": parameters_schema,
                "code": code,
                "sandbox_output": self._sandbox_output,
            },
        )
        log.info("add_tool_queued_for_hitl", name=name, nid=nid)
        return ToolResult(
            tool_name="add_tool",
            success=False,
            output=f"Tool registration queued for approval (id={nid})",
            awaiting_approval=True,
        )

    async def _open_pr(
        self, title: str, reason: str, branch_name: Optional[str]
    ) -> ToolResult:
        if not self._pending_patch:
            return ToolResult(
                tool_name="open_pr",
                success=False,
                output="",
                error="No pending patch. Call propose_patch first.",
            )
        if not self._sandbox_passed:
            return ToolResult(
                tool_name="open_pr",
                success=False,
                output="",
                error="Run sandbox_code first and ensure all CI checks pass.",
            )
        if not title:
            return ToolResult(
                tool_name="open_pr",
                success=False,
                output="",
                error="title is required.",
            )

        if not branch_name:
            branch_name = (
                "feat/"
                + title.lower()
                .replace(" ", "-")
                .replace("/", "-")
                .replace("'", "")
                .replace('"', "")[:50]
            )

        diff_lines: list[str] = []
        for rel_path, content in self._pending_patch.items():
            diff_lines.append(f"### {rel_path}\n```\n{content}\n```")
        diff_block = "\n\n".join(diff_lines)

        pr_body = (
            f"{reason}\n\n"
            "## Changes\n\n"
            f"{diff_block}\n\n"
            "## CI\n\n"
            f"```\n{self._sandbox_output}\n```\n\n"
            "## References\n\n"
            "- [ADR 007 — Agent-generated code proposals with sandboxed CI gate]"
            "(docs/decisions/007-code-proposals.md)\n\n"
            "🤖 Generated with [Pueo](https://github.com/AndysWorth/pueo-cases)"
        )

        from utils.hitl.card_types import CARD_TYPE_OPEN_PR

        nid = get_correlation_id() or str(uuid.uuid4())
        await self._notifier.send(
            subject=f"Pueo: open_pr approval required — {title}",
            body=f"Open GitHub PR: {title}\n\n{reason}",
            payload={
                "notification_id": nid,
                "card_type": CARD_TYPE_OPEN_PR,
                "pr_title": title,
                "pr_body": pr_body,
                "branch_name": branch_name,
                "patch_files": dict(self._pending_patch),
                "sandbox_output": self._sandbox_output,
            },
        )
        log.info("open_pr_queued_for_hitl", title=title, branch=branch_name, nid=nid)
        return ToolResult(
            tool_name="open_pr",
            success=False,
            output=f"PR queued for approval (id={nid}). Branch: {branch_name!r}",
            awaiting_approval=True,
        )

    async def _enrich_fix_context(
        self,
        original_config: str,
        proposed_yaml: str,
        description: str,
    ) -> "FixEnrichment | None":
        if self._llm_client is None:
            return None

        from utils.agent.tool_registry import FixEnrichment

        from utils.core.prompts import load_prompt as _load_prompt

        base = _load_prompt("fix_enrichment")
        prompt = (
            f"{base}\n\n"
            f"Agent description: {description}\n\n"
            "Current configuration.yaml (excerpt):\n"
            f"```yaml\n{original_config[:3000]}\n```\n\n"
            "Proposed replacement:\n"
            f"```yaml\n{proposed_yaml[:3000]}\n```"
        )
        try:
            import config as _cfg
            import time as _time_te
            from utils.llm.model_options import one_shot_options, one_shot_think

            _t0_te = _time_te.monotonic()
            response = await self._llm_client.chat(
                model=_cfg.OLLAMA_MODEL,
                messages=[{"role": "user", "content": prompt}],
                options=one_shot_options(_cfg.OLLAMA_MODEL),
                format=FixEnrichment.model_json_schema(),
                think=one_shot_think(_cfg.OLLAMA_MODEL),
            )
            content = response.get("message", {}).get("content", "")
            _dur_te = (_time_te.monotonic() - _t0_te) * 1000
            try:
                from utils.debug.capture import record_one_shot as _ros

                _ros(
                    "_enrich_fix_context",
                    _cfg.OLLAMA_MODEL,
                    prompt[:500],
                    content[:500],
                    _dur_te,
                    "success",
                    _cfg.DB_PATH,
                )
            except Exception:  # nosec B110
                pass
            return FixEnrichment.model_validate_json(content)
        except Exception as exc:
            log.warning("fix_enrichment_failed", error=str(exc))
            return None

    async def _apply_fix(self, yaml_content: str, description: str) -> ToolResult:
        if self._apply_fix_used:
            log.warning("apply_fix_already_used")
            return ToolResult(
                tool_name="apply_fix",
                success=False,
                output="",
                error="apply_fix may only be called once per loop run",
            )

        from utils.repair.yaml_validator import (
            load_deprecated_keys,
            validate_proposed_fix,
        )

        try:
            original = await self._ha_ssh.read_file(CONFIG_REMOTE_PATH)
        except Exception as exc:
            return ToolResult(
                tool_name="apply_fix",
                success=False,
                output="",
                error=f"Could not read original config: {exc}",
            )

        deprecated_keys = load_deprecated_keys(_config_mod.HA_SKILLS_CACHE_DIR)
        validation = validate_proposed_fix(original, yaml_content, deprecated_keys)
        if not validation.is_safe:
            log.error("apply_fix_validation_failed", reasons=validation.reasons)
            return ToolResult(
                tool_name="apply_fix",
                success=False,
                output="",
                error=f"Content validation failed: {'; '.join(validation.reasons)}",
            )

        enrichment = await self._enrich_fix_context(original, yaml_content, description)

        from utils.agent.autonomy import RiskLevel

        from utils.hitl.card_types import CARD_TYPE_REPAIR

        nid = get_correlation_id() or str(uuid.uuid4())
        if enrichment:
            body = f"{enrichment.explanation}"
            if enrichment.suggested_fix_summary:
                body += f"\n\nSuggested fix: {enrichment.suggested_fix_summary}"
            body += f"\n\nProposed YAML:\n{yaml_content[:500]}"
        else:
            body = f"Proposed fix:\n{yaml_content[:500]}"
        approved = await self._gate.queue_for_approval(
            subject=f"Pueo: apply_fix approval required — {description}",
            body=body,
            payload={
                "notification_id": nid,
                "episode_id": self._episode_id,
                "card_type": CARD_TYPE_REPAIR,
                "severity": "HIGH",
                "description": description,
                "correlation_id": nid,
                "pending_fix_yaml": yaml_content,
                "pending_fix_description": description,
                "enrichment": enrichment.model_dump() if enrichment else None,
            },
            notifier=self._notifier,
            risk=RiskLevel.HIGH,
        )
        if not approved:
            self._mark_card_queued(nid)
            # Fix is queued for human review; the agent loop exits so the
            # dashboard can execute the fix when the human approves.
            self._apply_fix_used = True
            log.info("apply_fix_queued_for_hitl", nid=nid)
            return ToolResult(
                tool_name="apply_fix",
                success=False,
                output=f"Fix queued for approval (id={nid}); agent loop exiting",
                awaiting_approval=True,
            )

        # Backup invariant: backup before every write
        from agents.ha_agent_advanced import (
            enforce_ha_retention,
            execute_remote_backup,
            offload_backup_to_local,
            purge_local_backups,
            record_backup_slug,
        )
        from agents.ha_agent_sandbox_engine import (
            commit_atomic_swap,
            deploy_and_test_in_sandbox,
        )

        try:
            slug = await execute_remote_backup(ssh_client=self._ha_ssh)
            record_backup_slug(slug)
            await offload_backup_to_local(slug, ssh_client=self._ha_ssh)
            await enforce_ha_retention(ssh_client=self._ha_ssh)
            purge_local_backups()
        except Exception as exc:
            log.critical("apply_fix_backup_failed", error=str(exc))
            return ToolResult(
                tool_name="apply_fix",
                success=False,
                output="",
                error=f"Backup failed: {exc}",
            )

        passed = await deploy_and_test_in_sandbox(yaml_content, ssh_client=self._ha_ssh)
        if not passed:
            return ToolResult(
                tool_name="apply_fix",
                success=False,
                output="",
                error="Sandbox test failed; production not modified",
            )

        await commit_atomic_swap(yaml_content, ssh_client=self._ha_ssh)
        self._apply_fix_used = True
        log.info("apply_fix_committed", slug=slug)
        return ToolResult(
            tool_name="apply_fix",
            success=True,
            output=f"Fix applied and validated; backup slug: {slug}",
        )

    async def _verify_fix(self) -> ToolResult:
        from agents.ha_agent_sandbox_engine import execute_remote_preflight_check

        try:
            exit_code, stdout, stderr = await execute_remote_preflight_check(
                ssh_client=self._ha_ssh
            )
            if exit_code == 0:
                return ToolResult(
                    tool_name="verify_fix", success=True, output="ha core check passed"
                )
            return ToolResult(
                tool_name="verify_fix",
                success=False,
                output=stderr or stdout,
                error="ha core check failed",
            )
        except Exception as exc:
            return ToolResult(
                tool_name="verify_fix", success=False, output="", error=str(exc)
            )

    # ------------------------------------------------------------------
    # NetAlertX tools
    # ------------------------------------------------------------------

    async def _query_netalertx(self, query_type: str) -> ToolResult:
        if self._api is None:
            return ToolResult(
                tool_name="query_netalertx",
                success=False,
                output="",
                error="NetAlertX API client not configured",
            )
        try:
            data: dict | list
            if query_type == "health":
                data = await self._api.get_about()
            elif query_type == "devices":
                data = await self._api.get_devices()
            elif query_type == "events":
                data = await self._api.get_events()
            else:
                return ToolResult(
                    tool_name="query_netalertx",
                    success=False,
                    output="",
                    error=f"Unknown query_type: {query_type!r}",
                )
            return ToolResult(
                tool_name="query_netalertx",
                success=True,
                output=json.dumps(data, default=str),
            )
        except Exception as exc:
            return ToolResult(
                tool_name="query_netalertx", success=False, output="", error=str(exc)
            )

    async def _get_network_presence(self, identifier: str) -> ToolResult:
        """Look up a device's network presence in NetAlertX.

        Accepts MAC, IPv4, HA device ID, or HA entity ID.
        Resolves HA IDs → MAC/IP via the device registry when ws_client is available.
        """
        import re

        _MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$", re.IGNORECASE)
        _IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")

        result: dict = {
            "identifier": identifier,
            "present": None,
            "last_seen": None,
            "ip": None,
            "mac": None,
            "name": None,
            "vendor": None,
            "ip_changed": None,
            "netalertx_status": "not_configured",
        }

        if self._api is None:
            return ToolResult(
                tool_name="get_network_presence",
                success=True,
                output=json.dumps(result),
            )

        if not self._api.has_token:
            result["netalertx_status"] = "no_token"
            return ToolResult(
                tool_name="get_network_presence",
                success=True,
                output=json.dumps(result),
            )

        # Resolve HA device/entity ID → MAC/IP via device registry
        lookup_mac: str | None = None
        lookup_ip: str | None = None

        if _MAC_RE.match(identifier):
            lookup_mac = identifier.lower()
        elif _IP_RE.match(identifier):
            lookup_ip = identifier
        elif self._ws_client is not None:
            try:
                from utils.ha.network_identity import (
                    candidates_for_device,
                    load_config_entry_hosts,
                    load_manual_links,
                    match_netalertx,
                )

                dev_reg = await self._ws_client.get_device_registry()
                ent_reg: list[dict] = []
                # Resolve entity ID → device_id first
                target_device_id = identifier
                if "." in identifier:
                    try:
                        ent_reg = await self._ws_client.get_entity_registry()
                    except Exception:  # nosec B110
                        pass
                    for ent in ent_reg:
                        if ent.get("entity_id") == identifier:
                            target_device_id = ent.get("device_id", identifier)
                            break

                device_entry: dict = {}
                for dev in dev_reg:
                    if dev.get("id") == target_device_id:
                        device_entry = dev
                        break

                host_by_entry = await load_config_entry_hosts(self._ha_ssh)
                manual_links = await asyncio.to_thread(load_manual_links, self._db_path)
                candidates = candidates_for_device(
                    device_entry, host_by_entry, manual_links
                )
                nax_all = await self._api.get_devices()
                result["netalertx_status"] = "ok"
                nax_match, method = match_netalertx(candidates, nax_all)
                if nax_match is not None:
                    result["present"] = bool(nax_match.get("devPresentLastScan"))
                    result["last_seen"] = nax_match.get("devLastSeen") or nax_match.get(
                        "devLastConnection"
                    )
                    result["ip"] = nax_match.get("devLastIP")
                    result["mac"] = (nax_match.get("devMac") or "").lower() or None
                    result["name"] = nax_match.get("devName") or nax_match.get(
                        "devAlias"
                    )
                    result["vendor"] = nax_match.get("devVendor")
                    prev_ip = nax_match.get("devScanIPv4") or nax_match.get(
                        "devFirstIP"
                    )
                    result["ip_changed"] = (
                        bool(prev_ip and prev_ip != result["ip"]) if prev_ip else None
                    )
                    result["match_method"] = method
                elif method == "unmapped":
                    result["present"] = None
                    result["netalertx_status"] = "unmapped"
                else:
                    result["present"] = None
                    result["netalertx_status"] = "not_in_netalertx"

                return ToolResult(
                    tool_name="get_network_presence",
                    success=True,
                    output=json.dumps(result, default=str),
                )
            except Exception:  # nosec B110
                pass

        try:
            devices = await self._api.get_devices()
            result["netalertx_status"] = "ok"
            match: dict | None = None
            for dev in devices:
                dev_mac = (dev.get("devMac") or "").lower()
                dev_ip = dev.get("devLastIP") or ""
                if lookup_mac and dev_mac == lookup_mac:
                    match = dev
                    break
                if lookup_ip and dev_ip == lookup_ip:
                    match = dev
                    break

            if match is not None:
                result["present"] = bool(match.get("devPresentLastScan"))
                result["last_seen"] = match.get("devLastSeen") or match.get(
                    "devLastConnection"
                )
                result["ip"] = match.get("devLastIP")
                result["mac"] = (match.get("devMac") or "").lower() or None
                result["name"] = match.get("devName") or match.get("devAlias")
                result["vendor"] = match.get("devVendor")
                prev_ip = match.get("devScanIPv4") or match.get("devFirstIP")
                result["ip_changed"] = (
                    bool(prev_ip and prev_ip != result["ip"]) if prev_ip else None
                )
            else:
                result["present"] = None
                result["netalertx_status"] = "not_in_netalertx"

        except Exception as exc:  # nosec B110
            result["netalertx_status"] = "error"
            log.warning(
                "get_network_presence_failed", identifier=identifier, error=str(exc)
            )
            return ToolResult(
                tool_name="get_network_presence",
                success=False,
                output="",
                error=str(exc),
            )

        return ToolResult(
            tool_name="get_network_presence",
            success=True,
            output=json.dumps(result, default=str),
        )

    async def _investigate_device(self, ip: str) -> ToolResult:
        """Enrich an IP address with MAC, vendor, hostname, and NetAlertX context."""
        from agents.ha_notification_manager import _parse_ip, enrich_http_login

        if not ip or _parse_ip(ip) is None:
            return ToolResult(
                tool_name="investigate_device",
                success=False,
                output="",
                error=f"Invalid IP address: {ip!r}",
            )
        try:
            context = await enrich_http_login(
                ip,
                netalertx_client=self._api,
                ws_client=self._ws_client,
            )
            return ToolResult(
                tool_name="investigate_device",
                success=True,
                output=json.dumps(context, default=str),
            )
        except Exception as exc:
            return ToolResult(
                tool_name="investigate_device",
                success=False,
                output="",
                error=str(exc),
            )

    async def _get_dashboard_entity_health(
        self, dashboard: Optional[str] = None, view: Optional[str] = None
    ) -> ToolResult:
        """Check Lovelace dashboards for entity references not in the entity registry."""
        from utils.ha.lovelace_utils import (
            _extract_entity_refs,
            _fuzzy_candidates,
            find_entity_replacements,
        )

        if self._ws_client is None:
            return ToolResult(
                tool_name="get_dashboard_entity_health",
                success=False,
                output="",
                error="HA WebSocket client not available — check HA_API_TOKEN config",
            )
        try:
            from utils.ha.ha_ws_client import LovelaceConfigNotFound

            named = await self._ws_client.get_lovelace_dashboards()
            url_paths: list[Optional[str]] = [None]
            url_paths += [d.get("url_path") for d in named if d.get("url_path")]
            if dashboard:
                # Build case-insensitive lookup: lower(url_path or title) → canonical url_path
                named_lookup: dict[str, Optional[str]] = {}
                for d in named:
                    url = d.get("url_path")
                    title = d.get("title", "")
                    if url:
                        named_lookup[url.lower()] = url
                    if title:
                        named_lookup[title.lower()] = url
                key = dashboard.lower()
                if key not in named_lookup:
                    log.warning("dashboard_not_found_in_list", requested=dashboard)
                    url_paths = [None]
                else:
                    canonical = named_lookup[key]
                    url_paths = [canonical]

            registry_entries = await self._ws_client.get_entity_registry()
            device_entries = await self._ws_client.get_device_registry()
            # Entities with disabled_by set show as "Entity not found" in Lovelace
            # exactly like absent entities, so treat them the same way.
            active_ids: set[str] = set()
            disabled_ids: dict[str, str] = {}
            for e in registry_entries:
                eid = e.get("entity_id", "")
                if not eid:
                    continue
                disabled_by = e.get("disabled_by")
                if disabled_by:
                    disabled_ids[eid] = str(disabled_by)
                else:
                    active_ids.add(eid)

            missing: list[str] = []
            for url_path in url_paths:
                try:
                    cfg = await self._ws_client.get_lovelace_config(url_path)
                except LovelaceConfigNotFound:
                    missing.append(
                        f"Dashboard '{url_path}': config not accessible"
                        " (file-mode dashboard — cannot check entity refs)"
                    )
                    continue
                except Exception as exc:
                    log.warning(
                        "dashboard_config_fetch_failed",
                        url_path=url_path,
                        error=str(exc),
                    )
                    continue
                label = url_path or "default"
                refs = _extract_entity_refs(cfg)
                if view:
                    view_lower = view.lower()
                    refs = [
                        r
                        for r in refs
                        if r.view_title.lower() == view_lower
                        or (r.view_path and r.view_path.lower() == view_lower)
                    ]
                for ref in refs:
                    if ref.entity_id in active_ids:
                        continue
                    if ref.entity_id in disabled_ids:
                        reason = disabled_ids[ref.entity_id]
                        missing.append(
                            f"Dashboard '{label}' / view '{ref.view_title}' / "
                            f"{ref.path}: {ref.entity_id} is disabled"
                            f" ({reason}) — re-enable via HA Settings > Integrations"
                        )
                    else:
                        # Try cross-domain matcher first; fall back to same-domain fuzzy.
                        replacements = []
                        if self._rest_client is not None:
                            try:
                                replacements = await find_entity_replacements(
                                    ref.entity_id,
                                    self._rest_client,
                                    registry_entries,
                                    device_entries,
                                )
                            except (
                                Exception
                            ):  # nosec B110 — cross-domain matcher is best-effort
                                pass
                        if replacements:
                            parts = []
                            for r in replacements:
                                tag = " [exact]" if r.confidence == "exact_name" else ""
                                sx = " [was switch_as_x]" if r.was_switch_as_x else ""
                                parts.append(f"{r.entity_id}{tag}{sx} ({r.reason})")
                            suggestion = (
                                f" (suggested replacements: {'; '.join(parts)})"
                            )
                        else:
                            candidates = _fuzzy_candidates(ref.entity_id, active_ids)
                            suggestion = (
                                f" (possible replacements: {', '.join(candidates)})"
                                if candidates
                                else ""
                            )
                        missing.append(
                            f"Dashboard '{label}' / view '{ref.view_title}' / "
                            f"{ref.path}: {ref.entity_id} not found{suggestion}"
                        )

            if not missing:
                return ToolResult(
                    tool_name="get_dashboard_entity_health",
                    success=True,
                    output="All dashboard entity references are valid.",
                )
            return ToolResult(
                tool_name="get_dashboard_entity_health",
                success=True,
                output="\n".join(missing),
            )
        except Exception as exc:
            return ToolResult(
                tool_name="get_dashboard_entity_health",
                success=False,
                output="",
                error=str(exc),
            )

    async def _get_dashboard_config(
        self, dashboard: Optional[str] = None, view: Optional[str] = None
    ) -> ToolResult:
        """Return the raw cards JSON for a Lovelace dashboard (or one view)."""
        if self._ws_client is None:
            return ToolResult(
                tool_name="get_dashboard_config",
                success=False,
                output="",
                error="HA WebSocket client not available — check HA_API_TOKEN config",
            )
        try:
            from utils.ha.ha_ws_client import LovelaceConfigNotFound

            named = await self._ws_client.get_lovelace_dashboards()
            url_path: Optional[str] = None
            if dashboard:
                named_lookup: dict[str, Optional[str]] = {}
                for d in named:
                    url = d.get("url_path")
                    title = d.get("title", "")
                    if url:
                        named_lookup[url.lower()] = url
                    if title:
                        named_lookup[title.lower()] = url
                key = dashboard.lower()
                if key not in named_lookup:
                    known = ", ".join(
                        sorted(d.get("title") or d.get("url_path", "") for d in named)
                    )
                    return ToolResult(
                        tool_name="get_dashboard_config",
                        success=False,
                        output="",
                        error=(
                            f"Dashboard {dashboard!r} not found. "
                            f"Known dashboards: {known or '(none)'}."
                        ),
                    )
                url_path = named_lookup[key]

            try:
                cfg = await self._ws_client.get_lovelace_config(url_path)
            except LovelaceConfigNotFound as exc:
                return ToolResult(
                    tool_name="get_dashboard_config",
                    success=False,
                    output="",
                    error=str(exc),
                )

            views = cfg.get("views", [])
            if view:
                view_lower = view.lower()
                views = [
                    v
                    for v in views
                    if isinstance(v, dict)
                    and (
                        str(v.get("title") or "").lower() == view_lower
                        or str(v.get("path") or "").lower() == view_lower
                    )
                ]
                if not views:
                    all_views = ", ".join(
                        str(v.get("title") or v.get("path") or "unnamed")
                        for v in cfg.get("views", [])
                        if isinstance(v, dict)
                    )
                    return ToolResult(
                        tool_name="get_dashboard_config",
                        success=False,
                        output="",
                        error=(
                            f"View {view!r} not found in dashboard "
                            f"{dashboard or 'default'}. "
                            f"Available views: {all_views or '(none)'}."
                        ),
                    )

            import json as _json

            label = dashboard or "default"
            raw = _json.dumps({"views": views}, indent=2)
            import config as _config
            from utils.core.context import truncate_to_budget

            trimmed = truncate_to_budget(raw, max_tokens=_config.MAX_PROMPT_TOKENS)
            output_str = f"Dashboard '{label}' config:\n{trimmed}"
            return ToolResult(
                tool_name="get_dashboard_config",
                success=True,
                output=output_str,
            )
        except Exception as exc:
            return ToolResult(
                tool_name="get_dashboard_config",
                success=False,
                output="",
                error=str(exc),
            )

    async def _propose_dashboard_edit(
        self,
        old_entity_id: str,
        reason: str,
        dashboard: Optional[str] = None,
        new_entity_id: Optional[str] = None,
        was_switch_as_x: bool = False,
    ) -> ToolResult:
        """Validate and queue a HITL card to replace/remove a Lovelace entity reference."""
        import json as _json

        if not old_entity_id:
            return ToolResult(
                tool_name="propose_dashboard_edit",
                success=False,
                output="",
                error="old_entity_id is required",
            )
        if self._ws_client is None:
            return ToolResult(
                tool_name="propose_dashboard_edit",
                success=False,
                output="",
                error="HA WebSocket client not available — check HA_API_TOKEN config",
            )

        try:
            from utils.ha.ha_ws_client import LovelaceConfigNotFound

            # Resolve dashboard → url_path
            named = await self._ws_client.get_lovelace_dashboards()
            url_path: Optional[str] = None
            if dashboard:
                named_lookup: dict[str, Optional[str]] = {}
                for d in named:
                    url = d.get("url_path")
                    title = d.get("title", "")
                    if url:
                        named_lookup[url.lower()] = url
                    if title:
                        named_lookup[title.lower()] = url
                key = dashboard.lower()
                if key not in named_lookup:
                    known = ", ".join(
                        sorted(d.get("title") or d.get("url_path", "") for d in named)
                    )
                    return ToolResult(
                        tool_name="propose_dashboard_edit",
                        success=False,
                        output="",
                        error=(
                            f"Dashboard {dashboard!r} not found. "
                            f"Known dashboards: {known or '(none)'}."
                        ),
                    )
                url_path = named_lookup[key]

            # Fetch the dashboard config and confirm old_entity_id is present.
            try:
                cfg = await self._ws_client.get_lovelace_config(url_path)
            except LovelaceConfigNotFound as exc:
                return ToolResult(
                    tool_name="propose_dashboard_edit",
                    success=False,
                    output="",
                    error=str(exc),
                )

            cfg_json = _json.dumps(cfg)
            if f'"{old_entity_id}"' not in cfg_json:
                return ToolResult(
                    tool_name="propose_dashboard_edit",
                    success=False,
                    output="",
                    error=(
                        f"{old_entity_id!r} not found in dashboard "
                        f"'{dashboard or 'default'}' config. "
                        "Call get_dashboard_config to confirm the entity_id before proposing."
                    ),
                )

            # For a replace: confirm new_entity_id exists in entity registry.
            if new_entity_id:
                entity_registry = await self._ws_client.get_entity_registry()
                registry_ids = {e.get("entity_id") for e in entity_registry}
                if new_entity_id not in registry_ids:
                    # Also accept entities with live state (might be YAML without unique_id).
                    states = await self._ws_client.get_states()
                    state_ids = {s.get("entity_id") for s in states}
                    if new_entity_id not in state_ids:
                        return ToolResult(
                            tool_name="propose_dashboard_edit",
                            success=False,
                            output="",
                            error=(
                                f"Replacement entity {new_entity_id!r} not found in the "
                                "entity registry or state machine. "
                                "Verify the entity_id with check_entity_status first."
                            ),
                        )

            action = "replace" if new_entity_id else "remove"
            from utils.agent.autonomy import RiskLevel
            from utils.hitl.card_types import CARD_TYPE_DASHBOARD_ENTITY
            from utils.hitl.hitl_tracker import stable_nid

            label = dashboard or "default"
            title = (
                f"Dashboard edit: replace {old_entity_id} in '{label}'"
                if action == "replace"
                else f"Dashboard edit: remove {old_entity_id} from '{label}'"
            )
            body_parts = [reason]
            if was_switch_as_x:
                body_parts.append(
                    "Note: the old entity was a 'show switch as fan/light/cover' helper "
                    "(switch_as_x). It can be recreated in HA → Settings → Devices & "
                    "Services → Helpers if needed."
                )
            body = "\n\n".join(body_parts)

            card_key = f"dashboard_entity:{old_entity_id}"
            nid = stable_nid(card_key)
            payload: dict = {
                "notification_id": nid,
                "episode_id": self._episode_id,
                "card_type": CARD_TYPE_DASHBOARD_ENTITY,
                "suppression_key": card_key,
                "entity_id": old_entity_id,
                "action": action,
                "url_path": url_path,
                "reason": reason,
                "was_switch_as_x": was_switch_as_x,
            }
            if new_entity_id:
                payload["proposed_entity_id"] = new_entity_id

            approved = await self._gate.queue_for_approval(
                subject=title,
                body=body,
                payload=payload,
                notifier=self._notifier,
                risk=RiskLevel.LOW,
            )
            if not approved:
                self._mark_card_queued(nid)
                log.info(
                    "propose_dashboard_edit_queued_for_hitl",
                    nid=nid,
                    old_entity_id=old_entity_id,
                    action=action,
                )
                return ToolResult(
                    tool_name="propose_dashboard_edit",
                    success=False,
                    output=(
                        f"Dashboard edit queued for approval (id={nid}); "
                        "agent loop exiting"
                    ),
                    awaiting_approval=True,
                )

            # Auto-approved: perform the actual edit now.
            import datetime as _dt

            from utils.ha.lovelace_edit import remove_entity_refs, replace_entity_refs
            from paths import get_dirs

            if action == "replace" and new_entity_id:
                updated_cfg, n_changes = replace_entity_refs(
                    cfg, old_entity_id, new_entity_id
                )
            else:
                updated_cfg, n_changes = remove_entity_refs(cfg, old_entity_id)

            if n_changes == 0:
                return ToolResult(
                    tool_name="propose_dashboard_edit",
                    success=False,
                    output="",
                    error=(
                        f"{old_entity_id!r} not found in dashboard config "
                        f"'{label}' — no edit made"
                    ),
                )

            snapshots_dir = get_dirs().state_dir / "lovelace_snapshots"
            snapshots_dir.mkdir(parents=True, exist_ok=True)
            ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            snapshot_path = snapshots_dir / f"{label}_{ts}.json"
            snapshot_path.write_text(_json.dumps(cfg, indent=2))

            await self._ws_client.save_lovelace_config(updated_cfg, url_path)

            log.info(
                "propose_dashboard_edit_auto_applied",
                nid=nid,
                old_entity_id=old_entity_id,
                new_entity_id=new_entity_id,
                n_changes=n_changes,
            )
            return ToolResult(
                tool_name="propose_dashboard_edit",
                success=True,
                output=(
                    f"Dashboard edit applied (id={nid}): "
                    f"{n_changes} reference(s) updated."
                ),
            )
        except Exception as exc:
            return ToolResult(
                tool_name="propose_dashboard_edit",
                success=False,
                output="",
                error=str(exc),
            )

    @staticmethod
    def _is_print_only_code(code: str) -> bool:
        """Return True when every print() arg is a constant and the code reads no input.

        Detects code that only prints literal text the model wrote itself — no file I/O,
        no DB reads, no subprocess — and would just launder invented text as evidence.
        """
        _INPUT_NAMES = {
            "open",
            "sqlite3",
            "httpx",
            "urllib",
            "requests",
            "subprocess",
            "listdir",
            "glob",
        }
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return False

        has_print = False
        for node in ast.walk(tree):
            # Any name that implies real input → not print-only
            if isinstance(node, ast.Name) and node.id in _INPUT_NAMES:
                return False
            if isinstance(node, ast.Attribute) and node.attr in {
                "read_text",
                "read_bytes",
                "open",
                "connect",
                "listdir",
            }:
                return False
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in _INPUT_NAMES:
                        return False
            if isinstance(node, ast.ImportFrom):
                if node.module and node.module.split(".")[0] in _INPUT_NAMES:
                    return False
            # Check whether it's a print() call with all-constant args
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                has_print = True
                for arg in node.args:
                    if not _is_ast_constant(arg):
                        return False

        return has_print

    async def _execute_local_python(self, code: str, description: str) -> ToolResult:
        """Run a Python snippet locally in the Pueo venv for diagnostic analysis."""
        _OUTPUT_CAP = 8000
        _STDERR_CAP = 2000

        if self._is_print_only_code(code):
            return ToolResult(
                tool_name="execute_local_python",
                success=False,
                output="",
                error=(
                    "this code only prints text you wrote; "
                    "call a tool that reads the data"
                ),
            )

        _OUTPUT_LABEL = "[computed by your own code — not HA evidence]\n"
        temp_dir = tempfile.mkdtemp(prefix="pueo_diag_")
        try:
            script_path = Path(temp_dir) / "diagnostic.py"
            script_path.write_text(code)

            def _run() -> subprocess.CompletedProcess:  # type: ignore[type-arg]
                return subprocess.run(  # nosec B603 — runs user-supplied code in a temp dir; chat-only tool
                    [sys.executable, str(script_path)],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    cwd=temp_dir,
                )

            proc = await asyncio.to_thread(_run)
            stdout = proc.stdout[:_OUTPUT_CAP]
            stderr = proc.stderr[:_STDERR_CAP]
            combined = stdout
            if stderr:
                combined = (
                    combined + ("\n--- stderr ---\n" if combined else "") + stderr
                )
            if proc.returncode != 0:
                return ToolResult(
                    tool_name="execute_local_python",
                    success=False,
                    output=combined,
                    error=f"Script exited with code {proc.returncode}",
                )
            return ToolResult(
                tool_name="execute_local_python",
                success=True,
                output=_OUTPUT_LABEL + (combined or "(no output)"),
            )
        except subprocess.TimeoutExpired:
            return ToolResult(
                tool_name="execute_local_python",
                success=False,
                output="",
                error="Script timed out after 60s",
            )
        except Exception as exc:
            return ToolResult(
                tool_name="execute_local_python",
                success=False,
                output="",
                error=str(exc),
            )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    async def _switch_model(self, model_name: Optional[str]) -> ToolResult:
        """Auto-select or explicitly set the active Ollama model."""
        from utils.disk.hardware import (
            apply_model_selection,
            detect_local_hardware,
            list_ollama_models,
            recommend_model,
            select_best_model,
        )

        previous = _config_mod.OLLAMA_MODEL
        try:
            if model_name:
                available = await asyncio.to_thread(list_ollama_models)
                names = [m.name for m in available]
                if model_name not in names:
                    return ToolResult(
                        tool_name="switch_model",
                        success=False,
                        output="",
                        error=f"Model {model_name!r} is not installed. "
                        f"Installed: {', '.join(names) or 'none'}",
                    )
                selected = model_name
            else:
                profile = await asyncio.to_thread(detect_local_hardware)
                available = await asyncio.to_thread(list_ollama_models)
                candidate = recommend_model(profile, available)
                if candidate is None:
                    return ToolResult(
                        tool_name="switch_model",
                        success=False,
                        output="",
                        error="No suitable tools-capable model found for this hardware.",
                    )
                selected = candidate

            await asyncio.to_thread(apply_model_selection, selected)
            profile = await asyncio.to_thread(detect_local_hardware)
            result = {
                "previous_model": previous,
                "selected_model": selected,
                "hardware": {"chip": profile.chip, "ram_gb": profile.ram_gb},
                "auto_selected": model_name is None,
            }
            import json as _json

            return ToolResult(
                tool_name="switch_model", success=True, output=_json.dumps(result)
            )
        except Exception as exc:
            return ToolResult(
                tool_name="switch_model", success=False, output="", error=str(exc)
            )

    async def _restart_netalertx(self) -> ToolResult:
        import uuid as _uuid

        from netalertx.installer import resolve_addon_slug
        from utils.agent.autonomy import RiskLevel
        from utils.hitl.card_types import CARD_TYPE_HA_COMMAND

        slug = resolve_addon_slug()
        if slug:
            cmd = f"ha apps restart {slug}"
            # Gate at MEDIUM — same risk tier as ha apps restart <slug> in ADR 041.
            if not self._gate.should_auto_execute(RiskLevel.MEDIUM):
                nid = get_correlation_id() or str(_uuid.uuid4())
                approved = await self._gate.queue_for_approval(
                    subject=f"Pueo: restart NetAlertX ({slug})",
                    body=f"Command: {cmd}\nRisk: MEDIUM",
                    payload={
                        "notification_id": nid,
                        "card_type": CARD_TYPE_HA_COMMAND,
                        "command": cmd,
                        "risk": "MEDIUM",
                        "reason": "restart_netalertx tool",
                        "episode_id": self._episode_id,
                    },
                    notifier=self._notifier,
                    risk=RiskLevel.MEDIUM,
                )
                if not approved:
                    self._mark_card_queued(nid)
                    log.info("restart_netalertx_queued_for_hitl", nid=nid, slug=slug)
                    return ToolResult(
                        tool_name="restart_netalertx",
                        success=False,
                        output=f"Restart queued for approval (id={nid}); agent loop exiting",
                        awaiting_approval=True,
                    )
            try:
                exit_code, stdout, stderr = await self._ha_ssh.run(cmd, check=False)
            except Exception as exc:
                return ToolResult(
                    tool_name="restart_netalertx",
                    success=False,
                    output="",
                    error=str(exc),
                )
            if exit_code != 0:
                return ToolResult(
                    tool_name="restart_netalertx",
                    success=False,
                    output=stdout,
                    error=f"exit {exit_code}: {(stderr.strip() or stdout.strip() or '(no output)')[:500]}",
                )
            # Post-restart verification — skip when no API client is wired.
            if self._api is not None:
                return await self._verify_restart_netalertx(slug)
            return ToolResult(
                tool_name="restart_netalertx",
                success=True,
                output=stdout or stderr or "container restarted",
            )

        # Docker mode: no gate, no structured verification.
        cmd_docker = f"docker restart {self._container}"
        ssh = self._nax_ssh or self._ha_ssh
        try:
            _, stdout, stderr = await ssh.run(cmd_docker, check=False)
            if self._api is not None:
                try:
                    await self._api.trigger_scan()
                except Exception:  # nosec B110 — scan trigger is best-effort
                    pass
            return ToolResult(
                tool_name="restart_netalertx",
                success=True,
                output=stdout or stderr or "container restarted",
            )
        except Exception as exc:
            return ToolResult(
                tool_name="restart_netalertx", success=False, output="", error=str(exc)
            )

    async def _verify_restart_netalertx(self, slug: str) -> ToolResult:
        """Poll get_about() after a restart; on persistent failure restore LKG and send a HIGH card."""
        import asyncio as _asyncio
        import sqlite3 as _sqlite3

        from netalertx.app_conf import conf_path_for_slug
        from utils.ha.app_configs import resolve_app_config_root
        from utils.hitl.card_types import CARD_TYPE_NETALERTX_HEAL
        from utils.hitl.hitl_tracker import mark_card_sent, should_send_card, stable_nid

        import utils.agent.tool_executor as _te_mod

        poll_interval = _te_mod._RESTART_VERIFY_POLL_INTERVAL_S
        max_attempts = _te_mod._RESTART_VERIFY_MAX_ATTEMPTS

        for attempt in range(max_attempts):
            await _asyncio.sleep(poll_interval)
            try:
                await self._api.get_about()  # type: ignore[union-attr]
                # Verified — best-effort scan trigger.
                try:
                    await self._api.trigger_scan()  # type: ignore[union-attr]
                except Exception:  # nosec B110
                    pass
                return ToolResult(
                    tool_name="restart_netalertx",
                    success=True,
                    output=(
                        f"NetAlertX restarted and verified up after "
                        f"{int((attempt + 1) * poll_interval)}s"
                    ),
                )
            except Exception:
                if attempt < max_attempts - 1:
                    continue

        # All verification polls failed — attempt LKG rollback.
        rollback_ok = False
        rollback_error = ""
        try:
            root = await resolve_app_config_root(self._ha_ssh)
            path = conf_path_for_slug(slug, root)
            lkg_path = path + ".pueo-lkg"
            lkg_text = await self._ha_ssh.read_file(lkg_path)
            await self._ha_ssh.write_file(path, lkg_text)
            await self._ha_ssh.run(f"ha apps restart {slug}", check=False)
            for _ in range(max_attempts):
                await _asyncio.sleep(poll_interval)
                try:
                    await self._api.get_about()  # type: ignore[union-attr]
                    rollback_ok = True
                    break
                except Exception:  # nosec B112 — poll loop; exhaustion handled above
                    continue
        except (FileNotFoundError, OSError) as exc:
            rollback_error = f"no LKG backup: {exc}"
        except Exception as exc:
            rollback_error = str(exc)

        # Send HIGH card regardless of rollback outcome.
        try:
            card_key = f"netalertx_restart_failed:{slug}"
            nid = stable_nid(card_key)
            rollback_note = (
                "LKG rollback succeeded — verify NetAlertX is operational."
                if rollback_ok
                else f"LKG rollback failed ({rollback_error}) — manual recovery needed."
            )
            subject = "Pueo: NetAlertX did not recover after restart"
            body = f"{rollback_note}\n\nSlug: {slug}"
            with _sqlite3.connect(self._db_path) as conn:
                if should_send_card(conn, card_key):
                    await self._notifier.send(
                        subject=subject,
                        body=body,
                        payload={
                            "notification_id": nid,
                            "card_type": CARD_TYPE_NETALERTX_HEAL,
                            "severity": "HIGH",
                            "slug": slug,
                            "rollback_ok": rollback_ok,
                            "rollback_error": rollback_error,
                            "episode_id": self._episode_id,
                        },
                    )
                    mark_card_sent(conn, card_key, CARD_TYPE_NETALERTX_HEAL, subject)
        except Exception as exc:  # nosec B110
            log.error("netalertx_restart_card_failed", error=str(exc))

        status = (
            "LKG rollback succeeded"
            if rollback_ok
            else f"LKG rollback failed: {rollback_error}"
        )
        return ToolResult(
            tool_name="restart_netalertx",
            success=False,
            output="",
            error=f"NetAlertX did not recover after restart. {status}. HIGH card sent.",
        )

    async def _rewrite_netalertx_conf(self, overrides: dict) -> ToolResult:
        import uuid as _uuid2

        from netalertx.app_conf import (
            AppConfSyntaxError,
            format_value,
            merge,
            parse_check,
            write_app_conf,
        )
        from netalertx.installer import resolve_addon_slug
        from utils.agent.autonomy import RiskLevel
        from utils.hitl.card_types import CARD_TYPE_NETALERTX_HEAL

        slug = resolve_addon_slug()
        formatted = {k: format_value(v) for k, v in overrides.items()}

        if slug:
            # HA add-on mode: gate at MEDIUM then use the safe writer (backup → LKG → write)
            if not self._gate.should_auto_execute(RiskLevel.MEDIUM):
                nid = get_correlation_id() or str(_uuid2.uuid4())
                keys_preview = ", ".join(formatted.keys()) or "(none)"
                approved = await self._gate.queue_for_approval(
                    subject=f"Pueo: rewrite NetAlertX app.conf ({slug})",
                    body=f"Keys to update: {keys_preview}\nRisk: MEDIUM",
                    payload={
                        "notification_id": nid,
                        "card_type": CARD_TYPE_NETALERTX_HEAL,
                        "slug": slug,
                        "overrides": formatted,
                        "risk": "MEDIUM",
                        "episode_id": self._episode_id,
                    },
                    notifier=self._notifier,
                    risk=RiskLevel.MEDIUM,
                )
                if not approved:
                    self._mark_card_queued(nid)
                    log.info(
                        "rewrite_netalertx_conf_queued_for_hitl", nid=nid, slug=slug
                    )
                    return ToolResult(
                        tool_name="rewrite_netalertx_conf",
                        success=False,
                        output=f"Conf rewrite queued for approval (id={nid}); agent loop exiting",
                        awaiting_approval=True,
                    )
            try:
                diff = await write_app_conf(
                    self._ha_ssh,
                    slug,
                    formatted,
                    reason="tool:rewrite_netalertx_conf",
                )
                return ToolResult(
                    tool_name="rewrite_netalertx_conf",
                    success=True,
                    output=f"app.conf updated: {diff}",
                )
            except AppConfSyntaxError as exc:
                return ToolResult(
                    tool_name="rewrite_netalertx_conf",
                    success=False,
                    output="",
                    error=f"Syntax error in proposed conf — write aborted: {exc}",
                )
            except Exception as exc:
                return ToolResult(
                    tool_name="rewrite_netalertx_conf",
                    success=False,
                    output="",
                    error=str(exc),
                )

        # Docker mode: no HA backup available; apply syntax check + key validation
        from netalertx.config_validator import validate_app_conf

        docker_path = "/data/app.conf"
        ssh = self._nax_ssh or self._ha_ssh
        try:
            current = await ssh.read_file(docker_path)
        except (FileNotFoundError, OSError):
            current = ""
        merged, _ = merge(current, formatted)
        errors = parse_check(merged)
        if errors:
            return ToolResult(
                tool_name="rewrite_netalertx_conf",
                success=False,
                output="",
                error=f"Syntax error in proposed conf — write aborted: {errors[0]}",
            )
        issues = validate_app_conf(merged)
        blocking = [i for i in issues if i.severity in ("HIGH", "CRITICAL")]
        if blocking:
            reasons = [i.message for i in blocking]
            return ToolResult(
                tool_name="rewrite_netalertx_conf",
                success=False,
                output="",
                error=f"Config still invalid after merge: {'; '.join(reasons)}",
            )
        try:
            await ssh.write_file(docker_path, merged)
            return ToolResult(
                tool_name="rewrite_netalertx_conf",
                success=True,
                output="app.conf updated",
            )
        except Exception as exc:
            return ToolResult(
                tool_name="rewrite_netalertx_conf",
                success=False,
                output="",
                error=str(exc),
            )

    async def _read_netalertx_conf(self) -> ToolResult:
        """Read the current NetAlertX app.conf, redacting sensitive keys."""
        import re

        from netalertx.installer import resolve_addon_slug
        from utils.ha.app_configs import resolve_app_config_root

        _REDACT_RE = re.compile(
            r"(API_TOKEN|SMTP_\w+|PASSWORD|_PASSWORD|_PASS|api_key|API_KEY)\s*=\s*'[^']*'",
            re.IGNORECASE,
        )

        slug = resolve_addon_slug()
        if not slug:
            return ToolResult(
                tool_name="read_netalertx_conf",
                success=False,
                output="",
                error="NetAlertX addon slug is not configured — cannot read app.conf",
            )
        try:
            root = await resolve_app_config_root(self._ha_ssh)
            path = f"{root}/{slug}/config/app.conf"
            text = await self._ha_ssh.read_file(path)
        except (FileNotFoundError, OSError) as exc:
            return ToolResult(
                tool_name="read_netalertx_conf",
                success=False,
                output="",
                error=f"app.conf not found: {exc}",
            )
        except Exception as exc:
            return ToolResult(
                tool_name="read_netalertx_conf",
                success=False,
                output="",
                error=str(exc),
            )
        redacted = _REDACT_RE.sub(
            lambda m: m.group(0).split("=")[0] + "='***REDACTED***'", text
        )
        return ToolResult(
            tool_name="read_netalertx_conf",
            success=True,
            output=f"# app.conf from {path} (sensitive keys redacted)\n\n{redacted}",
        )

    def _capture_declared_runbook(self, args: dict) -> None:
        """Store runbook_followed and entries_applied from a terminal tool call."""
        val = args.get("runbook_followed")
        if val and isinstance(val, str):
            self._declared_runbook_id = val.strip() or None
        ea = args.get("entries_applied")
        if isinstance(ea, list) and ea:
            self._entries_applied = [str(x) for x in ea if x]

    def record_runbook_usage(
        self,
        strategy_ids: set[str],
        outcome: str,
        episode_id: str,
        signature: str,
        declared_runbook_id: "Optional[str]" = None,
    ) -> None:
        """Write runbook_usage rows for the declared runbook (and exact-sig match).

        When the model declares a runbook via runbook_followed, only that id (plus
        any exact-signature match already in strategy_ids) is written.  Rows start
        with outcome='pending'; a separate verifier sweep resolves them to
        'success', 'failure', or 'unverified' after the condition is checked.

        Called synchronously from asyncio.to_thread at session end.
        """
        if not self._db_path:
            return

        import config as _cfg

        min_successes = _cfg.RUNBOOK_VALIDATE_MIN_SUCCESSES
        try:
            with sqlite3.connect(self._db_path) as conn:
                # Determine which ids to write.
                # declared_runbook_id is the model's explicit declaration ("none" means
                # no runbook).  Fall back to all seen ids only when the model gave no
                # declaration at all (sessions that don't yet supply the field).
                if declared_runbook_id and declared_runbook_id.lower() != "none":
                    resolved = self._normalize_declared_runbook(
                        conn, declared_runbook_id, strategy_ids, signature
                    )
                    ids_to_write = {resolved} if resolved else set()
                elif declared_runbook_id == "none":
                    ids_to_write = set()
                else:
                    ids_to_write = set(strategy_ids)

                if not ids_to_write:
                    return
                for sid in ids_to_write:
                    conn.execute(
                        "INSERT INTO runbook_usage"
                        " (strategy_id, episode_id, signature, outcome)"
                        " VALUES (?, ?, ?, ?)",
                        (sid, episode_id or "", signature, "pending"),
                    )
                # Compute incident_key for non-chat sessions so dedup counting works.
                # incident_key = signature|subject_key|DATE(created_at).  Chat sessions
                # (not in session_outcomes with session_type!='chat') keep NULL.
                if episode_id:
                    so_row = conn.execute(
                        "SELECT subject_key FROM session_outcomes"
                        " WHERE episode_id = ? AND session_type != 'chat' LIMIT 1",
                        (episode_id,),
                    ).fetchone()
                    if so_row is not None:
                        from datetime import date as _date

                        incident_key = (
                            f"{signature}|{so_row[0] or ''}|{_date.today().isoformat()}"
                        )
                        conn.execute(
                            "UPDATE runbook_usage SET incident_key = ?"
                            " WHERE episode_id = ? AND incident_key IS NULL",
                            (incident_key, episode_id),
                        )
                conn.commit()
                for sid in ids_to_write:
                    self._auto_validate_if_eligible(conn, sid, min_successes)
        except Exception as exc:  # nosec B110
            log.warning("record_runbook_usage_failed", error=str(exc))

    @staticmethod
    def _normalize_declared_runbook(
        conn: "sqlite3.Connection",
        declared: str,
        strategy_ids: set[str],
        signature: str,
    ) -> Optional[str]:
        """Map the model's runbook_followed value to a real agent_strategies id.

        Models often drop the ``seed:`` prefix (``seed_foo.md`` instead of
        ``seed:seed_foo.md``), which would otherwise orphan the usage row.  Tries the
        value as given and with the prefix, first among ids seen this session, then
        in agent_strategies.  Falls back to the seen runbook whose signature best
        matches the session signature; returns None when nothing matches.
        """
        from utils.knowledge.runbook_distiller import _sig_specificity

        candidates = [declared]
        if not declared.startswith("seed:"):
            candidates.append(f"seed:{declared}")
        for cand in candidates:
            if cand in strategy_ids:
                return cand
        for cand in candidates:
            if conn.execute(
                "SELECT 1 FROM agent_strategies WHERE id = ?", (cand,)
            ).fetchone():
                return cand

        fallback: Optional[str] = None
        if strategy_ids and signature:
            placeholders = ",".join("?" * len(strategy_ids))
            rows = conn.execute(
                f"SELECT id, signature FROM agent_strategies"  # nosec B608
                f" WHERE id IN ({placeholders}) AND signature IS NOT NULL",
                sorted(strategy_ids),
            ).fetchall()
            best = -1
            for sid, stored_sig in rows:
                matches, spec = _sig_specificity(stored_sig, signature)
                if matches and spec > best:
                    best, fallback = spec, sid
        log.warning(
            "declared_runbook_unknown",
            declared=declared,
            fallback=fallback,
            signature=signature,
        )
        return fallback

    def _auto_validate_if_eligible(
        self, conn: "sqlite3.Connection", strategy_id: str, min_successes: int
    ) -> None:
        """Promote candidate → validated when success threshold is met with no failures.

        For family-pattern runbooks (signature ends with ':*'), counts verified
        sessions across all sibling signatures matching the prefix (ADR 052).
        Also logs a warning when a runbook accumulates 2+ failures and 0 successes.
        Syncs the updated runbook_type to Chroma after promotion.
        """
        row = conn.execute(
            "SELECT runbook_state, signature FROM agent_strategies WHERE id = ?",
            (strategy_id,),
        ).fetchone()
        if not row or row[0] != "candidate":
            return

        sig = row[1] or ""
        # Count verified successes and failures by distinct incident_key (deduped by
        # signature+subject_key+day) so the repair-loop bug cannot inflate the signal.
        # Rows with NULL incident_key are chat sessions or pre-V48 unlinked rows; excluded.
        if sig.endswith(":*"):
            # Family-pattern runbook: count across sibling signatures.
            prefix = sig[:-1]  # "update:addon:"
            success_count = conn.execute(
                "SELECT COUNT(DISTINCT incident_key) FROM runbook_usage"
                " WHERE signature LIKE ? AND verification = 'success'"
                "   AND incident_key IS NOT NULL",
                (prefix + "%",),
            ).fetchone()[0]
            failure_count = conn.execute(
                "SELECT COUNT(DISTINCT incident_key) FROM runbook_usage"
                " WHERE signature LIKE ? AND verification = 'failure'"
                "   AND incident_key IS NOT NULL",
                (prefix + "%",),
            ).fetchone()[0]
        else:
            success_count = conn.execute(
                "SELECT COUNT(DISTINCT incident_key) FROM runbook_usage"
                " WHERE strategy_id = ? AND verification = 'success'"
                "   AND incident_key IS NOT NULL",
                (strategy_id,),
            ).fetchone()[0]
            failure_count = conn.execute(
                "SELECT COUNT(DISTINCT incident_key) FROM runbook_usage"
                " WHERE strategy_id = ? AND verification = 'failure'"
                "   AND incident_key IS NOT NULL",
                (strategy_id,),
            ).fetchone()[0]

        if failure_count >= 2 and success_count == 0:
            log.warning(
                "runbook_high_failure_rate",
                strategy_id=strategy_id,
                failures=failure_count,
            )
            return

        if success_count >= min_successes and failure_count == 0:
            conn.execute(
                "UPDATE agent_strategies SET runbook_state = 'validated'"
                " WHERE id = ?",
                (strategy_id,),
            )
            conn.commit()
            log.info(
                "runbook_auto_validated",
                strategy_id=strategy_id,
                successes=success_count,
            )
            # Sync validated state to Chroma so retrieval gets the updated label/score.
            _ks = self._knowledge_store
            if _ks is not None:
                title_row = conn.execute(
                    "SELECT title, trigger_pattern, approach FROM agent_strategies"
                    " WHERE id = ?",
                    (strategy_id,),
                ).fetchone()
                if title_row:
                    title, trigger_pattern, approach = title_row
                    text = (
                        f"# {title}\n\nTrigger: {trigger_pattern}"
                        f"\n\nType: validated\n\n{approach}"
                    )
                    meta = {
                        "source": "agent_learned",
                        "title": title,
                        "trigger_pattern": trigger_pattern or "",
                        "strategy_id": strategy_id,
                        "runbook_type": "validated",
                    }
                    try:
                        import asyncio as _asyncio

                        loop = _asyncio.get_event_loop()
                        if loop.is_running():
                            loop.call_soon_threadsafe(
                                lambda: _asyncio.ensure_future(
                                    _asyncio.to_thread(
                                        _ks.upsert,
                                        "strategies",
                                        [strategy_id],
                                        [text],
                                        [meta],
                                    )
                                )
                            )
                        else:
                            _ks.upsert("strategies", [strategy_id], [text], [meta])
                    except Exception as exc:  # nosec B110
                        log.warning(
                            "runbook_validate_chroma_sync_failed", error=str(exc)
                        )

    def _get_strategy_success_rates(self, strategy_ids: list[str]) -> dict[str, float]:
        """Return {strategy_id: success_rate} for each id that has usage rows.

        success_rate = successes / total. Ids with no rows are omitted.
        Called synchronously (from asyncio.to_thread or directly in tests).
        """
        if not strategy_ids or not self._db_path:
            return {}
        placeholders = ",".join("?" * len(strategy_ids))
        try:
            with sqlite3.connect(self._db_path) as conn:
                rows = conn.execute(
                    f"SELECT strategy_id, outcome FROM runbook_usage"  # nosec B608
                    f" WHERE strategy_id IN ({placeholders})",
                    list(strategy_ids),
                ).fetchall()
        except Exception:  # nosec B110
            return {}
        counts: dict[str, list[int]] = {}  # {sid: [successes, total]}
        for sid, outcome in rows:
            if sid not in counts:
                counts[sid] = [0, 0]
            counts[sid][1] += 1
            if outcome == "success":
                counts[sid][0] += 1
        return {sid: (s / t) for sid, (s, t) in counts.items() if t > 0}

    async def _read_pueo_log(
        self,
        lines: int = 100,
        level: Optional[str] = None,
        filename: str = "pueo.log",
        after: Optional[str] = None,
        before: Optional[str] = None,
    ) -> ToolResult:
        import re as _re

        _ALLOWED = {"pueo.log", "pueo-stderr.log"}
        if filename not in _ALLOWED:
            return ToolResult(
                tool_name="read_pueo_log",
                success=False,
                output="",
                error=f"filename must be one of {sorted(_ALLOWED)}, got {filename!r}",
            )
        lines = max(1, min(lines, 500))
        log_path = _get_dirs().log_dir / filename
        if not log_path.exists():
            return ToolResult(
                tool_name="read_pueo_log",
                success=False,
                output="",
                error=f"Log file not found: {log_path}",
            )
        try:
            raw = await asyncio.to_thread(log_path.read_text, "utf-8", "replace")
            all_lines = raw.splitlines()[-lines:]
            if level:
                level_upper = level.upper()
                if filename == "pueo.log":
                    _LEVELS = {"ERROR": 3, "WARNING": 2, "INFO": 1}
                    min_rank = _LEVELS.get(level_upper, 1)
                    filtered = []
                    for line in all_lines:
                        for lvl, rank in _LEVELS.items():
                            if rank >= min_rank and (
                                f'"level":"{lvl}"' in line
                                or f'"level": "{lvl}"' in line
                                or _re.search(rf"\b{lvl}\b", line)
                            ):
                                filtered.append(line)
                                break
                    all_lines = filtered
                else:
                    # plain-text log: case-insensitive substring match
                    all_lines = [l for l in all_lines if level_upper in l.upper()]
            # Time-range filtering (pueo.log JSON lines have a "timestamp" field)
            if (after or before) and filename == "pueo.log":
                after_n = after.replace("T", " ") if after else None
                before_n = before.replace("T", " ") if before else None
                ts_re = _re.compile(r'"timestamp"\s*:\s*"([^"]+)"')
                filtered_ts = []
                for line in all_lines:
                    m = ts_re.search(line)
                    if m:
                        ts = m.group(1)[:19]  # YYYY-MM-DD HH:MM:SS
                        if after_n and ts < after_n:
                            continue
                        if before_n and ts >= before_n:
                            continue
                    filtered_ts.append(line)
                all_lines = filtered_ts
            if not all_lines:
                return ToolResult(
                    tool_name="read_pueo_log",
                    success=True,
                    output="No log lines matching the given filters",
                )
            # Cap output at ~2000 tokens (≈8000 chars)
            output = "\n".join(all_lines)
            if len(output) > 8000:
                output = output[-8000:]
                output = (
                    "[... truncated — use after/before params to narrow the window ...]\n"
                    + output
                )
            return ToolResult(
                tool_name="read_pueo_log",
                success=True,
                output=output,
            )
        except Exception as exc:
            return ToolResult(
                tool_name="read_pueo_log",
                success=False,
                output="",
                error=str(exc),
            )

    async def _search_log(
        self,
        log_name: str,
        pattern: str,
        context_lines: int = 2,
        max_matches: int = 20,
        addon_slug: Optional[str] = None,
    ) -> ToolResult:
        import re as _re

        context_lines = max(0, min(context_lines, 10))
        max_matches = max(1, min(max_matches, 100))

        # Limit HA journal fetch to the most recent 5000 lines to avoid
        # fetching tens of thousands of lines from a long-running installation.
        _SSH_COMMANDS = {
            "ha_core": "ha core logs --lines 5000",
            "ha_supervisor": "ha supervisor logs --lines 5000",
            "ha_os": "ha host logs --lines 5000",  # alias of ha_host
            "ha_host": "ha host logs --lines 5000",
        }

        if log_name in ("pueo", "pueo_stderr"):
            fname = "pueo.log" if log_name == "pueo" else "pueo-stderr.log"
            log_path = _get_dirs().log_dir / fname
            if not log_path.exists():
                return ToolResult(
                    tool_name="search_log",
                    success=False,
                    output="",
                    error=f"Log file not found: {log_path}",
                )
            try:
                raw = await asyncio.to_thread(log_path.read_text, "utf-8", "replace")
                all_lines = raw.splitlines()
            except Exception as exc:
                return ToolResult(
                    tool_name="search_log",
                    success=False,
                    output="",
                    error=str(exc),
                )
        elif log_name in _SSH_COMMANDS:
            if self._ha_ssh is None:
                return ToolResult(
                    tool_name="search_log",
                    success=False,
                    output="",
                    error=f"No SSH client available for {log_name} log search",
                )
            try:
                code, stdout, stderr = await self._ha_ssh.run(_SSH_COMMANDS[log_name])
                if code != 0:
                    raise RuntimeError(f"exit {code}: {(stderr or stdout)[:500]}")
                all_lines = stdout.splitlines()
            except Exception as exc:
                return ToolResult(
                    tool_name="search_log",
                    success=False,
                    output="",
                    error=str(exc),
                )
        elif log_name == "ha_app":
            if not addon_slug:
                return ToolResult(
                    tool_name="search_log",
                    success=False,
                    output="",
                    error="addon_slug is required when log_name='ha_app' (e.g. 'core_mosquitto')",
                )
            if not _SLUG_RE.match(addon_slug):
                return ToolResult(
                    tool_name="search_log",
                    success=False,
                    output="",
                    error=f"Invalid addon_slug: {addon_slug!r}",
                )
            if self._ha_ssh is None:
                return ToolResult(
                    tool_name="search_log",
                    success=False,
                    output="",
                    error="No SSH client available for ha_app log search",
                )
            try:
                code, stdout, stderr = await self._ha_ssh.run(
                    f"ha apps logs {addon_slug} -n 500"
                )
                if code != 0:
                    raise RuntimeError(f"exit {code}: {(stderr or stdout)[:500]}")
                all_lines = stdout.splitlines()
            except Exception as exc:
                return ToolResult(
                    tool_name="search_log",
                    success=False,
                    output="",
                    error=str(exc),
                )
        else:
            return ToolResult(
                tool_name="search_log",
                success=False,
                output="",
                error=(
                    f"Unknown log_name: {log_name!r}. "
                    "Use one of: pueo, pueo_stderr, ha_core, ha_supervisor, "
                    "ha_os, ha_host, ha_app."
                ),
            )

        try:
            regex = _re.compile(pattern, _re.IGNORECASE)
        except _re.error as exc:
            return ToolResult(
                tool_name="search_log",
                success=False,
                output="",
                error=f"Invalid regex pattern: {exc}",
            )

        results: list[str] = []
        match_count = 0
        for i, line in enumerate(all_lines):
            if regex.search(line):
                start = max(0, i - context_lines)
                end = min(len(all_lines), i + context_lines + 1)
                block = all_lines[start:end]
                results.append("\n".join(f"  {l}" for l in block))
                match_count += 1
                if match_count >= max_matches:
                    break

        if not results:
            return ToolResult(
                tool_name="search_log",
                success=True,
                output=f"No matches for pattern {pattern!r} in {log_name} log",
            )
        sep = "\n---\n"
        summary = f"{match_count} match(es) for {pattern!r} in {log_name} log:\n\n"
        output = summary + sep.join(results)
        # Cap at ~3000 tokens (≈12000 chars)
        if len(output) > 12000:
            output = (
                output[:12000]
                + "\n[... truncated — reduce max_matches or narrow pattern ...]"
            )
        return ToolResult(
            tool_name="search_log",
            success=True,
            output=output,
        )

    async def _summarize_log_window(
        self,
        log_name: str,
        after: str,
        before: str,
    ) -> ToolResult:
        import re as _re
        import json as _json

        if log_name not in ("pueo", "pueo_stderr"):
            return ToolResult(
                tool_name="summarize_log_window",
                success=False,
                output="",
                error="log_name must be 'pueo' or 'pueo_stderr'",
            )
        if not after or not before:
            return ToolResult(
                tool_name="summarize_log_window",
                success=False,
                output="",
                error="both after and before are required",
            )
        after_n = after.replace("T", " ")[:19]
        before_n = before.replace("T", " ")[:19]
        fname = "pueo.log" if log_name == "pueo" else "pueo-stderr.log"
        log_path = _get_dirs().log_dir / fname
        if not log_path.exists():
            return ToolResult(
                tool_name="summarize_log_window",
                success=False,
                output="",
                error=f"Log file not found: {log_path}",
            )
        try:
            raw = await asyncio.to_thread(log_path.read_text, "utf-8", "replace")
        except Exception as exc:
            return ToolResult(
                tool_name="summarize_log_window",
                success=False,
                output="",
                error=str(exc),
            )

        counts: dict[str, int] = {"ERROR": 0, "WARNING": 0, "INFO": 0, "other": 0}
        error_lines: list[str] = []
        warning_lines: list[str] = []
        ts_re = _re.compile(r'"timestamp"\s*:\s*"([^"]+)"')
        lvl_re = _re.compile(r'"level"\s*:\s*"([^"]+)"')

        for line in raw.splitlines():
            ts_m = ts_re.search(line)
            if not ts_m:
                continue
            ts = ts_m.group(1)[:19]
            if ts < after_n or ts >= before_n:
                continue
            lvl_m = lvl_re.search(line)
            lvl = lvl_m.group(1).upper() if lvl_m else "other"
            if lvl in counts:
                counts[lvl] += 1
            else:
                counts["other"] += 1
            if lvl == "ERROR" and len(error_lines) < 10:
                error_lines.append(line[:500])
            elif lvl == "WARNING" and len(warning_lines) < 10:
                warning_lines.append(line[:300])

        total = sum(counts.values())
        parts = [
            f"Log window: {after_n} → {before_n}",
            f"Total lines: {total} "
            f"(ERROR: {counts['ERROR']}, WARNING: {counts['WARNING']}, "
            f"INFO: {counts['INFO']}, other: {counts['other']})",
        ]
        if error_lines:
            parts.append("\n== ERRORS ==")
            parts.extend(error_lines)
        if warning_lines:
            parts.append("\n== WARNINGS ==")
            parts.extend(warning_lines)
        if not total:
            parts.append("(no log lines found in this window)")

        return ToolResult(
            tool_name="summarize_log_window",
            success=True,
            output="\n".join(parts),
        )

    async def _request_escalation(
        self,
        reason: str,
        current_hypothesis: str = "",
    ) -> ToolResult:
        import config as _config

        pref = getattr(_config, "ESCALATION_PREFERENCE", "hitl")
        log.info(
            "escalation_requested",
            reason=reason,
            preference=pref,
            hypothesis=current_hypothesis,
        )

        if pref == "cloud":
            return ToolResult(
                tool_name="request_escalation",
                success=True,
                output=(
                    "Escalation preference is 'cloud'. "
                    "The supervisor will re-run this session with the cloud LLM. "
                    f"Reason: {reason}"
                ),
            )
        elif pref == "cloud_then_hitl":
            return ToolResult(
                tool_name="request_escalation",
                success=True,
                output=(
                    "Escalation preference is 'cloud_then_hitl'. "
                    "The supervisor will attempt cloud escalation; if billing is exceeded "
                    "it will fall back to a HITL approval card. "
                    f"Reason: {reason}"
                ),
            )
        else:
            # Default: hitl — notify via the configured notifier
            if self._notifier is not None:
                try:
                    notify_body = (
                        f"The agent is stuck and cannot make further progress.\n\n"
                        f"Reason: {reason}\n"
                    )
                    if current_hypothesis:
                        notify_body += (
                            f"\nCurrent best hypothesis: {current_hypothesis}"
                        )
                    notify_body += (
                        "\n\nReview the agent session and provide additional context "
                        "or restart with a different approach."
                    )
                    await self._notifier.send(
                        subject="Agent stuck — escalation requested",
                        body=notify_body,
                        payload={"card_type": "escalation_request", "reason": reason},
                    )
                except Exception as exc:
                    log.warning("escalation_notify_failed", error=str(exc))
            return ToolResult(
                tool_name="request_escalation",
                success=True,
                output=(
                    "Escalation notification sent. "
                    "The user will be notified to review and provide guidance. "
                    f"Reason: {reason}"
                ),
            )

    # ------------------------------------------------------------------
    # Lovelace investigation tools
    # ------------------------------------------------------------------

    async def _check_entity_status(self, entity_id: str) -> ToolResult:
        """Check registry, state, and config-entry relationships for one entity."""
        if not self._ws_client:
            return ToolResult(
                tool_name="check_entity_status",
                success=False,
                output="",
                error="WS client not available",
            )
        entity_domain = entity_id.split(".")[0] if "." in entity_id else entity_id
        entity_slug = entity_id.split(".", 1)[1] if "." in entity_id else entity_id
        try:
            registry = await self._ws_client.get_entity_registry()
        except Exception as exc:
            return ToolResult(
                tool_name="check_entity_status",
                success=False,
                output="",
                error=f"entity registry fetch failed: {exc}",
            )
        states: list[dict] = []
        try:
            states = await self._ws_client.get_states()
            state_entry = next(
                (s for s in states if s.get("entity_id") == entity_id), None
            )
            has_state = state_entry is not None
            state_value = state_entry.get("state") if state_entry else None
        except Exception:
            has_state = False
            state_value = None
        try:
            all_entries = await self._ws_client.get_all_config_entries()
        except Exception:
            all_entries = []
        try:
            devices = await self._ws_client.get_device_registry()
        except Exception:
            devices = []
        try:
            components = await self._ws_client.get_ha_components()
        except Exception:
            components = []

        reg_row = next((e for e in registry if e.get("entity_id") == entity_id), None)
        in_registry = reg_row is not None

        result: dict = {
            "entity_id": entity_id,
            "in_registry": in_registry,
            "has_state": has_state,
            "state_value": state_value,
        }

        if in_registry and reg_row is not None:
            platform = reg_row.get("platform")
            config_entry_id = reg_row.get("config_entry_id")
            device_id = reg_row.get("device_id")
            area_id = reg_row.get("area_id")

            result["platform"] = platform

            if config_entry_id:
                result["config_entry_id"] = config_entry_id
                owner = next(
                    (e for e in all_entries if e.get("entry_id") == config_entry_id),
                    None,
                )
                if owner:
                    result["config_entry_title"] = owner.get("title", "")
                    result["config_entry_state"] = owner.get("state", "")

            if device_id:
                result["device_id"] = device_id
                device = next((d for d in devices if d.get("id") == device_id), None)
                if device:
                    result["device_name"] = device.get("name_by_user") or device.get(
                        "name", ""
                    )
                    result["device_model"] = device.get("model", "")
                    result["device_manufacturer"] = device.get("manufacturer", "")
                    result["device_serial"] = device.get("serial_number", "")
                    result["device_connections"] = device.get("connections", [])

                    from utils.ha.network_identity import find_device_twins

                    twins = find_device_twins(
                        device,
                        devices,
                        entity_states=states,
                        config_entries=all_entries,
                    )
                    if twins:
                        result["device_twins"] = []
                        for _t in twins:
                            _twin_eids = {
                                _e.get("entity_id")
                                for _e in registry
                                if _e.get("device_id") == _t.device_id
                            }
                            _twin_states = [
                                {
                                    "entity_id": _s.get("entity_id"),
                                    "state": _s.get("state"),
                                }
                                for _s in states
                                if _s.get("entity_id") in _twin_eids
                            ]
                            result["device_twins"].append(
                                {
                                    "device_id": _t.device_id,
                                    "device_name": _t.device_name,
                                    "integration": _t.integration,
                                    "config_entry_id": _t.config_entry_id,
                                    "entity_states": _twin_states,
                                }
                            )

            if area_id:
                result["area"] = area_id

            # Secondary context: other entries that expose this entity's platform.
            related_entries = []
            for entry in all_entries:
                ce_domain = entry.get("domain", "")
                if entity_domain == ce_domain:
                    related_entries.append(dict(entry))
                    continue
                sub_platform = f"{ce_domain}.{entity_domain}"
                if sub_platform in components:
                    enriched = dict(entry)
                    enriched["_sub_platform"] = sub_platform
                    related_entries.append(enriched)
            if related_entries:
                result[f"integrations_with_{entity_domain}_platform"] = related_entries
        else:
            # Entity not found — search for entities whose name matches the slug.
            slug_words = entity_slug.replace("_", " ").lower()
            device_names: dict[str, str] = {
                d.get("id", ""): (d.get("name_by_user") or d.get("name") or "").lower()
                for d in devices
            }
            matches = []
            for entry in registry:
                eid = entry.get("entity_id", "")
                friendly = (
                    entry.get("name") or entry.get("original_name") or ""
                ).lower()
                dev_name = device_names.get(entry.get("device_id") or "", "")
                if slug_words in friendly or slug_words in dev_name:
                    match: dict = {
                        "entity_id": eid,
                        "platform": entry.get("platform"),
                        "friendly_name": entry.get("name")
                        or entry.get("original_name"),
                    }
                    state_val = next(
                        (s.get("state") for s in states if s.get("entity_id") == eid),
                        None,
                    )
                    if state_val is not None:
                        match["state"] = state_val
                    matches.append(match)
            if matches:
                result["name_matches"] = matches

        return ToolResult(
            tool_name="check_entity_status",
            success=True,
            output=json.dumps(result, indent=2),
        )

    async def _get_config_entries_all(self) -> ToolResult:
        """Return all config entries including not-loaded ones."""
        if not self._ws_client:
            return ToolResult(
                tool_name="get_config_entries_all",
                success=False,
                output="",
                error="WS client not available",
            )
        try:
            entries = await self._ws_client.get_all_config_entries()
            return ToolResult(
                tool_name="get_config_entries_all",
                success=True,
                output=json.dumps(entries, indent=2),
            )
        except Exception as exc:
            return ToolResult(
                tool_name="get_config_entries_all",
                success=False,
                output="",
                error=str(exc),
            )

    async def _get_ha_components(self) -> ToolResult:
        """Return the full HA components list."""
        if not self._ws_client:
            return ToolResult(
                tool_name="get_ha_components",
                success=False,
                output="",
                error="WS client not available",
            )
        try:
            components = await self._ws_client.get_ha_components()
            return ToolResult(
                tool_name="get_ha_components",
                success=True,
                output=json.dumps(components, indent=2),
            )
        except Exception as exc:
            return ToolResult(
                tool_name="get_ha_components",
                success=False,
                output="",
                error=str(exc),
            )

    async def _get_spook_issues(self) -> ToolResult:
        """Return Spook repair issues and orphaned-entity analysis."""
        from utils.core.context import truncate_to_budget

        if not self._ws_client:
            return ToolResult(
                tool_name="get_spook_issues",
                success=False,
                output="",
                error="WS client not available",
            )

        # Determine whether Spook is installed.  When the profile is absent,
        # do a live component lookup rather than skipping the guard entirely.
        spook_installed: Optional[bool] = None
        if self._ha_profile is not None:
            spook_installed = self._ha_profile.spook_installed
        else:
            try:
                components = await self._ws_client.get_ha_components()
                spook_installed = "spook" in components
            except Exception as exc:  # nosec B110
                log.warning("spook_component_check_failed", error=str(exc))

        if spook_installed is False:
            _spook_hacs_unloaded = self._ha_profile is not None and "spook" in (
                self._ha_profile.hacs_unloaded_domains or []
            )
            if _spook_hacs_unloaded:
                return ToolResult(
                    tool_name="get_spook_issues",
                    success=True,
                    output=(
                        "Spook is downloaded via HACS but not set up (no config entry). "
                        "It has no effect on this HA instance until configured. "
                        "To enable: add the Spook integration in Settings → Integrations."
                    ),
                )
            return ToolResult(
                tool_name="get_spook_issues",
                success=True,
                output=(
                    "Spook is not installed on this HA instance. "
                    "Install it via HACS to get richer entity registry analysis: "
                    "https://spook.boo"
                ),
            )

        try:
            repair_issues = await self._ws_client.get_repair_issues()
            spook_repairs = [i for i in repair_issues if i.get("domain") == "spook"]
        except Exception as exc:
            return ToolResult(
                tool_name="get_spook_issues",
                success=False,
                output="",
                error=f"Failed to fetch repair issues: {exc}",
            )

        orphaned: dict = {}
        try:
            orphaned = await self._ws_client.list_orphaned_database_entities()
        except Exception as exc:  # nosec B110
            log.warning("spook_orphaned_entities_failed", error=str(exc))

        parts: list[str] = []

        if spook_repairs:
            # Group by issue_domain for a compact view
            by_domain: dict = {}
            for issue in spook_repairs:
                domain = issue.get("issue_domain") or issue.get("domain") or "unknown"
                by_domain.setdefault(domain, []).append(issue)
            repair_lines: list[str] = [f"Spook repair issues ({len(spook_repairs)}):"]
            for domain, issues in sorted(by_domain.items()):
                repair_lines.append(f"  {domain} ({len(issues)}):")
                for iss in issues[:5]:
                    key = iss.get("translation_key") or iss.get("issue_id", "?")
                    sev = iss.get("severity", "")
                    issue_id = iss.get("issue_id", "")
                    repair_lines.append(f"    - {key} [{sev}] id={issue_id}")
                if len(issues) > 5:
                    repair_lines.append(f"    ... and {len(issues) - 5} more")
            parts.append("\n".join(repair_lines))
        else:
            parts.append("No Spook repair issues found.")

        orphaned_count = orphaned.get("count", 0)
        orphaned_entities: list = orphaned.get("entities", [])
        if orphaned_count:
            sample = orphaned_entities[:20]
            suffix = (
                f" (showing first 20 of {orphaned_count})"
                if orphaned_count > 20
                else ""
            )
            parts.append(
                f"\nOrphaned DB entities ({orphaned_count}){suffix}:\n"
                + "\n".join(f"  {e}" for e in sample)
            )
        else:
            parts.append("\nNo orphaned database entities found.")

        output = truncate_to_budget("\n".join(parts), max_tokens=1000, strategy="head")
        return ToolResult(
            tool_name="get_spook_issues",
            success=True,
            output=output,
        )

    async def _get_sentinel_issues(self) -> ToolResult:
        """Return HA Sentinel binary_sensor-based integration/device health issues."""
        from utils.core.context import truncate_to_budget

        if not self._rest_client:
            return ToolResult(
                tool_name="get_sentinel_issues",
                success=False,
                output="",
                error="REST client not available",
            )

        sentinel_installed: Optional[bool] = None
        if self._ha_profile is not None:
            sentinel_installed = self._ha_profile.sentinel_installed
        else:
            try:
                components = (
                    await self._ws_client.get_ha_components()
                    if self._ws_client
                    else None
                )
                if components is not None:
                    sentinel_installed = "ha_sentinel" in components
            except Exception as exc:  # nosec B110
                log.warning("sentinel_component_check_failed", error=str(exc))

        if sentinel_installed is False:
            return ToolResult(
                tool_name="get_sentinel_issues",
                success=True,
                output=(
                    "HA Sentinel is not installed on this HA instance. "
                    "Install it via HACS to get real-time integration and device health monitoring: "
                    "https://github.com/GuiPoM/ha-sentinel"
                ),
            )

        try:
            all_states = await self._rest_client.get_states()
        except Exception as exc:
            return ToolResult(
                tool_name="get_sentinel_issues",
                success=False,
                output="",
                error=f"Failed to fetch entity states: {exc}",
            )

        sentinel_sensors = [
            s
            for s in all_states
            if str(s.get("entity_id", "")).startswith("binary_sensor.sentinel_")
        ]

        if not sentinel_sensors:
            return ToolResult(
                tool_name="get_sentinel_issues",
                success=True,
                output="HA Sentinel is installed but no sentinel binary_sensor entities found.",
            )

        by_provider: dict = {}
        issues: list[str] = []
        for sensor in sentinel_sensors:
            entity_id = sensor.get("entity_id", "")
            state = sensor.get("state", "off")
            attrs = sensor.get("attributes", {})
            provider = attrs.get("provider", "unknown")
            friendly = attrs.get("friendly_name", entity_id)
            by_provider.setdefault(provider, []).append(
                {
                    "entity_id": entity_id,
                    "state": state,
                    "friendly_name": friendly,
                    "attributes": attrs,
                }
            )
            if state == "on":
                issues.append(entity_id)

        parts: list[str] = [
            f"HA Sentinel ({len(sentinel_sensors)} sensors, {len(issues)} active issues):"
        ]
        for provider, sensors in sorted(by_provider.items()):
            active = [s for s in sensors if s["state"] == "on"]
            parts.append(f"  {provider} ({len(active)}/{len(sensors)} active):")
            for s in sensors[:10]:
                flag = "⚠" if s["state"] == "on" else "✓"
                parts.append(f"    {flag} {s['friendly_name']} [{s['entity_id']}]")
            if len(sensors) > 10:
                parts.append(f"    ... and {len(sensors) - 10} more")

        output = truncate_to_budget("\n".join(parts), max_tokens=1000, strategy="head")
        return ToolResult(
            tool_name="get_sentinel_issues",
            success=True,
            output=output,
        )

    async def _get_statistics(
        self,
        statistic_ids: list[str],
        start_time: str,
        end_time: str | None,
        period: str,
        types: list[str],
        units: dict | None = None,
    ) -> ToolResult:
        """Fetch long-term recorder statistics via WS recorder/statistics_during_period."""
        from utils.core.context import truncate_to_budget

        if not self._ws_client:
            return ToolResult(
                tool_name="get_statistics",
                success=False,
                output="",
                error="WS client not available",
            )
        if not statistic_ids:
            return ToolResult(
                tool_name="get_statistics",
                success=False,
                output="",
                error="statistic_ids must not be empty",
            )

        try:
            data = await self._ws_client.get_statistics(
                statistic_ids=statistic_ids,
                start_time=start_time,
                end_time=end_time,
                period=period,
                types=types,
                units=units,
            )
        except Exception as exc:
            return ToolResult(
                tool_name="get_statistics",
                success=False,
                output="",
                error=f"Failed to fetch statistics: {exc}",
            )

        if not data:
            return ToolResult(
                tool_name="get_statistics",
                success=True,
                output="No statistics found for the given parameters.",
            )

        lines: list[str] = [
            f"Statistics ({period}) for {', '.join(statistic_ids)}:",
            f"  Period: {start_time} → {end_time or 'now'}",
            f"  Value types: {', '.join(types)}",
            "",
        ]
        for stat_id, buckets in data.items():
            lines.append(f"{stat_id} ({len(buckets)} buckets):")
            for bucket in buckets[:20]:
                start_ms = bucket.get("start", "?")
                values = {k: v for k, v in bucket.items() if k != "start"}
                lines.append(f"  {start_ms}: {values}")
            if len(buckets) > 20:
                lines.append(f"  ... and {len(buckets) - 20} more buckets")

        output = truncate_to_budget("\n".join(lines), max_tokens=1500, strategy="head")
        return ToolResult(
            tool_name="get_statistics",
            success=True,
            output=output,
        )

    async def _finish_lovelace_investigation(
        self,
        findings: list[dict],
        verification_question: Optional[str] = None,
        fact_if_yes: Optional[str] = None,
    ) -> ToolResult:
        """Create HITL cards for each finding; suppress duplicates."""
        from utils.hitl.card_types import (
            CARD_TYPE_DASHBOARD_ENTITY,
            CARD_TYPE_HA_CONFIG_ISSUE,
        )
        from utils.hitl.hitl_tracker import mark_card_sent, should_send_card, stable_nid

        cards_created = 0
        for finding in findings:
            entity_ids: list[str] = finding.get("entity_ids", [])
            if not entity_ids:
                continue

            # When a replacement_entity_id is provided and matches an exact-name
            # replacement in the pre-fetched context, send a dashboard_entity card
            # (Approve + Restore) instead of an advisory ha_config_issue card.
            replacement_entity_id: Optional[str] = (
                finding.get("replacement_entity_id") or None
            )
            if replacement_entity_id and entity_ids:
                stale_id = entity_ids[0]
                candidates = self._lovelace_replacements.get(stale_id, [])
                exact_match = next(
                    (
                        r
                        for r in candidates
                        if r.entity_id == replacement_entity_id
                        and r.confidence == "exact_name"
                    ),
                    None,
                )
                if exact_match is not None:
                    card_key = f"dashboard_entity:{stale_id}"
                    with sqlite3.connect(self._db_path) as conn:
                        if not should_send_card(conn, card_key):
                            continue
                    title = finding.get(
                        "title",
                        f"Dashboard entity: replace {stale_id}",
                    )
                    description = finding.get("description", "")
                    body_parts = [description]
                    if exact_match.was_switch_as_x:
                        body_parts.append(
                            "Note: the old entity was a 'show switch as fan/light/cover' "
                            "helper (switch_as_x). It can be recreated in HA → Settings "
                            "→ Devices & Services → Helpers if needed."
                        )
                    body = "\n\n".join(p for p in body_parts if p)
                    payload: dict = {
                        "notification_id": stable_nid(card_key),
                        "card_type": CARD_TYPE_DASHBOARD_ENTITY,
                        "suppression_key": card_key,
                        "entity_id": stale_id,
                        "proposed_entity_id": replacement_entity_id,
                        "action": "replace",
                        "reason": exact_match.reason,
                        "was_switch_as_x": exact_match.was_switch_as_x,
                        "episode_id": self._episode_id,
                    }
                    with sqlite3.connect(self._db_path) as conn:
                        mark_card_sent(
                            conn,
                            card_key,
                            CARD_TYPE_DASHBOARD_ENTITY,
                            description,
                        )
                    await self._notifier.send(subject=title, body=body, payload=payload)
                    self._mark_card_queued(payload["notification_id"])
                    log.info(
                        "lovelace_dashboard_entity_card_sent",
                        stale_id=stale_id,
                        replacement_entity_id=replacement_entity_id,
                        was_switch_as_x=exact_match.was_switch_as_x,
                    )
                    cards_created += 1
                    continue

            card_key = "ha_config_issue:" + ":".join(sorted(entity_ids))
            with sqlite3.connect(self._db_path) as conn:
                if not should_send_card(conn, card_key):
                    continue
            title = finding.get("title", f"HA config issue: {entity_ids[0]}")
            description = finding.get("description", "")
            suggested_actions: list[str] = finding.get("suggested_actions", [])
            chat_needed: bool = finding.get("chat_needed", False)
            initial_chat_message: str = finding.get("initial_chat_message", "")
            body_parts = [description]
            if suggested_actions:
                body_parts.append("\nSuggested actions:")
                body_parts.extend(f"• {a}" for a in suggested_actions)
            body = "\n".join(body_parts)
            payload = {
                "notification_id": stable_nid(card_key),
                "card_type": CARD_TYPE_HA_CONFIG_ISSUE,
                "suppression_key": card_key,
                "entity_ids": entity_ids,
                "title": title,
                "body": body,
                "suggested_actions": suggested_actions,
                "chat_needed": chat_needed,
                "initial_chat_message": initial_chat_message,
                "episode_id": self._episode_id,
            }
            from utils.knowledge.session_verification import (
                default_verification_question,
            )

            _q = verification_question or default_verification_question(
                "ha_config_issue", payload
            )
            if _q:
                payload["verification_question"] = _q
                payload["signature"] = self._session_signature
            if fact_if_yes:
                payload["fact_if_yes"] = fact_if_yes
            with sqlite3.connect(self._db_path) as conn:
                mark_card_sent(conn, card_key, CARD_TYPE_HA_CONFIG_ISSUE, description)
            await self._notifier.send(subject=title, body=body, payload=payload)
            self._mark_card_queued(payload["notification_id"])
            log.info(
                "lovelace_config_issue_card_sent",
                entity_ids=entity_ids,
                chat_needed=chat_needed,
            )
            cards_created += 1

        # Record suppression for every entity NOT in any finding — even when other
        # findings exist (e.g. an advisory YAML card for a different entity in the
        # same batch).  Without this, a single advisory card prevents benign entities
        # from ever getting suppressed and they re-enter LLM investigation every cycle.
        if self._lovelace_suspicious:
            from utils.hitl.card_types import CARD_TYPE_LOVELACE_BENIGN

            entities_with_findings: set[str] = {
                eid for f in findings for eid in f.get("entity_ids", [])
            }
            for eid in self._lovelace_suspicious:
                if eid not in entities_with_findings:
                    card_key = f"lovelace_benign:{eid}"
                    with sqlite3.connect(self._db_path) as conn:
                        mark_card_sent(
                            conn,
                            card_key,
                            CARD_TYPE_LOVELACE_BENIGN,
                            "Benign sub-platform entity",
                        )
                    log.info("lovelace_entity_marked_benign", entity_id=eid)

        return ToolResult(
            tool_name="finish_lovelace_investigation",
            success=True,
            output=f"Investigation complete. Cards created: {cards_created}",
        )

    async def _finish_repair_issue(
        self,
        human_explanation: str,
        recommended_action: str,
        requires_hitl: bool,
        action: str,
        verification_question: Optional[str] = None,
        fact_if_yes: Optional[str] = None,
    ) -> ToolResult:
        """Create a HITL card for the pending repair issue, or auto-execute reboot."""
        if not requires_hitl:
            issue = self._pending_repair_issue
            if issue is not None:
                from agents.ha_agent_advanced import mark_repair_concluded
                from utils.ha.ha_rest_client import repair_issue_fingerprint

                mark_repair_concluded(issue.issue_key, repair_issue_fingerprint(issue))
            return ToolResult(
                tool_name="finish_repair_issue",
                success=True,
                output="Investigation complete. No user action required.",
            )
        issue = self._pending_repair_issue
        if issue is None:
            return ToolResult(
                tool_name="finish_repair_issue",
                success=False,
                output="",
                error="No pending repair issue stored on executor",
            )

        # Auto-reboot path: when an OS/Supervisor update just completed and the
        # repair poller detects reboot_required, execute the reboot immediately
        # without a second approval card (the pre-update backup already covers recovery).
        if action == "reboot":
            from agents.ha_update_manager import (
                is_reboot_pending_after_update,
                set_reboot_pending_after_update,
            )

            if is_reboot_pending_after_update():
                log.info(
                    "auto_reboot_triggered",
                    issue_key=issue.issue_key,
                )
                set_reboot_pending_after_update(False)
                from agents.ha_update_manager import execute_ha_reboot
                from agents.ha_agent_advanced import mark_repair_resolved

                try:
                    success = await execute_ha_reboot(
                        self._post_update_ssh,  # type: ignore[arg-type]
                        self._notifier,
                        skip_backup=True,
                    )
                    if success:
                        mark_repair_resolved(issue.issue_key)
                    return ToolResult(
                        tool_name="finish_repair_issue",
                        success=success,
                        output=(
                            "Auto-reboot executed (post-update). "
                            f"Outcome: {'online' if success else 'timed out'}"
                        ),
                    )
                except Exception as exc:
                    log.error("auto_reboot_failed", error=str(exc))
                    return ToolResult(
                        tool_name="finish_repair_issue",
                        success=False,
                        output="",
                        error=f"Auto-reboot failed: {exc}",
                    )

        # Auto-restart path: when an integration/add-on update just completed and
        # the repair poller detects restart_required, execute ha core restart
        # immediately without a second approval card (the pre-update backup covers recovery).
        if action == "restart":
            from agents.ha_update_manager import (
                is_restart_pending_after_update,
                set_restart_pending_after_update,
                execute_ha_core_restart,
            )

            if is_restart_pending_after_update():
                log.info(
                    "auto_restart_triggered",
                    issue_key=issue.issue_key,
                )
                set_restart_pending_after_update(False)
                from agents.ha_agent_advanced import (
                    mark_repair_hitl_sent,
                    mark_repair_resolved,
                )

                # Mark as sent before the restart so a concurrent poll_for_repairs
                # run that fires during the restart doesn't queue a second investigation.
                mark_repair_hitl_sent(issue.issue_key)

                try:
                    success = await execute_ha_core_restart(
                        self._post_update_ssh,  # type: ignore[arg-type]
                        self._notifier,
                        skip_backup=True,
                    )
                    if success:
                        mark_repair_resolved(issue.issue_key)
                    return ToolResult(
                        tool_name="finish_repair_issue",
                        success=success,
                        output=(
                            "Auto-restart executed (post-update). "
                            f"Outcome: {'online' if success else 'timed out'}"
                        ),
                    )
                except Exception as exc:
                    log.error("auto_restart_failed", error=str(exc))
                    return ToolResult(
                        tool_name="finish_repair_issue",
                        success=False,
                        output="",
                        error=f"Auto-restart failed: {exc}",
                    )

        from utils.hitl.card_types import CARD_TYPE_HA_REPAIR
        from utils.hitl.hitl_tracker import stable_nid
        from agents.ha_agent_advanced import mark_repair_hitl_sent

        # For UUID issue_ids (HA assigns new UUIDs after restart), key on
        # translation_key so the same logical issue doesn't produce a duplicate card.
        # For stable non-UUID issue_ids (domain/translation_key style), key on
        # issue_key so two distinct issues sharing a tkey each get their own card.
        _issue_id_part = issue.issue_key.split("/", 1)[-1]
        _tkey = getattr(issue, "translation_key", None)
        _repair_sup_key = (
            f"ha_repair:{_tkey}"
            if _tkey and _UUID_RE.match(_issue_id_part)
            else f"ha_repair:{issue.issue_key}"
        )
        title = f"HA repair: {issue.domain}/{issue.issue_id}"
        body_parts = [
            f"Domain: {issue.domain}",
            f"Issue: {issue.issue_id}",
            f"Severity: {issue.severity}",
        ]
        if human_explanation:
            body_parts.append(f"What this means: {human_explanation}")
        elif getattr(issue, "translation_key", None):
            body_parts.append(f"Type: {issue.translation_key}")
        if recommended_action:
            body_parts.append(f"Recommended action: {recommended_action}")
        if getattr(issue, "breaks_in_ha_version", None):
            body_parts.append(f"Breaks in: {issue.breaks_in_ha_version}")
        body = "\n".join(body_parts)
        payload: dict = {
            "notification_id": stable_nid(_repair_sup_key),
            "card_type": CARD_TYPE_HA_REPAIR,
            "suppression_key": _repair_sup_key,
            "action": action,
            "domain": issue.domain,
            "issue_id": issue.issue_id,
            "issue_key": issue.issue_key,
            "severity": issue.severity.upper(),
            "title": title,
            "body": body,
            "breaks_in_ha_version": getattr(issue, "breaks_in_ha_version", None),
            "translation_key": getattr(issue, "translation_key", None),
            "episode_id": self._episode_id,
        }
        from utils.knowledge.session_verification import default_verification_question

        _q = verification_question or default_verification_question(
            "ha_repair", payload
        )
        if _q:
            payload["verification_question"] = _q
            payload["signature"] = self._session_signature
        if fact_if_yes:
            payload["fact_if_yes"] = fact_if_yes
        mark_repair_hitl_sent(issue.issue_key)
        await self._notifier.send(subject=title, body=body, payload=payload)
        self._mark_card_queued(payload["notification_id"])
        log.info(
            "repair_hitl_card_sent",
            issue_key=issue.issue_key,
            action=action,
            translation_key=getattr(issue, "translation_key", None),
        )
        return ToolResult(
            tool_name="finish_repair_issue",
            success=True,
            output=f"Repair issue card sent for {issue.domain}/{issue.issue_id}",
        )

    async def _finish_sensor_stats(
        self,
        explanation: str,
        root_cause: str,
        options: list,
        requires_hitl: bool,
        metadata_fixes: Optional[list] = None,
    ) -> ToolResult:
        """Create a CARD_TYPE_SENSOR_STATS card for the sensor statistics repair group."""
        from utils.hitl.card_types import CARD_TYPE_SENSOR_STATS
        from utils.hitl.hitl_tracker import stable_nid
        from agents.ha_agent_advanced import (
            mark_repair_hitl_sent,
            mark_repair_concluded,
            mark_sensor_stats_group_fp,
        )
        from utils.ha.sensor_stats_evidence import (
            sensor_stats_group_fp,
            validate_metadata_fixes,
        )
        from utils.ha.ha_rest_client import repair_issue_fingerprint

        group_key = self._pending_sensor_stats_group_key
        issues = self._pending_sensor_stats_issues
        # Validate before any state is written, so a rejected call can be retried.
        fixes: list[dict] = []
        if metadata_fixes:
            fixes, fix_error = validate_metadata_fixes(
                metadata_fixes, issues, self._pending_sensor_stats_hints
            )
            if fix_error:
                return ToolResult(
                    tool_name="finish_sensor_stats",
                    success=False,
                    output="",
                    error=f"metadata_fixes rejected: {fix_error}",
                )
        group_fp = sensor_stats_group_fp(
            [repair_issue_fingerprint(iss) for iss in issues]
        )
        if group_key:
            # The poller re-dispatches the group only when this changes (#1435).
            await asyncio.to_thread(mark_sensor_stats_group_fp, group_key, group_fp)

        if not requires_hitl:
            if group_key:
                await asyncio.to_thread(mark_repair_concluded, group_key, group_fp)
            return ToolResult(
                tool_name="finish_sensor_stats",
                success=True,
                output="Sensor statistics investigation complete. No user action required.",
            )

        if not group_key:
            return ToolResult(
                tool_name="finish_sensor_stats",
                success=False,
                output="",
                error="No pending sensor stats group stored on executor",
            )

        suppression_key = f"sensor_stats:{group_key}"
        nid = stable_nid(suppression_key)

        entity_list = []
        for iss in issues:
            placeholders = iss.data.get("translation_placeholders", {})
            sid = placeholders.get("statistic_id", iss.issue_id)
            entity_list.append(
                {
                    "entity_id": sid,
                    "translation_key": iss.translation_key,
                    "issue_id": iss.issue_id,
                    "issue_key": iss.issue_key,
                    "severity": iss.severity,
                    "domain": iss.domain,
                    "placeholders": placeholders,
                }
            )

        body = f"{root_cause}\n\n{explanation}"
        if options:
            opts_text = "\n".join(
                f"  {i + 1}. {o.get('label', '')}: {o.get('instructions', '')}"
                for i, o in enumerate(options)
            )
            body += f"\n\nOptions:\n{opts_text}"

        payload: dict = {
            "notification_id": nid,
            "card_type": CARD_TYPE_SENSOR_STATS,
            "suppression_key": suppression_key,
            "group_key": group_key,
            "explanation": explanation,
            "root_cause": root_cause,
            "options": options,
            "entities": entity_list,
            "metadata_fixes": fixes,
            "severity": max((iss.severity for iss in issues), default="warning"),
            "title": f"Sensor statistics issues — {len(issues)} affected sensor(s)",
            "body": body,
            "episode_id": self._episode_id,
        }

        await asyncio.to_thread(mark_repair_hitl_sent, group_key)
        await self._notifier.send(subject=payload["title"], body=body, payload=payload)
        self._mark_card_queued(nid)
        log.info(
            "sensor_stats_card_sent",
            group_key=group_key,
            issue_count=len(issues),
        )
        return ToolResult(
            tool_name="finish_sensor_stats",
            success=True,
            output=f"Sensor statistics card sent for group {group_key} ({len(issues)} issues)",
        )

    async def _finish_notification_investigation(
        self,
        human_explanation: str,
        recommended_action: str,
        requires_hitl: bool,
        severity_override: Optional[str],
        dismiss_now: bool,
        verification_question: Optional[str] = None,
        fact_if_yes: Optional[str] = None,
    ) -> ToolResult:
        """Create a HITL card for the pending notification; optionally dismiss it from HA."""
        notif = self._pending_notification
        if notif is None:
            return ToolResult(
                tool_name="finish_notification_investigation",
                success=False,
                output="",
                error="No pending notification stored on executor",
            )
        ha_nid: str = notif.get("ha_nid", "")
        title: str = notif.get("title") or f"HA Notification: {ha_nid}"
        message: str = notif.get("message", "")
        category: str = notif.get("category", "other")
        severity: str = severity_override or notif.get("severity", "MEDIUM")
        ha_created_at = notif.get("ha_created_at")
        db_path: str = notif.get("db_path", self._db_path)

        # Security notifications must always produce a card — never auto-dismissed.
        if category.lower() == "security":
            requires_hitl = True
            dismiss_now = False

        if dismiss_now and self._ws_client is not None:
            try:
                await self._ws_client.dismiss_notification(ha_nid)
                log.info("notification_dismissed", ha_notification_id=ha_nid)
            except Exception as exc:  # nosec B110
                log.warning(
                    "notification_dismiss_failed",
                    ha_notification_id=ha_nid,
                    error=str(exc),
                )

        if not requires_hitl:
            from agents.ha_notification_manager import mark_notification_hitl_sent

            mark_notification_hitl_sent(ha_nid, db_path)
            return ToolResult(
                tool_name="finish_notification_investigation",
                success=True,
                output="Investigation complete. No HITL card needed.",
            )

        # Format subject line for known notification types
        if ha_nid in ("http-login", "ip-ban") and severity in ("CRITICAL", "HIGH"):
            subject = f"⚠ Unknown source IP — {title}"
        else:
            subject = title

        body_lines = [human_explanation]
        if recommended_action:
            body_lines.append(f"\nRecommended action: {recommended_action}")
        body = "\n".join(body_lines)
        card_id = f"notif_{ha_nid}"
        payload: dict = {
            "notification_id": card_id,
            "ha_notification_id": ha_nid,
            "is_notification_card": True,
            "category": category,
            "severity": severity,
            "human_explanation": human_explanation,
            "recommended_action": recommended_action,
            "enriched_context": {},
            "original_message": message,
            "original_title": notif.get("title"),
            "ha_created_at": ha_created_at,
            "episode_id": self._episode_id,
        }
        from utils.knowledge.session_verification import default_verification_question

        _q = verification_question or default_verification_question(
            "notification", payload
        )
        if _q:
            payload["verification_question"] = _q
            payload["signature"] = self._session_signature
        if fact_if_yes:
            payload["fact_if_yes"] = fact_if_yes
        await self._notifier.send(subject=subject, body=body, payload=payload)
        self._mark_card_queued(card_id)
        from agents.ha_notification_manager import mark_notification_hitl_sent

        mark_notification_hitl_sent(ha_nid, db_path)
        log.info(
            "notification_hitl_sent",
            ha_notification_id=ha_nid,
            severity=severity,
        )
        return ToolResult(
            tool_name="finish_notification_investigation",
            success=True,
            output=f"Notification card sent for {ha_nid} (severity={severity})",
        )

    def _log_recurrence_mark(self, suppression_key: str, sent: bool, desc: str) -> None:
        """Record a recurrence verdict in hitl_suppression. Sync — call via to_thread.

        A sent card stays pending until the user acts on it; a no-card verdict
        defers re-investigation for LOG_TRIAGE_COOLDOWN_HOURS.
        """
        from utils.hitl.card_types import CARD_TYPE_LOG_RECURRENCE
        from utils.hitl.hitl_tracker import mark_card_deferred, mark_card_sent

        with sqlite3.connect(self._db_path) as conn:
            if sent:
                mark_card_sent(conn, suppression_key, CARD_TYPE_LOG_RECURRENCE, desc)
            else:
                mark_card_deferred(
                    conn,
                    suppression_key,
                    hours=float(_config_mod.LOG_TRIAGE_COOLDOWN_HOURS),
                )

    async def _finish_log_investigation(
        self,
        human_explanation: str,
        recommended_action: str,
        requires_hitl: bool,
        verification_question: Optional[str] = None,
        fact_if_yes: Optional[str] = None,
    ) -> ToolResult:
        """Close a recurring-log-error session; send an advise-only card if needed (#1132)."""
        err = self._pending_log_error
        if err is None:
            return ToolResult(
                tool_name="finish_log_investigation",
                success=False,
                output="",
                error="No pending log error stored on executor",
            )
        from utils.hitl.card_types import CARD_TYPE_LOG_RECURRENCE
        from utils.hitl.hitl_tracker import stable_nid

        fp = str(err.get("fp", ""))
        logger_name = str(err.get("logger") or "unknown")
        exc_class = str(err.get("exc_class") or "error")
        suppression_key = f"log_recurrence:{fp}"
        desc = f"Recurring log error: {logger_name} {exc_class}"

        if not requires_hitl:
            await asyncio.to_thread(
                self._log_recurrence_mark, suppression_key, False, desc
            )
            log.info("log_recurrence_no_card", fingerprint=fp, logger=logger_name)
            return ToolResult(
                tool_name="finish_log_investigation",
                success=True,
                output="Investigation complete. No card needed.",
            )

        nid = stable_nid(suppression_key)
        body_lines = [human_explanation]
        if recommended_action:
            body_lines.append(f"\nRecommended action: {recommended_action}")
        payload: dict = {
            "notification_id": nid,
            "suppression_key": suppression_key,
            "card_type": CARD_TYPE_LOG_RECURRENCE,
            "informational": True,
            "logger": logger_name,
            "exception": exc_class,
            "occurrences": err.get("count"),
            "window_days": err.get("window_days"),
            "error_excerpt": str(err.get("error_block", ""))[:2000],
            "human_explanation": human_explanation,
            "recommended_action": recommended_action,
            "episode_id": self._episode_id,
        }
        from utils.knowledge.session_verification import default_verification_question

        _q = verification_question or default_verification_question(
            CARD_TYPE_LOG_RECURRENCE, payload
        )
        payload["verification_question"] = _q
        payload["signature"] = self._session_signature
        if fact_if_yes:
            payload["fact_if_yes"] = fact_if_yes
        await asyncio.to_thread(self._log_recurrence_mark, suppression_key, True, desc)
        await self._notifier.send(
            subject=f"Pueo: Recurring error — {logger_name} {exc_class}",
            body="\n".join(body_lines),
            payload=payload,
        )
        self._mark_card_queued(nid)
        log.info("log_recurrence_card_sent", fingerprint=fp, logger=logger_name)
        return ToolResult(
            tool_name="finish_log_investigation",
            success=True,
            output=f"Recurring-error card sent ({logger_name} {exc_class})",
        )

    def _finish_change_screening(
        self,
        flagged: list,
        highlights: list,
        batch_complete: bool,
    ) -> ToolResult:
        """Accumulate screening results from one batch session.

        Results are stored on the executor so the orchestrating _coro can read them
        back after each AgentLoop.run() and persist them to the report.
        """
        import json as _json

        # LLMs occasionally pass a JSON-encoded string instead of an array.
        if isinstance(flagged, str):
            try:
                flagged = _json.loads(flagged)
            except Exception:
                flagged = []
        if isinstance(highlights, str):
            try:
                highlights = _json.loads(highlights)
            except Exception:
                highlights = []
        # Keep only dict items (drop stray scalars from malformed model output).
        flagged = [f for f in flagged if isinstance(f, dict)]
        highlights = [h for h in highlights if isinstance(h, dict)]
        existing_keys = {
            (f.get("domain", ""), f.get("change", "").lower())
            for f in self._screening_flags
        }
        for flag in flagged:
            key = (flag.get("domain", ""), flag.get("change", "").lower())
            if key not in existing_keys:
                self._screening_flags.append(flag)
                existing_keys.add(key)
        self._screening_highlights.extend(highlights)
        if not batch_complete:
            self._screening_complete = False
        return ToolResult(
            tool_name="finish_change_screening",
            success=True,
            output=f"Batch screened: {len(flagged)} flag(s), {len(highlights)} highlight(s).",
        )

    def _finish_bc_assessment(
        self,
        verdict: Optional[str] = None,
        reason: str = "",
        action: Optional[str] = None,
        when: Optional[str] = None,
        user_question: Optional[str] = None,
        config_fix: Optional[dict] = None,
        # Backward compat: old 'affects' field from pre-S3 prompts
        affects: Optional[str] = None,
        **_extra: Any,
    ) -> ToolResult:
        """Store a per-BC verdict from one assessment session.

        Accepts new-style 'verdict' (action_needed/no_action/user_check) or
        old-style 'affects' (yes/no/unknown) for backward compat.

        config_fix is kept only when its ``old`` text is found verbatim in a
        successful tool output of this session (grounding check).
        """
        bc_name = self._current_bc_name or "unknown"
        # Translate old-style affects to new-style verdict if verdict not given.
        if not verdict and affects:
            verdict = _AFFECTS_TO_VERDICT.get(str(affects), "user_check")
        # Recovery for models that embed verdict/reason as stray key names (#1215).
        # Pattern: {"reason": "", "LONG REASONING...<tool_call>verdict": "no_action"}
        # The model put the verdict as the *value* of a key whose name ends with
        # "verdict", and the reasoning as the key name itself.
        if not verdict:
            for _k, _v in _extra.items():
                if str(_k).endswith("verdict") and str(_v) in _BC_VERDICTS:
                    verdict = str(_v)
                    break
        if not reason:
            for _k in _extra:
                _ks = str(_k)
                if len(_ks) > 50:
                    reason = _ks.split("<tool_call>")[0].strip()
                    break
        if str(verdict or "") not in _BC_VERDICTS:
            # A missing or unrecognised verdict is never stored: defaulting it
            # would report a breaking change as handled when nobody judged it
            # (#1209).  The session ends without a verdict and the caller
            # records the BC as not_assessed.
            log.warning("bc_verdict_missing", bc=bc_name, verdict=str(verdict or ""))
            return ToolResult(
                tool_name="finish_bc_assessment",
                success=False,
                output="",
                error=(
                    "verdict is required and must be one of: "
                    "action_needed, no_action, user_check."
                ),
            )
        # user_check requires a concrete user_question.  When the model omits it,
        # downgrade to no_action — the evidence showed no impact that needs
        # user confirmation.
        if str(verdict) == "user_check" and not (user_question or "").strip():
            log.info(
                "bc_verdict_coerced",
                bc=bc_name,
                from_verdict="user_check",
                to_verdict="no_action",
                reason="user_check requires user_question; none provided",
            )
            verdict = "no_action"
        # action_needed needs a proof line (seed_update_bc.md rule 2).  When the
        # evidence has none, the verdict is not stored: a blocker nobody can
        # point to evidence for must not reach the card (#1223).
        # heads_up does not require a proof line: visible but harmless change.
        if str(verdict) == "action_needed" and self._current_bc_evidence is not None:
            from utils.knowledge.ha_release_report import evidence_proof_lines

            if not evidence_proof_lines(self._current_bc_evidence):
                self._bc_rejection_note = (
                    "A previous attempt answered action_needed, which was rejected:"
                    ' the Evidence block has no "Config refs", "Dashboard refs",'
                    ' "Tokens checked (N/M hit)" or "Config keys present" line, so'
                    " nothing shows this install uses what changes."
                )
                log.warning(
                    "bc_verdict_ungrounded",
                    bc=bc_name,
                    verdict="action_needed",
                    reason=str(reason)[:200],
                )
                return ToolResult(
                    tool_name="finish_bc_assessment",
                    success=False,
                    output="",
                    error=(
                        "action_needed rejected: the Evidence block has no proof"
                        " line (Config refs, Dashboard refs, Tokens checked with"
                        " hits, or Config keys present). Entities existing is not"
                        " proof. Choose no_action, or user_check if it depends on"
                        " something only the user knows."
                    ),
                )
        # Multi-part BC coverage check: reason must mention at least one token
        # from each part so the LLM cannot ignore a part entirely (#1255).
        if self._current_bc_evidence is not None:
            part_tokens_list = getattr(self._current_bc_evidence, "bc_part_tokens", [])
            if len(part_tokens_list) > 1:
                reason_lower = str(reason).lower()
                uncovered = [
                    i + 1
                    for i, tokens_for_part in enumerate(part_tokens_list)
                    if tokens_for_part
                    and not any(t in reason_lower for t in tokens_for_part)
                ]
                if uncovered:
                    part_nums = ", ".join(str(p) for p in uncovered)
                    self._bc_rejection_note = (
                        f"A previous attempt did not address part(s) {part_nums} of"
                        " this multi-part BC. The reason must mention at least one"
                        " key term from each part. Each part covers a distinct scenario."
                    )
                    log.warning(
                        "bc_verdict_multipart_incomplete",
                        bc=bc_name,
                        uncovered_parts=uncovered,
                        reason=str(reason)[:200],
                    )
                    return ToolResult(
                        tool_name="finish_bc_assessment",
                        success=False,
                        output="",
                        error=(
                            f"Multi-part BC: reason did not address part(s) {part_nums}."
                            " This BC covers multiple distinct scenarios; your reason"
                            " must mention at least one term from each part."
                        ),
                    )
        grounded_fix: Optional[dict] = None
        if config_fix and isinstance(config_fix, dict):
            old_text = str(config_fix.get("old", ""))
            if old_text and any(
                old_text in output for _, output in self._session_outputs
            ):
                grounded_fix = {
                    k: v
                    for k, v in config_fix.items()
                    if k in ("description", "fix_description", "config_fix_yaml")
                }
            else:
                log.warning(
                    "bc_fix_ungrounded",
                    bc=bc_name,
                    old_text=old_text[:80] if old_text else "",
                )
        entry: dict = {
            "bc": bc_name,
            "verdict": str(verdict),
            "reason": str(reason),
        }
        if action:
            entry["action"] = str(action)
        if when:
            entry["when"] = str(when)
        if user_question:
            entry["user_question"] = str(user_question)
        if grounded_fix:
            entry["config_fix"] = grounded_fix
        self._bc_assessments[bc_name] = entry
        return ToolResult(
            tool_name="finish_bc_assessment",
            success=True,
            output=f"BC '{bc_name}' assessed: {verdict}.",
        )

    def clear_screening_state(self) -> None:
        """Reset accumulated screening results before a new set of batches."""
        self._screening_flags = []
        self._screening_highlights = []
        self._screening_complete = True  # will be set False on any incomplete batch
        self._screening_gap = None
        self._screening_unscreened_domains = []

    def get_screening_results(self) -> tuple[list[dict], list[dict], bool]:
        """Return (flags, highlights, complete) accumulated from all batch sessions."""
        return (
            self._screening_flags,
            self._screening_highlights,
            self._screening_complete,
        )

    def clear_bc_assessment_state(self) -> None:
        """Reset accumulated BC assessment verdicts before a new assessment pass."""
        self._bc_assessments = {}
        self._bc_assessment_gap = False
        self._current_bc_name = None
        self._current_bc_evidence = None
        self._bc_rejection_note = ""

    def get_bc_assessments(self) -> dict[str, dict]:
        """Return per-BC assessment verdicts accumulated from the assessment pass."""
        return dict(self._bc_assessments)

    def clear_pueo_impact_state(self) -> None:
        """Reset accumulated pueo_impact verdicts before a new assessment pass."""
        self._pueo_verdicts = {}
        self._current_pueo_dependency = ""
        self._current_pueo_snippets = []
        self._pueo_rejection_note = ""

    def _finish_pueo_impact(
        self,
        verdict: Optional[str] = None,
        quote: str = "",
        reason: str = "",
        **_extra: Any,
    ) -> ToolResult:
        """Store a per-dependency pueo_impact verdict.

        ``breaks_pueo`` is rejected unless ``quote`` appears verbatim in one of
        the snippets provided in the initial context, mirroring the
        ``action_needed`` grounding check in ``_finish_bc_assessment``.
        """
        _PUEO_VERDICTS = frozenset({"breaks_pueo", "no_impact", "dev_check"})
        dep = self._current_pueo_dependency or "unknown"
        if str(verdict or "") not in _PUEO_VERDICTS:
            log.warning(
                "pueo_impact_verdict_missing",
                dependency=dep,
                verdict=str(verdict or ""),
            )
            return ToolResult(
                tool_name="finish_pueo_impact",
                success=False,
                output="",
                error=(
                    "verdict is required and must be one of: "
                    "breaks_pueo, no_impact, dev_check."
                ),
            )
        if str(verdict) == "breaks_pueo":
            if not quote or not any(
                quote in snippet for snippet in self._current_pueo_snippets
            ):
                self._pueo_rejection_note = (
                    "A previous attempt answered breaks_pueo, which was rejected: "
                    "the 'quote' field must contain text found verbatim in one of "
                    "the provided snippets.  If no snippet confirms the break, use "
                    "dev_check instead."
                )
                log.warning(
                    "pueo_impact_verdict_ungrounded",
                    dependency=dep,
                    quote=(quote or "")[:120],
                )
                return ToolResult(
                    tool_name="finish_pueo_impact",
                    success=False,
                    output="",
                    error=(
                        "breaks_pueo rejected: 'quote' must be text found verbatim in "
                        "one of the provided snippets.  Copy a short phrase exactly as "
                        "it appears.  If no snippet confirms the break, use dev_check."
                    ),
                )
        entry: dict = {
            "dependency": dep,
            "verdict": str(verdict),
            "quote": quote,
            "reason": str(reason),
        }
        self._pueo_verdicts[dep] = entry
        return ToolResult(
            tool_name="finish_pueo_impact",
            success=True,
            output=f"Dependency '{dep}' assessed: {verdict}.",
        )

    async def _get_device_info(self, ip: str) -> ToolResult:
        """Enrich a source IP with ARP, DNS, NetAlertX, and HA device registry context."""
        if not ip:
            return ToolResult(
                tool_name="get_device_info",
                success=False,
                output="",
                error="ip is required",
            )
        try:
            from agents.ha_notification_manager import enrich_http_login

            info = await enrich_http_login(
                ip,
                netalertx_client=self._api,
                ws_client=self._ws_client,
            )
            return ToolResult(
                tool_name="get_device_info",
                success=True,
                output=json.dumps(info, default=str),
            )
        except Exception as exc:
            return ToolResult(
                tool_name="get_device_info",
                success=False,
                output="",
                error=str(exc),
            )

    async def _dismiss_notification(self, notification_id: str) -> ToolResult:
        """Dismiss a HA persistent notification by its notification_id."""
        if not notification_id:
            return ToolResult(
                tool_name="dismiss_notification",
                success=False,
                output="",
                error="notification_id is required",
            )
        if self._ws_client is None:
            return ToolResult(
                tool_name="dismiss_notification",
                success=False,
                output="",
                error="No WebSocket client available",
            )
        try:
            await self._ws_client.dismiss_notification(notification_id)
            return ToolResult(
                tool_name="dismiss_notification",
                success=True,
                output=f"Notification {notification_id!r} dismissed.",
            )
        except Exception as exc:
            return ToolResult(
                tool_name="dismiss_notification",
                success=False,
                output="",
                error=str(exc),
            )

    async def _resolve_hitl_card(self, card_key: str) -> ToolResult:
        """Mark a HITL card as resolved."""
        from utils.hitl.hitl_tracker import mark_card_resolved

        if not card_key:
            return ToolResult(
                tool_name="resolve_hitl_card",
                success=False,
                output="",
                error="card_key is required",
            )
        try:
            with sqlite3.connect(self._db_path) as conn:
                mark_card_resolved(conn, card_key)
            return ToolResult(
                tool_name="resolve_hitl_card",
                success=True,
                output=f"Card {card_key!r} resolved.",
            )
        except Exception as exc:
            return ToolResult(
                tool_name="resolve_hitl_card",
                success=False,
                output="",
                error=str(exc),
            )

    def preinject_core_release_report(self, rpt: Any) -> None:
        """Adopt *rpt* now and again after every ``reset()``.

        For the slim path: the digest is in the initial context and the
        release-notes tool is not offered, so nothing inside the loop can
        re-establish the notes state that ``reset()`` clears (#1219).
        """
        self._preinjected_core_report = rpt
        self.adopt_core_release_report(rpt)

    def adopt_core_release_report(self, rpt: Any) -> None:
        """Record a CoreReleaseReport whose digest the model has been given.

        Called when ``get_update_release_notes`` returns the digest, and via
        ``preinject_core_release_report`` on the slim path, where the model
        finishes without calling that tool (#1211).  Notes completeness comes from
        the deterministic report only; a partial screening pass is tracked
        separately (#1148).
        """
        if rpt.completeness == "complete":
            self._release_notes_completeness = "complete"
            if not rpt.screening_complete:
                self._screening_gap = (
                    rpt.screening_batches_done,
                    rpt.screening_batches_total,
                )
                self._screening_unscreened_domains = list(
                    rpt.screening_unscreened_domains
                )
        else:
            self._release_notes_completeness = "incomplete"
        self._report_highlights = [
            f"{h.domain}: {h.feature}" for h in rpt.screening_highlights[:5]
        ]
        self._installed_bc_found = bool(rpt.bc_installed)
        self._core_report_blog_url = rpt.blog_url
        self._core_release_report = rpt

    async def _get_update_release_notes(self, target_version: str) -> ToolResult:
        """Fetch release notes for a specific HA version or HACS/App update."""
        if not target_version:
            return ToolResult(
                tool_name="get_update_release_notes",
                success=False,
                output="",
                error="target_version is required",
            )
        try:
            from agents.ha_update_manager import (
                _is_alert_only,
                fetch_release_notes_cached,
            )
            import config as _cfg

            # Match the stored update status when the passed version contains
            # (or equals) the pending update's latest_version.  This handles the
            # common pattern of the model calling
            # get_update_release_notes("openthread_border_router 3.2.1") where the
            # argument is "component version" rather than a bare version string.
            _release_url: Optional[str] = None
            _changelog_url: Optional[str] = None
            _entity_id: Optional[str] = None
            _bare_version = target_version  # may be overridden below
            if self._pending_update_status is not None:
                _pv = self._pending_update_status.latest_version or ""
                # Normalise both sides by stripping any leading "v" prefix before
                # comparing — the model may pass "5.11.1" while HA stores "v5.11.1".
                _pv_norm = _pv.lstrip("v")
                _tv_norm = target_version.lstrip("v")
                if _pv and (
                    _pv in target_version or (_pv_norm and _pv_norm in _tv_norm)
                ):
                    _release_url = self._pending_update_status.release_url
                    _changelog_url = getattr(
                        self._pending_update_status, "changelog_url", None
                    )
                    _entity_id = self._pending_update_status.entity_id
                    _bare_version = _pv
                elif _pv:
                    # Version mismatch: the model requested notes for a different
                    # component.  Return an error so the wrong component's notes
                    # never satisfy the _release_notes_completeness gate and enable
                    # an accidental auto-apply (e.g. HA Core notes for a HACS
                    # integration update).
                    return ToolResult(
                        tool_name="get_update_release_notes",
                        success=False,
                        output="",
                        error=(
                            f"Version mismatch: the pending update is "
                            f"{self._pending_update_status.entity_id} "
                            f"version {_pv!r}, but you requested {target_version!r}. "
                            f"Call get_update_release_notes({_pv!r}) to fetch "
                            "release notes for the pending update."
                        ),
                    )

            # ── Core report short-circuit ─────────────────────────────────
            # When a pre-built CoreReleaseReport exists for this version, return a
            # compact digest instead of re-fetching the blog.  This avoids the 8k
            # fetch_url cap and surfaces screening flags from the screening pass.
            _is_ha_core_ver_early = _bare_version[
                :4
            ].isdigit() and _bare_version.startswith("20")
            if _is_ha_core_ver_early:
                from pathlib import Path as _Path

                from utils.knowledge.ha_release_report import (
                    CoreReleaseReport as _CRR,
                    format_core_release_digest,
                )
                from paths import get_dirs as _get_dirs

                _report_path = (
                    _get_dirs().state_dir
                    / "update_reports"
                    / f"core_{_bare_version}.json"
                )
                if _report_path.exists():
                    try:
                        _rpt = _CRR.model_validate_json(
                            _report_path.read_text(encoding="utf-8")
                        )
                        # Invalidate reports built for a different installed version
                        _rpt_iv = _rpt.installed_version
                        _pending_iv = (
                            self._pending_update_status.installed_version or ""
                            if self._pending_update_status is not None
                            else ""
                        )
                        if _rpt_iv and _pending_iv and _rpt_iv != _pending_iv:
                            raise ValueError(
                                f"stale report: built from {_rpt_iv!r}, "
                                f"current installed {_pending_iv!r}"
                            )
                        digest = format_core_release_digest(_rpt)
                        self.adopt_core_release_report(_rpt)
                        if not digest.strip():
                            digest = "Release report built but no relevant changes found for installed integrations."
                        return ToolResult(
                            tool_name="get_update_release_notes",
                            success=True,
                            output=digest[:16000],
                        )
                    except Exception:  # nosec B110
                        pass  # fall through to legacy path on parse error

            _ws_fetcher = None
            if self._ws_client is not None:
                _ws_fetcher = self._ws_client.get_update_release_notes

            # For HA Core upgrades that skip minor versions, prepend intermediate
            # milestone notes so breaking changes from skipped versions are visible.
            from agents.ha_update_manager import _enumerate_intermediate_core_versions

            _installed = ""
            if self._pending_update_status is not None:
                _installed = self._pending_update_status.installed_version or ""
            _is_ha_core_ver = _bare_version[:4].isdigit() and _bare_version.startswith(
                "20"
            )
            if (
                _is_ha_core_ver
                and _installed
                and _installed[:4].isdigit()
                and _installed.startswith("20")
            ):
                _versions_to_fetch = _enumerate_intermediate_core_versions(
                    _installed, _bare_version
                )
            else:
                _versions_to_fetch = [_bare_version]

            _inter_parts: list[str] = []
            for _iv in _versions_to_fetch[:-1]:
                try:
                    _iv_notes = await fetch_release_notes_cached(
                        _iv,
                        _cfg.HA_UPDATE_RELEASE_NOTES_CACHE_DIR,
                    )
                    if _iv_notes.startswith("STUB:"):
                        _iv_notes = _iv_notes[len("STUB:") :].lstrip()
                    elif _iv_notes.startswith("INCOMPLETE: "):
                        _iv_notes = _iv_notes[len("INCOMPLETE: ") :]
                    _inter_parts.append(f"# {_iv}\n\n{_iv_notes}")
                except Exception:  # nosec B110
                    pass

            notes = await fetch_release_notes_cached(
                _bare_version,
                _cfg.HA_UPDATE_RELEASE_NOTES_CACHE_DIR,
                entity_id=_entity_id,
                release_url=_release_url,
                changelog_url=_changelog_url,
                ws_fetcher=_ws_fetcher,
            )
            # Cached blog-URL stubs carry an internal "STUB:" marker for the
            # RAG scraper; the agent should see only the notes.
            if notes.startswith("STUB:"):
                notes = notes[len("STUB:") :].lstrip()
            # Beta-fallback notes carry "INCOMPLETE: " — they don't satisfy the
            # release-notes gate (the real blog post was unreachable).
            _incomplete = False
            if notes.startswith("INCOMPLETE: "):
                notes = notes[len("INCOMPLETE: ") :]
                _incomplete = True
                self._release_notes_completeness = "incomplete"
            # Mark that real notes were obtained (not the "unavailable" sentinel).
            _UNAVAILABLE_SENTINEL = "Release notes unavailable"
            if _is_alert_only(notes):
                # HA's OS-update WS body is only a "reboot required" alert (#1029).
                if _release_url:
                    notes += (
                        "\n[Stub only — these are not the release notes. Fetch the"
                        f" release URL with fetch_url({_release_url!r}).]"
                    )
            elif not notes.startswith(_UNAVAILABLE_SENTINEL) and not _incomplete:
                self._release_notes_completeness = "complete"
            if _incomplete:
                notes = (
                    "[WARNING: Official release notes were unreachable."
                    " These are beta pre-release notes and may omit the final"
                    " breaking-changes list. Any 'no breaking changes' finding"
                    " is UNVERIFIED.]\n\n" + notes
                )

            # For complete HA Core notes, restructure to surface installed-
            # integration breaking changes at the top.  Apply to the target
            # version's notes before combining with intermediate-version parts
            # so the BC section of the final release is always formatted.
            if (
                _is_ha_core_ver
                and self._release_notes_completeness == "complete"
                and self._ha_profile is not None
            ):
                from utils.knowledge.ha_blog_scraper import (
                    format_core_notes_for_analysis,
                )

                _installed_integrations = list(
                    self._ha_profile.installed_integrations or []
                )
                notes = format_core_notes_for_analysis(notes, _installed_integrations)
                self._installed_bc_found = "**Affects this instance:**" in notes

            # Add-on / HACS changelogs carry the whole history: keep only the
            # sections between the installed and target versions so skipped
            # intermediate releases are visible and the cap isn't spent on
            # history (#1422).
            if not _is_ha_core_ver and _installed and _entity_id is not None:
                from agents.ha_update_manager import slice_changelog_to_range

                notes = slice_changelog_to_range(notes, _installed, _bare_version)

            # Wrapper add-ons point at upstream GitHub releases: fetch the
            # in-range upstream notes so a skipped upstream Breaking section is
            # visible (#1424).
            if not _is_ha_core_ver and _entity_id is not None:
                notes = await self._append_upstream_release_notes(
                    notes,
                    _installed,
                    _bare_version,
                    _entity_id,
                    _release_url or _changelog_url,
                    _cfg.HA_UPDATE_RELEASE_NOTES_CACHE_DIR,
                )

            if _inter_parts:
                notes = (
                    "\n\n---\n\n".join(_inter_parts)
                    + f"\n\n---\n\n# {_bare_version}\n\n{notes}"
                )

            return ToolResult(
                tool_name="get_update_release_notes",
                success=True,
                output=notes[:16000],
            )
        except Exception as exc:
            return ToolResult(
                tool_name="get_update_release_notes",
                success=False,
                output="",
                error=str(exc),
            )

    async def _append_upstream_release_notes(
        self,
        notes: str,
        installed: str,
        target: str,
        entity_id: str,
        own_url: Optional[str],
        cache_dir: str,
    ) -> str:
        """Append upstream GitHub release notes linked from add-on *notes* (#1424).

        Notes count as complete only when every in-range upstream release was
        fetched; otherwise completeness drops to ``incomplete`` and a warning is
        prepended.  When the add-on's own notes were unavailable, its own
        release link (the derived ``changelog_url``) is followed too, and a
        complete result replaces the "unavailable" sentinel.
        """
        from agents.ha_update_manager import (
            fetch_upstream_release_notes,
            github_repo_of,
        )

        unavailable = notes.startswith("Release notes unavailable")
        up = await fetch_upstream_release_notes(
            notes,
            installed,
            target,
            cache_dir,
            entity_id,
            own_repo=None if unavailable else github_repo_of(own_url),
        )
        if up is None:
            return notes
        repos = ", ".join(up.repos)
        if unavailable:
            if up.complete and up.text:
                self._release_notes_completeness = "complete"
                return (
                    f"[Release notes from GitHub releases of {repos}, versions "
                    f"after {installed} up to {target}.]\n\n{up.text}"
                )
            return notes
        if up.text:
            notes += (
                f"\n\n---\n\n[This changelog defers to upstream {repos}. Upstream "
                f"release notes for versions after {installed} up to {target} "
                f"follow.]\n\n{up.text}"
            )
        if not up.complete:
            self._release_notes_completeness = "incomplete"
            notes = (
                f"[WARNING: Upstream release notes from {repos} could not be fully"
                f" retrieved ({up.reason or 'unknown reason'}). Any 'no breaking"
                " changes' finding is UNVERIFIED.]\n\n" + notes
            )
        return notes

    async def _get_pueo_command_catalog(self) -> ToolResult:
        """Return the full Pueo HA dependency manifest grouped by API type."""
        from agents.ha_update_manager import PUEO_HA_DEPENDENCIES

        lines: list[str] = []
        section_labels = {
            "ssh_commands": "SSH commands",
            "websocket_commands": "WebSocket commands",
            "rest_paths": "REST paths",
            "integrations": "HA integrations relied on",
            "repair_id_patterns": "Repair ID patterns",
            "ssh_file_paths": "SSH file paths",
        }
        for section, label in section_labels.items():
            entries = PUEO_HA_DEPENDENCIES.get(section, [])
            if not entries:
                continue
            lines.append(f"\n{label}:")
            for entry in entries:
                key = (
                    entry.get("cmd")
                    or entry.get("path")
                    or entry.get("domain")
                    or entry.get("pattern", "")
                )
                feature = entry.get("feature", "")
                note = entry.get("note", "")
                note_str = f" ({note})" if note else ""
                lines.append(f"  - {key}: {feature}{note_str}")

        return ToolResult(
            tool_name="get_pueo_command_catalog",
            success=True,
            output="Pueo HA dependency catalog:" + "\n".join(lines),
        )

    async def _grep_config_yaml(
        self, pattern: str, paths: tuple[str, ...], extended: bool
    ) -> tuple[int, str, str]:
        """Search YAML files under *paths* on the HA host for *pattern*.

        HAOS ships BusyBox grep (no ``--include``/``--exclude``), so files are
        listed with ``find`` and passed to grep explicitly. Missing paths are
        skipped. The pattern is shell-quoted. Returns ``(rc, stdout, stderr)``
        with grep semantics: 0 = match, 1 = no match, >=2 = error (#1146).
        """
        assert self._ha_ssh is not None  # nosec B101 — callers check first
        excludes = " ".join(f"! -name '*{w}*'" for w in _BC_SEARCH_EXCLUDE_WORDS)
        script = (
            "set -f\nIFS='\n'\nset --\n"
            f"for p in {' '.join(shlex.quote(x) for x in paths)}; do "
            '[ -e "$p" ] && set -- "$@" "$p"; done\n'
            "[ $# -eq 0 ] && exit 1\n"
            f"files=$(find \"$@\" -type f -name '*.yaml' {excludes})\n"
            '[ -z "$files" ] && exit 1\n'
            f"grep -nH {'-E' if extended else '-F'} -e {shlex.quote(pattern)} -- $files\n"
        )
        return await self._ha_ssh.run(f"sh -c {shlex.quote(script)}", check=False)

    async def _check_config_against_breaking_change(
        self, config_key: str, breaking_change_desc: str
    ) -> ToolResult:
        """Check whether a config key is present in the live HA configuration.yaml."""
        if not config_key:
            return ToolResult(
                tool_name="check_config_against_breaking_change",
                success=False,
                output="",
                error="config_key is required",
            )
        if self._ha_ssh is None:
            return ToolResult(
                tool_name="check_config_against_breaking_change",
                success=False,
                output="",
                error="No SSH client available; cannot read live config",
            )
        try:
            rc, content, stderr = await self._grep_config_yaml(
                config_key, _BC_CONFIG_SEARCH_PATHS, extended=False
            )
            if rc >= 2:
                return ToolResult(
                    tool_name="check_config_against_breaking_change",
                    success=False,
                    output="",
                    error=f"config search failed (exit {rc}): {stderr.strip()[:300]}",
                )
            status = "PRESENT" if rc == 0 else "NOT FOUND"
            return ToolResult(
                tool_name="check_config_against_breaking_change",
                success=True,
                output=(
                    f"Config key '{config_key}': {status}\n"
                    f"Breaking change: {breaking_change_desc}\n"
                    f"Grep output: {content[:500]}"
                ),
            )
        except Exception as exc:
            return ToolResult(
                tool_name="check_config_against_breaking_change",
                success=False,
                output="",
                error=str(exc),
            )

    async def _check_automation_references(
        self, pattern: str, breaking_change_desc: str = ""
    ) -> ToolResult:
        """Search automation YAML files for deprecated service calls or entity platforms."""
        if not pattern:
            return ToolResult(
                tool_name="check_automation_references",
                success=False,
                output="",
                error="pattern is required",
            )
        if self._ha_ssh is None:
            return ToolResult(
                tool_name="check_automation_references",
                success=False,
                output="",
                error="No SSH client available; cannot read live automations",
            )
        try:
            rc, content, stderr = await self._grep_config_yaml(
                pattern, _BC_AUTOMATION_SEARCH_PATHS, extended=True
            )
            if rc >= 2:
                return ToolResult(
                    tool_name="check_automation_references",
                    success=False,
                    output="",
                    error=f"automation search failed (exit {rc}): {stderr.strip()[:300]}",
                )
            status = "FOUND" if rc == 0 else "NOT FOUND"
            desc_line = (
                f"Pattern: {breaking_change_desc}\n" if breaking_change_desc else ""
            )
            return ToolResult(
                tool_name="check_automation_references",
                success=True,
                output=(
                    f"Automation references '{pattern}': {status}\n"
                    f"{desc_line}"
                    f"Grep output: {content[:500]}"
                ),
            )
        except Exception as exc:
            return ToolResult(
                tool_name="check_automation_references",
                success=False,
                output="",
                error=str(exc),
            )

    async def _finish_update_analysis(
        self,
        safe_to_update: bool,
        breaking_changes: list,
        affected_config_keys: list,
        pueo_command_risks: list,
        recommendation: str,
        instance_impact: str,
        proposed_config_fixes: list,
        create_hitl_card: bool,
        prerequisites: Optional[list] = None,
        deprecations: Optional[list] = None,
        new_features: Optional[list] = None,
        risk_score: Optional[str] = None,
        confidence: Optional[float] = None,
        highlights: Optional[list] = None,
        bc_verdicts: Optional[list] = None,
        **_extra: Any,
    ) -> ToolResult:
        """Create a HITL approval card for the pending HA update."""
        # Use per-BC assessment verdicts when available (the new path);
        # fall back to model-supplied bc_verdicts for backward compatibility.
        _rpt = self._core_release_report
        _all_bc_names: list[str] = []
        if _rpt is not None:
            _all_bc_names = [
                e.name for e in list(_rpt.bc_installed) + list(_rpt.bc_general)
            ]
        if self._bc_assessments:
            _normalized_verdicts = _normalize_bc_verdicts(
                list(self._bc_assessments.values()), _all_bc_names
            )
        else:
            _normalized_verdicts = _normalize_bc_verdicts(bc_verdicts, _all_bc_names)
        _normalized_flag_verdicts: list[dict] = []
        if _normalized_verdicts:
            instance_impact = _derive_instance_impact(_normalized_verdicts)
            safe_to_update = instance_impact != "high"
            recommendation = _derive_recommendation(_normalized_verdicts)
            # When verdicts exist, breaking_changes lists BCs that need attention —
            # action_needed, user_check, or not_assessed (never model free text).
            breaking_changes = [
                v["bc"]
                for v in _normalized_verdicts
                if v.get("verdict") in ("action_needed", "user_check", "not_assessed")
            ]
            # Collect grounded config fixes from per-BC assessments.  The main
            # loop judged no BC itself, so its affected-keys guess is dropped.
            if self._bc_assessments:
                affected_config_keys = []
                proposed_config_fixes = [
                    v["config_fix"]
                    for v in self._bc_assessments.values()
                    if v.get("config_fix")
                ]
        # Derive pueo_command_risks and safety verdict from pueo_impact sessions.
        # When pueo impact sessions ran, their verdicts are authoritative for the
        # pueo_command_risks field; the model-supplied value is ignored.
        _pueo_verdicts_list = list(self._pueo_verdicts.values())
        if _pueo_verdicts_list:
            pueo_command_risks = [
                f"{v['dependency']}: {v['reason']}"
                for v in _pueo_verdicts_list
                if v.get("verdict") in ("breaks_pueo", "dev_check")
            ]
            # Any breaks_pueo verdict makes the update unsafe regardless of BC verdicts.
            if any(v.get("verdict") == "breaks_pueo" for v in _pueo_verdicts_list):
                safe_to_update = False
                log.warning(
                    "update_analysis_breaks_pueo",
                    count=sum(
                        1
                        for v in _pueo_verdicts_list
                        if v.get("verdict") == "breaks_pueo"
                    ),
                )

        # Server-side enforcement: core/OS/Supervisor always require a card at levels 0–3.
        # Level 4 + high confidence + safe_to_update is the only allowed bypass (ADR 035).
        if (
            not create_hitl_card
            and self._pending_update_status is not None
            and self._pending_update_status.component.lower()
            in {"homeassistant", "core", "os", "supervisor"}
        ):
            from utils.agent.autonomy import AutonomyGate as _AG, AutonomyLevel

            _l4 = (
                self._gate is not None
                and isinstance(self._gate, _AG)
                and self._gate.level == AutonomyLevel.FULL_AUTONOMOUS
            )
            _hc = (
                confidence is not None
                and confidence >= __import__("config").AUTO_APPLY_CONFIDENCE_THRESHOLD
            )
            if not (_l4 and _hc and safe_to_update):
                create_hitl_card = True

        # Unverified-analysis override: force a card and cap confidence when
        # (a) no real release notes were obtained, or
        # (b) installed BCs exist but no assessment pass ran (and no per-session check).
        # The model must never auto-apply based on an unverified "no breaking changes" claim.
        _notes_incomplete = self._release_notes_completeness != "complete"
        _bc_unchecked = (
            self._installed_bc_found
            and self._release_notes_completeness == "complete"
            and not self._bc_assessments  # assessment pass covers all BCs
            and not any(
                n == "check_config_against_breaking_change"
                for n, _ in self._session_outputs
            )
        )
        _screening_partial = not _notes_incomplete and self._screening_gap is not None
        _pueo_not_assessed = any(
            v.get("verdict") == "dev_check"
            and "assessment did not complete" in v.get("reason", "")
            for v in _pueo_verdicts_list
        )
        _unverified = (
            _notes_incomplete
            or _bc_unchecked
            or _screening_partial
            or self._bc_assessment_gap
            or _pueo_not_assessed
        )
        if self._pending_update_status is not None and _unverified:
            create_hitl_card = True
            if confidence is not None and confidence > 0.5:
                confidence = 0.5
            # Build advisory from all applicable gaps, not just the first.
            _advisory_parts: list[str] = []
            if _notes_incomplete:
                _advisory_parts.append(
                    "Release notes could not be retrieved — verdict not verified against"
                    " the changelog. "
                )
                log.warning(
                    "update_analysis_no_release_notes",
                    component=self._pending_update_status.component,
                    version=self._pending_update_status.latest_version,
                )
            if _bc_unchecked:
                _advisory_parts.append(
                    "Breaking changes found for installed integrations but no config"
                    " check was performed — impact unconfirmed. "
                )
                log.warning(
                    "update_analysis_bc_not_checked",
                    component=self._pending_update_status.component,
                    version=self._pending_update_status.latest_version,
                )
            if self._bc_assessment_gap:
                _advisory_parts.append(
                    "Some BC assessments could not complete — results may be incomplete. "
                )
                log.warning(
                    "update_analysis_bc_assessment_gap",
                    component=self._pending_update_status.component,
                    version=self._pending_update_status.latest_version,
                )
            if _screening_partial:
                _advisory_parts.append(
                    _screening_gap_prefix(
                        self._screening_gap,
                        self._screening_unscreened_domains or None,
                    )
                )
                log.warning(
                    "update_analysis_screening_partial",
                    component=self._pending_update_status.component,
                    version=self._pending_update_status.latest_version,
                    screening_gap=self._screening_gap,
                )
            if _pueo_not_assessed:
                _advisory_parts.append(
                    "Pueo dependency impact could not be fully assessed. "
                )
                log.warning(
                    "update_analysis_pueo_not_assessed",
                    component=self._pending_update_status.component,
                    version=self._pending_update_status.latest_version,
                )
            recommendation = "".join(_advisory_parts) + recommendation

        # OS-ordering guard: when Core analysis completes while HAOS is also pending,
        # warn and force a card — HAOS must be updated before Core.  Auto-apply is
        # never safe out-of-order, even at FULL_AUTONOMOUS.
        if (
            self._pending_update_status is not None
            and self._pending_update_status.component.lower()
            in {"core", "homeassistant"}
            and self._rest_client is not None
        ):
            _os_pending = False
            try:
                from utils.ha.ha_rest_client import (
                    get_update_status as _get_all_update_status,
                )

                _all_updates = await _get_all_update_status(self._rest_client)
                _os_pending = any(
                    u.component == "os" and u.update_available and u.state_known
                    for u in _all_updates
                )
            except Exception:  # nosec B110
                pass
            if _os_pending:
                create_hitl_card = True
                recommendation = (
                    "⚠️ HAOS update also pending — update OS first. "
                ) + recommendation
                log.info(
                    "update_analysis_os_pending_with_core",
                    component=self._pending_update_status.component,
                    version=self._pending_update_status.latest_version,
                )

        # Gate override: the user's autonomy level may require approval even if the LLM
        # decided create_hitl_card=False. Updates are always at least MEDIUM risk.
        if not create_hitl_card and self._gate is not None:
            from utils.agent.autonomy import RiskLevel

            gate_allows = await asyncio.to_thread(
                self._gate.should_auto_execute, RiskLevel.MEDIUM
            )
            if not gate_allows:
                create_hitl_card = True

        if not create_hitl_card:
            # Core/OS/Supervisor updates are blocked from auto-apply unless:
            # • autonomy level is FULL_AUTONOMOUS (4), AND
            # • safe_to_update=True, AND
            # • confidence ≥ AUTO_APPLY_CONFIDENCE_THRESHOLD
            from utils.agent.autonomy import AutonomyGate as _AutonomyGate
            from utils.agent.autonomy import AutonomyLevel

            _BLOCKED_COMPONENTS = {"homeassistant", "core", "os", "supervisor"}
            _is_level4 = (
                self._gate is not None
                and isinstance(self._gate, _AutonomyGate)
                and self._gate.level == AutonomyLevel.FULL_AUTONOMOUS
            )
            _high_confidence: bool = False
            if _is_level4 and safe_to_update and confidence is not None:
                from config import AUTO_APPLY_CONFIDENCE_THRESHOLD

                _high_confidence = confidence >= AUTO_APPLY_CONFIDENCE_THRESHOLD
            _is_blocked = (
                self._pending_update_status is not None
                and self._pending_update_status.component.lower() in _BLOCKED_COMPONENTS
                and not (_is_level4 and _high_confidence)
            )
            # Only signal auto-apply when a real gate is present, execution is approved,
            # and the component is not in the hard-blocked set.
            if (
                safe_to_update
                and self._gate is not None
                and self._pending_update_status is not None
                and not _is_blocked
            ):
                # Pending-card guard: if a human has already been presented with an
                # approval card for this entity and hasn't responded yet, do NOT
                # auto-apply over that pending decision.
                _u = self._pending_update_status
                _suppkey = f"update:{_u.entity_id}"
                _db = self._db_path or ""
                _card_pending = False
                if _db:
                    _card_pending = await asyncio.to_thread(
                        _update_card_is_pending, _suppkey, _db
                    )
                if _card_pending:
                    log.info(
                        "update_auto_apply_skipped_pending_card",
                        component=_u.component,
                        version=_u.latest_version,
                        suppression_key=_suppkey,
                    )
                    return ToolResult(
                        tool_name="finish_update_analysis",
                        success=True,
                        output=(
                            f"Update {_u.component} {_u.latest_version}: "
                            "a human approval card is already pending — "
                            "auto-apply skipped to preserve that decision."
                        ),
                    )
                self._pending_auto_apply = True
                # Reaching auto-apply implies release notes were obtained (a
                # no-notes run forces a card above), so the verdict is SAFE.
                self._auto_apply_advisory = f"Advisory: SAFE — {recommendation}"
                # The install result verifies this session, not the end of the
                # analysis (ADR 046); defer like a queued card.
                self._hitl_card_queued = True
                try:
                    from utils.core.timeline import write_timeline_event

                    await asyncio.to_thread(
                        write_timeline_event,
                        "INFO",
                        "update_check",
                        f"Update analysis: {_u.component} → {_u.latest_version}"
                        " — SAFE, auto-applying",
                        {"component": _u.component, "version": _u.latest_version},
                    )
                except Exception:  # nosec B110
                    pass
                return ToolResult(
                    tool_name="finish_update_analysis",
                    success=True,
                    output="Update analysis complete. Auto-apply authorized by autonomy gate.",
                )
            # Not safe to update, or no gate: suppress re-analysis.
            if self._pending_update_status is not None:
                from agents.ha_log_monitor import _update_mark_card_sent
                from utils.hitl.card_types import CARD_TYPE_UPDATE

                _u = self._pending_update_status
                _analyzed_key = f"update_analyzed:{_u.entity_id}:{_u.latest_version}"
                await asyncio.to_thread(
                    _update_mark_card_sent,
                    _analyzed_key,
                    CARD_TYPE_UPDATE,
                    f"Analysis: {_u.component} {_u.latest_version} — no card needed",
                )
                try:
                    from utils.core.timeline import write_timeline_event

                    await asyncio.to_thread(
                        write_timeline_event,
                        "INFO",
                        "update_check",
                        f"Update analysis: {_u.component} → {_u.latest_version}"
                        " — no approval required",
                        {"component": _u.component, "version": _u.latest_version},
                    )
                except Exception:  # nosec B110
                    pass
            return ToolResult(
                tool_name="finish_update_analysis",
                success=True,
                output="Update analysis complete. No approval card required.",
            )
        update = self._pending_update_status
        if update is None:
            return ToolResult(
                tool_name="finish_update_analysis",
                success=False,
                output="",
                error="No pending update status stored on executor",
            )
        from agents.ha_log_monitor import (
            _update_mark_card_sent,
        )
        from utils.hitl.card_types import CARD_TYPE_UPDATE
        from utils.hitl.hitl_tracker import stable_nid
        from utils.disk.resource import get_resource_status

        suppression_key = f"update:{update.entity_id}"
        analyzed_key = f"update_analyzed:{update.entity_id}:{update.latest_version}"

        # Race guard: skip duplicate card only when the approval is for THIS version
        # and has not yet been resolved.  Checking analyzed_key prevents a stale
        # approval (e.g. 3.2.0) from silently swallowing cards for later versions.
        if await asyncio.to_thread(
            _suppression_is_approved, suppression_key, analyzed_key, self._db_path
        ):
            log.info(
                "finish_update_analysis_skipped_already_approved",
                component=update.component,
                version=update.latest_version,
                suppression_key=suppression_key,
            )
            try:
                from utils.core.timeline import write_timeline_event

                await asyncio.to_thread(
                    write_timeline_event,
                    "INFO",
                    "update_check",
                    f"Update analysis: {update.component} → {update.latest_version}"
                    " — skipped (approval already recorded for this version)",
                    {"component": update.component, "version": update.latest_version},
                )
            except Exception:  # nosec B110
                pass
            return ToolResult(
                tool_name="finish_update_analysis",
                success=True,
                output=(
                    f"Update {update.component} {update.latest_version} was approved "
                    "while analysis was running — skipping duplicate card."
                ),
            )

        # Use "UNVERIFIED" instead of "SAFE" when analysis is incomplete:
        # no release notes were obtained, OR installed-integration BCs were not checked.
        advisory = (
            "UNVERIFIED"
            if (_unverified and safe_to_update)
            else ("SAFE" if safe_to_update else "REVIEW REQUIRED")
        )
        _component_risk = (
            "CRITICAL"
            if update.component in ("core", "os")
            else "HIGH" if update.component == "supervisor" else "MEDIUM"
        )
        _component_class_label: Optional[str] = None
        if update.component.lower() in ("core", "os", "homeassistant"):
            _component_class_label = "Core (always requires approval)"
        elif update.component.lower() == "supervisor":
            _component_class_label = "Supervisor (always requires approval)"
        body_parts = [f"Component: {update.component}"]
        # Security badge: when a security alert triggered this analysis (ADR 060).
        if self._security_alert:
            _alert_title = self._security_alert.get("title", "Security alert")
            _req_v = self._security_alert.get("required_version", "")
            _sec_line = f"🔒 Security update: {_alert_title}"
            if _req_v:
                _sec_line += f" (requires Core ≥ {_req_v})"
            body_parts.append(_sec_line)
        if _component_class_label:
            body_parts.append(f"Component class: {_component_class_label}")
        else:
            body_parts.append(f"Risk: {_component_risk}")
        if risk_score:
            body_parts.append(f"Pueo assessment: {risk_score}")
        if update.release_summary:
            body_parts.append(f"Summary: {update.release_summary}")
        if _normalized_verdicts:
            _before_bcs = [
                v["bc"]
                for v in _normalized_verdicts
                if v.get("verdict") == "action_needed"
                and v.get("when") != "after_update"
            ]
            _after_bcs = [
                v["bc"]
                for v in _normalized_verdicts
                if v.get("verdict") == "action_needed"
                and v.get("when") == "after_update"
            ]
            _check_bcs = [
                v["bc"]
                for v in _normalized_verdicts
                if v.get("verdict") in ("user_check", "not_assessed")
            ]
            if _before_bcs:
                body_parts.append(f"🚫 Fix before updating: {', '.join(_before_bcs)}")
                if proposed_config_fixes:
                    body_parts.append("Config fixes available — see details below.")
            elif _after_bcs or _check_bcs:
                body_parts.append(f"Advisory: {advisory} — {recommendation}")
            else:
                body_parts.append("✅ No breaking changes affect this install.")
        else:
            body_parts.append(f"Advisory: {advisory} — {recommendation}")
            if instance_impact != "none":
                body_parts.append(f"⚠️ Instance impact: {instance_impact.upper()}")
                if not safe_to_update and proposed_config_fixes:
                    body_parts.append(
                        "🚫 Config fixes required before updating — see details below."
                    )
                elif not safe_to_update:
                    body_parts.append("Review the items below before updating.")
            elif breaking_changes:
                body_parts.append(
                    "✅ None of the breaking changes affect your install. Safe to proceed."
                )
        _rs = get_resource_status()
        disk_headroom_warning: Optional[str] = None
        if update.component in ("core", "os") and _rs is not None:
            from agents.ha_update_manager import required_update_headroom_gb

            _headroom = required_update_headroom_gb()
            if _rs.disk_free_gb < _headroom:
                disk_headroom_warning = (
                    f"⚠️ Disk free is {_rs.disk_free_gb:.1f} GB — "
                    f"{_headroom:.1f} GB required for a safe update. "
                    "Consider running disk recovery before approving."
                )
                body_parts.append(disk_headroom_warning)

        body = "\n".join(body_parts)
        subject = (
            f"Update available: {update.component} "
            f"{update.installed_version} → {update.latest_version}"
        )
        # Marketplace pre-notice check: probe marketplace/info so the card can warn
        # the user to accept the notice before approving.  Deterministic — no LLM.
        _ep = getattr(update, "entity_picture", None) or ""
        _is_hacs_update = not _ep.startswith("/api/hassio/addons/")
        _marketplace_notice_pending = False
        if _is_hacs_update and self._ws_client is not None:
            try:
                _mp = await self._ws_client.marketplace_info()
                if _mp is not None and not _mp.get("warning_accepted", True):
                    _marketplace_notice_pending = True
            except Exception:  # nosec B110
                pass

        payload: dict = {
            "notification_id": stable_nid(suppression_key),
            "card_type": CARD_TYPE_UPDATE,
            "suppression_key": suppression_key,
            "component": update.component,
            "entity_id": update.entity_id,
            "installed_version": update.installed_version,
            "latest_version": update.latest_version,
            "release_url": update.release_url,
            "release_summary": update.release_summary,
            "risk": _component_risk,
            "severity": _component_risk,
            "breaking_changes": breaking_changes,
            "affected_config_keys": affected_config_keys,
            "pueo_command_risks": pueo_command_risks,
            "advisory": recommendation,
            "safe_to_update": safe_to_update,
            "instance_impact": instance_impact,
            "effective_safe_to_update": safe_to_update and not _unverified,
            "instance_impact_summary": recommendation,
            "proposed_config_fixes": proposed_config_fixes,
            "disk_headroom_warning": disk_headroom_warning,
            "security_alert": self._security_alert,
            "marketplace_notice_pending": _marketplace_notice_pending,
            "prerequisites": prerequisites or [],
            "deprecations": deprecations or [],
            "new_features": new_features or [],
            "risk_score": risk_score or "",
            "episode_id": self._episode_id,
            "release_notes_completeness": self._release_notes_completeness,
            "installed_bc_found": self._installed_bc_found,
            "component_class_label": _component_class_label or "",
            "highlights": list(highlights or self._report_highlights)[:5],
            "blog_url": self._core_report_blog_url
            or (
                f"https://github.com/home-assistant/core/releases/tag/{update.latest_version}"
                if update.component.lower() in ("core", "homeassistant")
                else (update.release_url or "")
            ),
            "report_id": (
                f"core_{update.latest_version}"
                if update.component.lower() in ("core", "homeassistant")
                else ""
            ),
            "bc_verdicts": _normalized_verdicts,
            "flag_verdicts": list(_rpt.flag_verdicts) if _rpt else [],
            "pueo_verdicts": _pueo_verdicts_list,
            "heads_up_items": list(_rpt.heads_up_items) if _rpt else [],
            "os_applicability": self._derive_os_applicability(),
            # Screening flags for the card.
            # - Developer flags: shown only when scan found a hit (no_action → hidden).
            # - User flags: shown when user_check verdict (regardless of severity);
            #   hidden when no_action verdict; severity filter (high/medium) otherwise.
            "screening_flags": [
                {
                    "domain": f.domain,
                    "severity": f.severity,
                    "change": f.change,
                    "audience": getattr(f, "audience", "user"),
                }
                for f in (_rpt.screening_flags if _rpt else [])
                if _include_screening_flag(f, list(_rpt.flag_verdicts) if _rpt else [])
            ],
        }
        # Deterministic patch-fix list from the CoreReleaseReport — core first,
        # rest alphabetical, capped at 40 entries (#1306).
        if _rpt and _rpt.patch_changes_by_domain:
            ordered = sorted(
                _rpt.patch_changes_by_domain.items(),
                key=lambda kv: ("" if kv[0] == "core" else kv[0]),
            )
            patch_changes: list[dict] = []
            for domain, entries in ordered:
                for entry in entries:
                    patch_changes.append(
                        {
                            "domain": domain,
                            "text": entry.text,
                            "prs": list(entry.prs),
                        }
                    )
                    if len(patch_changes) >= 40:
                        break
                if len(patch_changes) >= 40:
                    break
            payload["patch_changes"] = patch_changes
        else:
            payload["patch_changes"] = []
        # Related instance events for the "may relate" hints on the card (#1308).
        if _rpt and _rpt.related_instance_events:
            payload["related_instance_events"] = dict(_rpt.related_instance_events)
        else:
            payload["related_instance_events"] = {}
        # Verification for update cards is handled by the executor on install
        # (web/dashboard.py), not by a user Yes/No before install (#1304).
        payload["signature"] = self._session_signature
        await asyncio.to_thread(
            _update_mark_card_sent,
            suppression_key,
            CARD_TYPE_UPDATE,
            subject,
        )
        await self._notifier.send(subject=subject, body=body, payload=payload)
        # Persist verdicts to the CoreReleaseReport JSON for the report page.
        # (BC assessment pass already persisted verdicts earlier; this is a no-op
        # for the new path but keeps backward compat for the LLM-only fallback.)
        if (
            _normalized_verdicts
            and _rpt is not None
            and update.component.lower()
            in (
                "core",
                "homeassistant",
            )
        ):
            _rpt_path = (
                _get_dirs().state_dir
                / "update_reports"
                / f"core_{update.latest_version}.json"
            )
            if _rpt_path.exists():
                try:
                    _rpt.bc_verdicts = _normalized_verdicts
                    _rpt_path.write_text(
                        _rpt.model_dump_json(indent=2), encoding="utf-8"
                    )
                except Exception:  # nosec B110
                    pass
        self._hitl_card_queued = True
        self._hitl_card_id = payload["notification_id"]
        log.info(
            "update_hitl_card_sent",
            component=update.component,
            version=update.latest_version,
            suppression_key=suppression_key,
        )
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "update_check",
                f"Update analysis: {update.component} → {update.latest_version}"
                f" — {advisory}, approval card sent",
                {"component": update.component, "version": update.latest_version},
            )
        except Exception:  # nosec B110
            pass
        return ToolResult(
            tool_name="finish_update_analysis",
            success=True,
            output=f"Update approval card sent for {update.component} {update.latest_version}.",
        )

    async def _verify_resolution_issue_cleared(self, uuid: str) -> bool:
        """Return True when the resolution issue UUID is no longer present in ha resolution info."""
        if self._ha_ssh is None:
            return True
        try:
            _, stdout, _ = await self._ha_ssh.run(
                "ha resolution info --raw-json", check=False
            )
            data = json.loads(stdout.strip())
            issues = data.get("data", data).get("issues") or []
            return not any(str(issue.get("uuid", "")) == uuid for issue in issues)
        except Exception:  # nosec B110
            return True

    async def _finish_host_health(
        self,
        summary: str,
        root_cause: str,
        outcome: str,
        recommended_actions: list,
        verification_question: Optional[str] = None,
        fact_if_yes: Optional[str] = None,
        prediction: Optional[dict] = None,
    ) -> ToolResult:
        """Send a host-health investigation card and mark it as sent.

        When outcome='resolved' and the finding is a resolution_issue, re-checks
        ha resolution info to confirm the issue is actually gone before accepting
        the verdict. A still-present issue is downgraded to 'needs_action'.
        """
        import sqlite3 as _sqlite3

        import config as _cfg
        from utils.hitl.card_types import CARD_TYPE_HOST_HEALTH
        from utils.knowledge.session_verification import (
            default_verification_question,
            describe_prediction,
            normalize_prediction,
        )
        from utils.hitl.hitl_tracker import mark_card_sent, stable_nid

        if prediction is not None:
            _norm_pred = normalize_prediction(prediction)
            if _norm_pred is None:
                log.warning(
                    "finish_host_health_bad_prediction",
                    raw=str(prediction)[:200],
                )
                prediction = None  # Drop it; still send the card.
            else:
                prediction = _norm_pred

        finding = self._host_health_finding
        if finding is None:
            return ToolResult(
                tool_name="finish_host_health",
                success=True,
                output=summary or "Host health investigation complete.",
            )

        if outcome == "resolved" and finding.kind == "resolution_issue":
            uuid = finding.evidence.get("uuid", "")
            if uuid:
                still_present = not await self._verify_resolution_issue_cleared(uuid)
                if still_present:
                    outcome = "needs_action"
                    summary = (
                        f"[Re-check: issue {uuid[:8]}… still present in ha resolution info] "
                        + summary
                    )
                    if not recommended_actions:
                        recommended_actions = [
                            "The resolution issue was not cleared. Check ha resolution info"
                            " manually and verify the applied action succeeded."
                        ]
                    log.warning(
                        "host_health_resolved_claim_overridden",
                        uuid=uuid,
                        finding_key=finding.key,
                    )

        card_key = f"host_health:{finding.key}"
        _db = self._db_path
        with _sqlite3.connect(_db) as _conn:
            mark_card_sent(
                _conn,
                card_key,
                CARD_TYPE_HOST_HEALTH,
                _host_health_description(finding.kind, summary or ""),
            )

        import hashlib as _hashlib

        _payload: dict = {
            "notification_id": stable_nid(card_key),
            "card_type": CARD_TYPE_HOST_HEALTH,
            "suppression_key": card_key,
            "type": "host_health",
            "severity": finding.severity,
            "kind": finding.kind,
            "root_cause": root_cause,
            "outcome": outcome,
            "recommended_actions": recommended_actions,
            "evidence": finding.evidence,
            "episode_id": self._episode_id,
        }
        if outcome in ("informational", "monitoring") and not recommended_actions:
            _payload["informational"] = True
            _payload["fingerprint"] = _hashlib.sha256(
                (finding.kind + json.dumps(finding.evidence, sort_keys=True)).encode()
            ).hexdigest()[:16]
        _q = verification_question or default_verification_question(
            "host_health", _payload
        )
        if _q:
            _payload["verification_question"] = _q
            _payload["signature"] = self._session_signature
        if fact_if_yes:
            _payload["fact_if_yes"] = fact_if_yes
        if prediction is not None:
            # Already normalized above; prediction is a valid dict here.
            _payload["prediction"] = prediction
            _payload["prediction_text"] = describe_prediction(prediction)
        await self._notifier.send(
            subject=f"Pueo: Host health — {finding.kind}",
            body=summary,
            payload=_payload,
        )
        self._mark_card_queued(_payload["notification_id"])
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                finding.severity,
                "resource",
                f"Host health: {finding.kind} — {summary}",
                {"kind": finding.kind, "outcome": outcome},
            )
        except Exception:  # nosec B110
            pass
        return ToolResult(
            tool_name="finish_host_health",
            success=True,
            output=summary,
        )

    async def _finish_device_availability(
        self,
        summary: str,
        root_cause: str,
        outcome: str,
        recommended_actions: list,
        verification_question: Optional[str] = None,
        fact_if_yes: Optional[str] = None,
        prediction: Optional[dict] = None,
    ) -> ToolResult:
        """Send a device-availability investigation card and mark it as sent."""
        import sqlite3 as _sqlite3

        import config as _cfg
        from utils.hitl.card_types import CARD_TYPE_DEVICE_OFFLINE
        from utils.knowledge.session_verification import (
            default_verification_question,
            describe_prediction,
            normalize_prediction,
        )
        from utils.hitl.hitl_tracker import mark_card_sent, stable_nid

        if prediction is not None:
            _norm_pred = normalize_prediction(prediction)
            if _norm_pred is None:
                log.warning(
                    "finish_device_availability_bad_prediction",
                    raw=str(prediction)[:200],
                )
                prediction = None  # Drop it; still send the card.
            else:
                prediction = _norm_pred

        finding = self._device_availability_finding
        if finding is None:
            return ToolResult(
                tool_name="finish_device_availability",
                success=True,
                output=summary or "Device availability investigation complete.",
            )

        # Stale-finding guard: if every subject entity is now online, skip the card.
        # The session outcome is still recorded; only the notification is suppressed.
        if self._ws_client is not None:
            _subject_eids = await self._subject_device_entity_ids()
            if _subject_eids:
                try:
                    _live = await self._ws_client.get_states()
                    _live_by_id = {s["entity_id"]: s for s in _live}
                    _not_real = frozenset({"unavailable", "unknown"})
                    if all(
                        _live_by_id.get(eid, {}).get("state", "") not in _not_real
                        for eid in _subject_eids
                    ):
                        log.info(
                            "device_offline_recovered_before_finish",
                            domain=finding.domain,
                            config_entry_id=finding.config_entry_id,
                        )
                        return ToolResult(
                            tool_name="finish_device_availability",
                            success=True,
                            output=summary
                            or "Device already recovered; card not sent.",
                        )
                except Exception:  # nosec B110
                    pass

        card_key = f"device_offline:{finding.config_entry_id}"
        device_names = [d["name"] for d in finding.devices]
        _first = device_names[0] if device_names else finding.domain
        _extra = f" +{len(device_names) - 1} more" if len(device_names) > 1 else ""
        _offline_desc = f"Device offline: {_first}{_extra} ({finding.domain})"
        _db = self._db_path
        with _sqlite3.connect(_db) as _conn:
            mark_card_sent(
                _conn,
                card_key,
                CARD_TYPE_DEVICE_OFFLINE,
                _offline_desc,
            )

        _payload: dict = {
            "notification_id": stable_nid(card_key),
            "card_type": CARD_TYPE_DEVICE_OFFLINE,
            "suppression_key": card_key,
            "type": "device_offline",
            "domain": finding.domain,
            "config_entry_id": finding.config_entry_id,
            "devices": finding.devices,
            "root_cause": root_cause,
            "outcome": outcome,
            "recommended_actions": recommended_actions,
            "episode_id": self._episode_id,
        }
        if self._unmapped_device_ids:
            _payload["unmapped_device_ids"] = self._unmapped_device_ids
        if getattr(finding, "ha_start_ts", None) is not None:
            _payload["post_restart"] = True
            _payload["ha_start_ts"] = finding.ha_start_ts
        _q = verification_question or default_verification_question(
            "device_offline", _payload
        )
        if _q:
            _payload["verification_question"] = _q
            _payload["signature"] = self._session_signature
        if fact_if_yes:
            _payload["fact_if_yes"] = fact_if_yes
        if prediction is not None:
            # Already normalized above; prediction is a valid dict here.
            _payload["prediction"] = prediction
            _payload["prediction_text"] = describe_prediction(prediction)
        subject = f"Pueo: Device offline — {', '.join(device_names[:3])}"
        if len(device_names) > 3:
            subject += f" (+{len(device_names) - 3} more)"
        await self._notifier.send(
            subject=subject,
            body=summary,
            payload=_payload,
        )
        self._mark_card_queued(_payload["notification_id"])
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "WARN",
                "device_availability",
                f"Device offline ({finding.domain}): {summary}",
                {"domain": finding.domain, "outcome": outcome},
            )
        except Exception:  # nosec B110
            pass
        return ToolResult(
            tool_name="finish_device_availability",
            success=True,
            output=summary,
        )
