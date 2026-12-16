"""Pueo web dashboard — queue approval/rejection of pending repair actions."""

import asyncio
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from paths import get_dirs as _get_dirs

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from pydantic import BaseModel, field_validator

from config import (
    AGENT_MAX_WALL_SECONDS,
    DASHBOARD_PORT,
    DB_PATH,
    DEBUG_LEVEL,
    DEVELOPMENT_MODE,
    NOTIFY_WATCH_DIR,
    PUEO_KB_REPO,
)
from utils.core.logging import get_logger, set_log_level
from utils.core.timefmt import time_markup, to_utc_iso
from utils.hitl.card_types import (
    CARD_TYPE_CLOUD_ESCALATION,
    CARD_TYPE_CODE_PROPOSAL,
    CARD_TYPE_COMPANION_SETUP,
    CARD_TYPE_CONFIG_ENTRY_RELOAD,
    CARD_TYPE_DASHBOARD_ENTITY,
    CARD_TYPE_DISK_RECOVERY,
    CARD_TYPE_HA_COMMAND,
    CARD_TYPE_HA_REPAIR,
    CARD_TYPE_HOST_HEALTH,
    CARD_TYPE_INTEGRATION_SETUP,
    CARD_TYPE_NETALERTX_HEAL,
    CARD_TYPE_NETALERTX_MIGRATE,
    CARD_TYPE_NETALERTX_SWITCH,
    CARD_TYPE_OPEN_PR,
    CARD_TYPE_REPAIR,
    CARD_TYPE_RESOURCE_ACTION,
    CARD_TYPE_SENSOR_STATS,
    CARD_TYPE_SPOOK_DIGEST,
    CARD_TYPE_UNREGISTERED_ENTITY,
    CARD_TYPE_SERVICE_CALL,
    CARD_TYPE_AUTOMATION_CREATE,
    CARD_TYPE_UPDATE,
    CARD_TYPE_DEVICE_RECURRING,
    CARD_TYPE_KNOWN_ISSUE_REMINDER,
    CARD_TYPE_NETALERTX_SETUP,
    CARD_TYPE_NETALERTX_UNINSTALL,
    hacs_unloaded_card_key,
)

log = get_logger("dashboard")

app = FastAPI(title="Pueo Dashboard")


@app.middleware("http")
async def _private_network_access(request: Request, call_next):
    # Chrome's Private Network Access (PNA) preflight for iframe navigation from
    # HTTPS/public origins (e.g. Nabu Casa).  Respond to the OPTIONS probe so
    # the sidebar panel can load regardless of how HA is accessed.
    if (
        request.method == "OPTIONS"
        and request.headers.get("access-control-request-private-network") == "true"
    ):
        return Response(
            status_code=200,
            headers={
                "Access-Control-Allow-Origin": request.headers.get("origin", "*"),
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": request.headers.get(
                    "access-control-request-headers", "*"
                ),
                "Access-Control-Allow-Private-Network": "true",
            },
        )
    response = await call_next(request)
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).parent / "static")),
    name="static",
)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["dev_mode"] = DEVELOPMENT_MODE
templates.env.globals["debug_level_enabled"] = DEBUG_LEVEL >= 1


def localtime_filter(value: object, style: str = "datetime") -> Markup:
    """Jinja ``| localtime``: a ``<time>`` the browser renders in the viewer's zone."""
    return Markup(time_markup(value, style))  # nosec B704 - time_markup escapes


templates.env.filters["localtime"] = localtime_filter
templates.env.filters["utc_iso"] = lambda v: to_utc_iso(v) or ""


def humanize_age(seconds: int) -> str:
    """Render an age in the largest units that fit: s, min, h (+min), d (+h)."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        h, m = divmod(s // 60, 60)
        return f"{h} h {m} min" if m else f"{h} h"
    d, h = divmod(s // 3600, 24)
    return f"{d} d {h} h" if h else f"{d} d"


templates.env.filters["humanize_age"] = humanize_age


_debug_level_enabled: int = DEBUG_LEVEL


class DebugModeRequest(BaseModel):
    enabled: bool
    verbose: bool = False
    level: int = -1  # -1 means derive from enabled/verbose for backward compat


class ConfigUpdateRequest(BaseModel):
    key: str
    value: str


_EDITABLE_PARAMS: dict[str, dict] = {
    # ── Autonomy ──────────────────────────────────────────────────────────────
    "autonomy_level": {
        "yaml_section": "agent",
        "yaml_key": "autonomy_level",
        "config_attr": "AUTONOMY_LEVEL",
        "val_type": "int",
        "description": "0 = report only · 1 = suggest + approve all · 2 = auto LOW, approve rest · 3 = auto LOW/MED/HIGH, approve CRITICAL · 4 = auto all when confident",
        "group": "Autonomy",
        "restart_required": False,
        "min_val": 0,
        "max_val": 4,
    },
    "self_healing_enabled": {
        "yaml_section": "agent",
        "yaml_key": "self_healing_enabled",
        "config_attr": "SELF_HEALING_ENABLED",
        "val_type": "bool",
        "description": "Master switch — disabling stops all autonomous repair actions",
        "group": "Autonomy",
        "restart_required": False,
    },
    # ── Monitoring intervals ──────────────────────────────────────────────────
    "resource_poll_interval_seconds": {
        "yaml_section": "agent",
        "yaml_key": "resource_poll_interval_seconds",
        "config_attr": "RESOURCE_POLL_INTERVAL_SECONDS",
        "val_type": "float",
        "description": "How often to check HA disk and memory (seconds; 0 = disabled)",
        "group": "Monitoring intervals",
        "restart_required": False,
        "min_val": 0,
    },
    "update_check_interval_hours": {
        "yaml_section": "agent",
        "yaml_key": "update_check_interval_hours",
        "config_attr": "HA_UPDATE_CHECK_INTERVAL_HOURS",
        "val_type": "float",
        "description": "How often to check for HA updates (hours; 0 = disabled)",
        "group": "Monitoring intervals",
        "restart_required": False,
        "min_val": 0,
    },
    "notification_poll_interval_minutes": {
        "yaml_section": "agent",
        "yaml_key": "notification_poll_interval_minutes",
        "config_attr": "HA_NOTIFICATION_POLL_INTERVAL_MINUTES",
        "val_type": "float",
        "description": "How often to poll HA persistent notifications (minutes; 0 = disabled)",
        "group": "Monitoring intervals",
        "restart_required": False,
        "min_val": 0,
    },
    # ── Thresholds ────────────────────────────────────────────────────────────
    "log_confidence_threshold": {
        "yaml_section": "agent",
        "yaml_key": "log_confidence_threshold",
        "config_attr": "CONFIDENCE_THRESHOLD",
        "val_type": "float",
        "description": "Minimum LLM confidence score to treat a log line as actionable (0.0–1.0)",
        "group": "Thresholds",
        "restart_required": False,
        "min_val": 0.0,
        "max_val": 1.0,
    },
    "ha_disk_warn_gb": {
        "yaml_section": "agent",
        "yaml_key": "ha_disk_warn_gb",
        "config_attr": "HA_DISK_WARN_GB",
        "val_type": "float",
        "description": "HA disk free threshold for WARN alert (GB)",
        "group": "Thresholds",
        "restart_required": False,
        "min_val": 0,
    },
    "ha_disk_critical_gb": {
        "yaml_section": "agent",
        "yaml_key": "ha_disk_critical_gb",
        "config_attr": "HA_DISK_CRITICAL_GB",
        "val_type": "float",
        "description": "HA disk free threshold for CRITICAL alert — backups blocked below this (GB)",
        "group": "Thresholds",
        "restart_required": False,
        "min_val": 0,
    },
    "max_repairs_per_hour": {
        "yaml_section": "agent",
        "yaml_key": "max_repairs_per_hour",
        "config_attr": "MAX_REPAIRS_PER_HOUR",
        "val_type": "int",
        "description": "Maximum repair actions allowed per rolling hour",
        "group": "Thresholds",
        "restart_required": False,
        "min_val": 1,
    },
    # ── Host ──────────────────────────────────────────────────────────────────
    "prevent_idle_sleep": {
        "yaml_section": "agent",
        "yaml_key": "prevent_idle_sleep",
        "config_attr": "PREVENT_IDLE_SLEEP",
        "val_type": "bool",
        "description": "Hold a caffeinate -i assertion so macOS never idle-sleeps while Pueo runs (macOS only; no-op on Docker/Linux)",
        "group": "Host",
        "restart_required": False,
    },
    # ── Dashboard ─────────────────────────────────────────────────────────────
    "timeline_page_size": {
        "yaml_section": "agent",
        "yaml_key": "timeline_page_size",
        "config_attr": "TIMELINE_PAGE_SIZE",
        "val_type": "int",
        "description": "Number of events shown per page on the Timeline tab",
        "group": "Dashboard",
        "restart_required": False,
        "min_val": 1,
    },
    # ── Notifications ─────────────────────────────────────────────────────────
    "notifier": {
        "yaml_section": "agent",
        "yaml_key": "notifier",
        "config_attr": "NOTIFIER",
        "val_type": "str",
        "description": "Approval notification delivery method",
        "group": "Notifications",
        "restart_required": False,
        "options": ["file", "ntfy", "webhook"],
    },
    "notify_url": {
        "yaml_section": "agent",
        "yaml_key": "notify_url",
        "config_attr": "NOTIFY_URL",
        "val_type": "str",
        "description": "ntfy topic URL or webhook endpoint (leave blank for file notifier)",
        "group": "Notifications",
        "restart_required": False,
    },
    # ── Model Selection ───────────────────────────────────────────────────────
    "ollama_model": {
        "yaml_section": "ollama",
        "yaml_key": "model",
        "config_attr": "OLLAMA_MODEL",
        "val_type": "str",
        "description": "Active Ollama model name for local inference",
        "group": "Model Selection",
        "restart_required": False,
    },
    "ollama_model_auto": {
        "yaml_section": "ollama",
        "yaml_key": "model_auto",
        "config_attr": "OLLAMA_MODEL_AUTO",
        "val_type": "bool",
        "description": "Auto-select the best model for this hardware at startup",
        "group": "Model Selection",
        "restart_required": False,
    },
    # ── LLM Provider (restart required) ──────────────────────────────────────
    "llm_provider": {
        "yaml_section": "llm",
        "yaml_key": "provider",
        "config_attr": "LLM_PROVIDER",
        "val_type": "str",
        "description": "local = Ollama only (no WAN) · cloud = Anthropic API · both = Ollama for autonomous cycles + Claude available for approved escalation",
        "group": "LLM Provider",
        "restart_required": True,
        "options": ["local", "cloud", "both"],
    },
    "cloud_model": {
        "yaml_section": "cloud",
        "yaml_key": "model",
        "config_attr": "CLOUD_MODEL",
        "val_type": "str",
        "description": "Claude model used in cloud/both modes",
        "group": "LLM Provider",
        "restart_required": True,
    },
    "cloud_max_cost_per_incident_usd": {
        "yaml_section": "cloud",
        "yaml_key": "max_cost_per_incident_usd",
        "config_attr": "CLOUD_MAX_COST_PER_INCIDENT_USD",
        "val_type": "float",
        "description": "Hard per-incident spend cap in USD (cloud/both modes only)",
        "group": "LLM Provider",
        "restart_required": False,
        "min_val": 0.0,
        "max_val": 50.0,
    },
    "cloud_max_daily_spend_usd": {
        "yaml_section": "cloud",
        "yaml_key": "max_daily_spend_usd",
        "config_attr": "CLOUD_MAX_DAILY_SPEND_USD",
        "val_type": "float",
        "description": "Rolling 24-hour spend cap in USD (cloud/both modes only)",
        "group": "LLM Provider",
        "restart_required": False,
        "min_val": 0.0,
        "max_val": 500.0,
    },
    # ── HA Connection (restart required) ──────────────────────────────────────
    "ha_host": {
        "yaml_section": "home_assistant",
        "yaml_key": "host",
        "config_attr": "HA_HOST",
        "val_type": "str",
        "description": "Home Assistant hostname or IP address",
        "group": "HA Connection",
        "restart_required": True,
    },
    "ha_user": {
        "yaml_section": "home_assistant",
        "yaml_key": "user",
        "config_attr": "HA_USER",
        "val_type": "str",
        "description": "SSH user on the HA host",
        "group": "HA Connection",
        "restart_required": True,
    },
    "ha_api_port": {
        "yaml_section": "home_assistant",
        "yaml_key": "api_port",
        "config_attr": "HA_API_PORT",
        "val_type": "int",
        "description": "HA REST API port",
        "group": "HA Connection",
        "restart_required": True,
        "min_val": 1,
        "max_val": 65535,
    },
    # ── Developer ─────────────────────────────────────────────────────────────
    "development_mode": {
        "yaml_section": "agent",
        "yaml_key": "development_mode",
        "config_attr": "DEVELOPMENT_MODE",
        "val_type": "bool",
        "description": "Expose developer surfaces: Episodes tab, Runbooks tab, Debug button in Chat",
        "group": "Developer",
        "restart_required": True,
    },
    "debug_level": {
        "yaml_section": "agent",
        "yaml_key": "debug_level",
        "config_attr": "DEBUG_LEVEL",
        "val_type": "int",
        "description": "Debug level: 0=off, 1=debug (per-step logs), 2=verbose (full payloads), 3=ultra (RAG chunks). Toggled at runtime via /api/debug-mode — no restart required.",
        "group": "Developer",
        "restart_required": False,
        "min_val": 0,
        "max_val": 3,
    },
}


class HITLRequest(BaseModel):
    notification_id: str
    subject: str
    body: str
    payload: dict[str, Any]
    sent_at: int
    status: str
    elapsed_seconds: int
    in_progress: bool = False
    fix_error: str = ""
    fix_error_at: int = 0

    @field_validator("status")
    @classmethod
    def _status_must_be_known(cls, v: str) -> str:
        if v not in {"PENDING", "APPROVED", "REJECTED", "DEFERRED", "RESOLVED"}:
            raise ValueError(f"unknown status: {v}")
        return v


def _status(nid: str, watch_dir: Path) -> str:
    if (watch_dir / f"{nid}.approved").exists():
        return "APPROVED"
    if (watch_dir / f"{nid}.deferred").exists():
        return "DEFERRED"
    if (watch_dir / f"{nid}.rejected").exists():
        return "REJECTED"
    if (watch_dir / f"{nid}.resolved").exists():
        return "RESOLVED"
    return "PENDING"


def _count_pending_notification_cards(watch_dir: Path) -> int:
    count = 0
    for json_file in watch_dir.glob("*.json"):
        try:
            data = json.loads(json_file.read_text())
            nid = data.get("notification_id", json_file.stem)
            if (
                data.get("payload", {}).get("is_notification_card")
                and _status(nid, watch_dir) == "PENDING"
            ):
                count += 1
        except Exception:  # nosec B110
            pass
    return count


def _load_all_cards(watch_dir: Path) -> list[HITLRequest]:
    """Load every card JSON in watch_dir, regardless of status."""
    requests: list[HITLRequest] = []
    now = int(time.time())
    for json_file in watch_dir.glob("*.json"):
        try:
            data = json.loads(json_file.read_text())
            nid = data.get("notification_id", json_file.stem)
            sent_at = int(data.get("sent_at", now))
            status = _status(nid, watch_dir)
            requests.append(
                HITLRequest(
                    notification_id=nid,
                    subject=str(data.get("subject", "")),
                    body=str(data.get("body", "")),
                    payload=data.get("payload", {}),
                    sent_at=sent_at,
                    status=status,
                    elapsed_seconds=now - sent_at,
                    in_progress=(watch_dir / f"{nid}.in_progress").exists(),
                    fix_error=str(data.get("fix_error", "")),
                    fix_error_at=int(data.get("fix_error_at", 0)),
                )
            )
        except Exception:  # nosec B112 — intentionally skip malformed JSON
            continue
    return requests


def _load_requests(watch_dir: Path) -> list[HITLRequest]:
    requests = _load_all_cards(watch_dir)
    pending = sorted(
        [
            r
            for r in requests
            if r.status == "PENDING" and not r.payload.get("is_notification_card")
        ],
        key=lambda r: r.sent_at,
    )
    return [r for r in pending if _refresh_digest(r, watch_dir)]


def _refresh_digest(r: HITLRequest, watch_dir: Path) -> bool:
    """Drop digest rows whose card was answered; hide a digest with none left."""
    if r.payload.get("card_type") != "verification_digest":
        return True
    orig_count = len(r.payload.get("items", []))
    items = []
    for i in r.payload.get("items", []):
        if not isinstance(i, dict):
            continue
        nid = str(i.get("nid", ""))
        if not nid.replace("-", "").isalnum():
            continue
        card = watch_dir / f"{nid}.json"
        if not card.exists() or _status(nid, watch_dir) != "PENDING":
            continue
        try:
            answered = (
                json.loads(card.read_text()).get("payload", {}).get("user_verdict")
            )
        except Exception:  # nosec B112
            continue
        if not answered:
            items.append(i)
    r.payload["items"] = items
    n = len(items)
    if n != orig_count:
        r.subject = (
            f"Pueo: {n} question{'s' if n != 1 else ''} to confirm"
            f" ({orig_count} when sent)"
        )
    return bool(items)


def _load_last_backup() -> dict:
    """Return the most recent backup_registry row as a display dict, or empty defaults."""
    try:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT backup_slug, timestamp, location FROM backup_registry"
                " WHERE deleted_from_ha_at IS NULL"
                " ORDER BY timestamp DESC LIMIT 1"
            ).fetchone()
    except Exception:
        row = None
    if not row:
        return {"slug": None, "age": "never", "location": None}
    slug, ts, location = row
    now = time.time()
    age_secs = now - (ts or now)
    age_days = age_secs / 86400
    if age_days >= 1:
        age = f"{age_days:.0f}d ago"
    elif age_secs >= 3600:
        age = f"{age_secs / 3600:.0f}h ago"
    else:
        age = f"{age_secs / 60:.0f}m ago"
    return {"slug": slug, "age": age, "location": location}


def _get_kb_health(sv: Any) -> dict:
    """Return knowledge base health info for the overview dashboard.

    Returns a dict with:
      - status: "offline" | "empty" | "ok"
      - doc_count: int  (strategies collection count, -1 if unknown)
      - store_available: bool
    """
    store = None
    if (
        sv is not None
        and hasattr(sv, "_tool_executor")
        and sv._tool_executor is not None
    ):
        store = getattr(sv._tool_executor, "_knowledge_store", None)
    if store is None:
        return {"status": "offline", "doc_count": -1, "store_available": False}
    try:
        count = store.collection_count("strategies")
        status = "empty" if count == 0 else "ok"
        return {"status": status, "doc_count": count, "store_available": True}
    except Exception:
        return {"status": "offline", "doc_count": -1, "store_available": False}


@app.get("/api/kb-health")
async def kb_health_api() -> JSONResponse:
    """Return knowledge base health for dynamic UI updates."""
    from utils.agent.supervisor import get_supervisor_instance

    sv = get_supervisor_instance()
    health = await asyncio.to_thread(_get_kb_health, sv)
    return JSONResponse(health)


def _hitl_write(fn: Any, *args: Any) -> None:
    """Run a hitl_tracker write function with a fresh SQLite connection (sync; use to_thread)."""
    with sqlite3.connect(DB_PATH) as conn:
        fn(conn, *args)


def _resolve_card_outcome(
    episode_id: str,
    verification: str,
    correction: str = "",
    by: str = "user",
) -> None:
    """Resolve the session outcome for a card action (sync; call via asyncio.to_thread)."""
    if not episode_id:
        return
    from agents.ha_agent_advanced import resolve_session_outcome_by_episode_id

    resolve_session_outcome_by_episode_id(
        episode_id,
        verification,
        by,
        correction or None,
        _get_strategy_store(),
    )


async def _trigger_post_verify_distillation(
    episode_id: str,
    verification: str,
    correction: str = "",
) -> None:
    """Enqueue a distillation WorkItem after a card action resolves a session outcome."""
    if not episode_id:
        return
    from utils.agent.supervisor import get_supervisor_instance
    from utils.knowledge.runbook_distiller import (
        enqueue_distillation_after_verification,
    )
    import config as _cfg

    sv = get_supervisor_instance()
    if sv is None:
        return
    ks = getattr(getattr(sv, "_tool_executor", None), "_knowledge_store", None)
    if ks is None:
        return
    await enqueue_distillation_after_verification(
        episode_id=episode_id,
        verification=verification,
        correction=correction or None,
        db_path=_cfg.DB_PATH,
        knowledge_store=ks,
        model=_cfg.OLLAMA_MODEL,
    )


def _write_user_verified_fact(
    nid: str,
    episode_id: str,
    fact: str,
    signature: str,
    db_path: str = "",
) -> None:
    """Write a user-verified fact to agent_memory. Synchronous — call via asyncio.to_thread."""
    import hashlib as _hashlib

    norm = " ".join(fact.lower().split())
    key = "fact_" + _hashlib.sha256(f"{signature}|{norm}".encode()).hexdigest()[:12]
    source = f"user:{nid}"
    now = time.time()
    _db = db_path or DB_PATH
    try:
        with sqlite3.connect(_db) as conn:
            conn.execute(
                "DELETE FROM agent_memory WHERE key = ? AND signature = ?",
                (key, signature),
            )
            conn.execute(
                "INSERT INTO agent_memory (key, content, source, ts, signature)"
                " VALUES (?, ?, ?, ?, ?)",
                (key, fact[:200], source, now, signature),
            )
            conn.commit()
        log.info(
            "user_verified_fact_written",
            nid=nid,
            episode_id=episode_id,
            key=key,
        )
    except Exception as exc:  # nosec B110
        log.warning("user_verified_fact_write_failed", nid=nid, error=str(exc))


async def _verify_card_execution(payload: dict, verification: str = "success") -> None:
    """System verifier: resolve the card's session from the executor's result (ADR 046).

    Used by card executors whose action has no other system verifier. Approving a
    card verifies nothing; the action completing (or an update failing to install)
    does.
    """
    episode_id = payload.get("episode_id", "")
    if not episode_id:
        return
    try:
        await asyncio.to_thread(
            _resolve_card_outcome, episode_id, verification, "", "system"
        )
        await _trigger_post_verify_distillation(episode_id, verification)
    except Exception as exc:  # nosec B110
        log.warning(
            "card_execution_verify_failed", episode_id=episode_id, error=str(exc)
        )


@app.get("/", response_class=HTMLResponse)
async def overview(request: Request) -> HTMLResponse:
    from utils.disk.resource import get_resource_status
    from utils.disk.host_health import get_host_health
    from utils.disk.memory_usage import get_memory_breakdown
    from utils.agent.supervisor import get_supervisor_instance
    from utils.core.timeline import load_timeline_events

    watch_dir = Path(NOTIFY_WATCH_DIR)
    watch_dir.mkdir(parents=True, exist_ok=True)
    pending_requests, notification_count = await asyncio.gather(
        asyncio.to_thread(_load_requests, watch_dir),
        asyncio.to_thread(_count_pending_notification_cards, watch_dir),
    )
    pending_count = len(pending_requests)
    sv = get_supervisor_instance()
    loop_statuses = sv.get_statuses() if sv else []
    resource = get_resource_status()
    host_health = get_host_health()
    mem_breakdown = get_memory_breakdown()
    import config as _cfg

    _LLM_LOCATION_LABELS = {
        "local": "local (Ollama)",
        "cloud": "cloud (Anthropic)",
        "both": "both local and cloud",
    }
    llm_location_label = _LLM_LOCATION_LABELS.get(_cfg.LLM_PROVIDER, _cfg.LLM_PROVIDER)

    last_backup, recent_events = await asyncio.gather(
        asyncio.to_thread(_load_last_backup),
        asyncio.to_thread(load_timeline_events, 10),
    )
    kb_health = await asyncio.to_thread(_get_kb_health, sv)
    return templates.TemplateResponse(
        request,
        "overview.html",
        {
            "loop_statuses": loop_statuses,
            "resource": resource,
            "host_health": host_health,
            "mem_breakdown": mem_breakdown,
            "pending_count": pending_count,
            "notification_count": notification_count,
            "last_backup": last_backup,
            "recent_events": recent_events,
            "llm_location_label": llm_location_label,
            "kb_health": kb_health,
            "netalertx_enabled": _cfg.NETALERTX_ENABLED,
        },
    )


@app.get("/queue", response_class=HTMLResponse)
async def queue(request: Request, order_error: str = "") -> HTMLResponse:
    watch_dir = Path(NOTIFY_WATCH_DIR)
    watch_dir.mkdir(parents=True, exist_ok=True)
    hitl_requests = await asyncio.to_thread(_load_requests, watch_dir)
    return templates.TemplateResponse(
        request,
        "index.html",
        {"requests": hitl_requests, "order_error": order_error},
    )


@app.get("/ha-status")
async def ha_status_check() -> JSONResponse:  # pragma: no cover
    """Probe the HA REST API and return reachability + version."""
    import config as _cfg
    import httpx

    url = f"http://{_cfg.HA_HOST}:{_cfg.HA_API_PORT}/api/config"
    headers = {"Authorization": f"Bearer {_cfg.HA_API_TOKEN}"}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code == 200:
            version = resp.json().get("version")
            return JSONResponse(
                {"reachable": True, "auth_error": False, "version": version}
            )
        if resp.status_code in (401, 403):
            return JSONResponse(
                {"reachable": True, "auth_error": True, "version": None}
            )
        return JSONResponse({"reachable": False, "auth_error": False, "version": None})
    except Exception:
        return JSONResponse({"reachable": False, "auth_error": False, "version": None})


@app.get("/api/pueo-status")
async def pueo_status() -> JSONResponse:
    """Return a simple activity summary for the navbar status pill."""
    from utils.agent.supervisor import (
        get_active_agent_count,
        get_active_chat_count,
        get_active_repair_loop,
        get_active_triage_count,
        get_rag_refreshing,
        get_supervisor_instance,
    )

    sv = get_supervisor_instance()
    if not sv:
        return JSONResponse({"activity": "starting", "detail": "Supervisor not ready"})
    statuses = sv.get_statuses()
    error_loops = [s.name for s in statuses if s.status == "error"]
    if error_loops:
        return JSONResponse(
            {"activity": "error", "detail": f"Loop error: {', '.join(error_loops)}"}
        )
    if any(s.status == "starting" for s in statuses):
        return JSONResponse({"activity": "starting", "detail": "Loops starting"})
    if get_active_repair_loop() is not None:
        return JSONResponse({"activity": "ha_repair", "detail": "Repair in progress"})
    if get_active_agent_count() > 0:
        return JSONResponse(
            {"activity": "ha_repair", "detail": "Agent loop in progress"}
        )
    if get_active_triage_count() > 0:
        return JSONResponse({"activity": "triage", "detail": "Log triage in progress"})
    if any(Path(NOTIFY_WATCH_DIR).glob("*.in_progress")):
        return JSONResponse(
            {"activity": "executing", "detail": "Running approved action"}
        )
    if get_active_chat_count() > 0:
        return JSONResponse({"activity": "chat", "detail": "Chat in progress"})
    if get_rag_refreshing():
        return JSONResponse(
            {"activity": "refreshing", "detail": "Refreshing knowledge base"}
        )
    from utils.knowledge.knowledge_store import get_kb_needs_refresh

    if get_kb_needs_refresh():
        return JSONResponse(
            {
                "activity": "monitoring",
                "detail": "All loops healthy",
                "kb_needs_refresh": True,
            }
        )
    return JSONResponse({"activity": "monitoring", "detail": "All loops healthy"})


@app.get("/api/pueo-queue")
async def pueo_queue_status() -> JSONResponse:
    """Return the current work-queue snapshot (pending + running) for the dashboard."""
    from utils.agent.work_queue import get_work_queue_or_none

    wq = get_work_queue_or_none()
    if wq is None:
        return JSONResponse({"pending": [], "pending_count": 0, "running": None})
    return JSONResponse(
        {
            "pending": wq.snapshot(),
            "pending_count": len(wq._pending),
            "running": wq.running_snapshot(),
        }
    )


@app.get("/api/ollama-status")
async def ollama_status_api() -> JSONResponse:
    """Return cached Ollama status (loaded models + active calls) for the navbar pill."""
    from utils.agent.supervisor import get_active_llm_calls, get_ollama_status_cache

    cached = get_ollama_status_cache()
    cached["active_calls"] = get_active_llm_calls()
    return JSONResponse(cached)


@app.get("/events")
async def sse_events() -> StreamingResponse:
    """Server-Sent Events stream — pushes loop_status and resource events to the browser."""
    from utils.agent.supervisor import subscribe, unsubscribe

    async def event_stream():
        q = subscribe()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=30)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            unsubscribe(q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _execute_queued_update(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Run the update pipeline for an approved update card."""
    import config as _config
    from agents.ha_update_manager import execute_update
    from utils.agent.autonomy import AutonomyGate
    from utils.ha.ha_rest_client import HARestClient, UpdateStatus
    from utils.hitl.notify import get_notifier
    from utils.ha.ssh_client import AsyncSSHClient
    from utils.ha.ha_ws_client import HAWebSocketClient

    try:
        payload = data.get("payload", {})
        component = payload.get("component", "")
        latest_version = payload.get("latest_version", "")
        update = UpdateStatus(
            component=component,
            entity_id=payload.get("entity_id") or f"update.{component}",
            installed_version=payload.get("installed_version", ""),
            latest_version=latest_version,
            update_available=True,
            release_url=payload.get("release_url"),
            release_summary=payload.get("release_summary"),
            in_progress=False,
        )
        ssh = AsyncSSHClient()
        gate = AutonomyGate(_config.AUTONOMY_LEVEL)
        notifier = get_notifier(
            _config.NOTIFIER, _config.NOTIFY_URL, _config.NOTIFY_WATCH_DIR
        )
        ha_rest = HARestClient(
            _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
        )
        ws = HAWebSocketClient(
            _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
        )
        result = await execute_update(
            update, ssh, notifier, gate, ha_rest_client=ha_rest, ws_client=ws
        )
        # Verify only when the result is conclusive:
        #   installed → success, regression → failure.
        # Install-mechanism failures (service_error, precondition, install_timeout)
        # are not evidence the analysis was wrong; skip verification for those.
        if result.stage == "installed":
            await _verify_card_execution(payload, "success")
        elif result.stage == "regression":
            await _verify_card_execution(payload, "failure")
        # else: skip verification

        if result.success:
            data["fix_applied"] = True
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.approved").touch()
            try:
                from utils.core.timeline import write_timeline_event

                await asyncio.to_thread(
                    write_timeline_event,
                    "INFO",
                    "update_executor",
                    f"Update executed: {component} → {latest_version}",
                    {"component": component, "latest_version": latest_version},
                )
            except Exception:  # nosec B110  # pragma: no cover
                pass
        elif result.stage in ("service_error", "precondition"):
            # Retryable: leave the card PENDING so the user can approve again once
            # the HA-side condition is resolved. Do not write .rejected.
            _err_msg = result.error or (
                f"Update of {component} to {latest_version} could not proceed"
            )
            data["fix_error"] = _err_msg
            data["fix_error_at"] = int(time.time())
            json_path.write_text(json.dumps(data, indent=2))
            try:
                from utils.core.timeline import write_timeline_event

                await asyncio.to_thread(
                    write_timeline_event,
                    "WARNING",
                    "update_executor",
                    f"Update blocked ({result.stage}): {component} — {_err_msg[:120]}",
                    {
                        "component": component,
                        "latest_version": latest_version,
                        "stage": result.stage,
                    },
                )
            except Exception:  # nosec B110  # pragma: no cover
                pass
        else:
            # install_timeout or regression: not retryable; mark as rejected.
            _err_msg = result.error or (
                f"Update of {component} to {latest_version} did not complete successfully"
            )
            data["fix_error"] = _err_msg
            data["fix_error_at"] = int(time.time())
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.rejected").touch()
            try:
                from utils.core.timeline import write_timeline_event

                await asyncio.to_thread(
                    write_timeline_event,
                    "ERROR",
                    "update_executor",
                    f"Update failed ({result.stage}): {component} → {latest_version}",
                    {
                        "component": component,
                        "latest_version": latest_version,
                        "stage": result.stage,
                    },
                )
            except Exception:  # nosec B110  # pragma: no cover
                pass
    except Exception as exc:
        data["fix_error"] = str(exc)
        data["fix_error_at"] = int(time.time())
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "ERROR",
                "update_executor",
                f"Update error: {component} — {exc}",
                {"component": component},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _post_reboot_repair_scan(settle_seconds: int = 20) -> None:
    """After a reboot succeeds, wake the repair_poll loop early to catch new issues."""
    await asyncio.sleep(settle_seconds)
    try:
        from utils.agent.supervisor import get_supervisor_instance

        sv = get_supervisor_instance()
        if sv is not None:
            sv.wake("repair_poll")
            log.info("post_reboot_repair_scan_triggered")
    except (
        Exception
    ) as exc:  # nosec B110 — best-effort; the scheduled poll is the fallback
        log.warning("post_reboot_repair_scan_failed", error=str(exc))


async def _execute_queued_ha_repair(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Handle an approved HA repair card — reboot or dismiss."""
    import config as _config
    from utils.ha.ha_rest_client import HARestClient
    from utils.hitl.notify import get_notifier
    from utils.ha.ssh_client import AsyncSSHClient

    try:
        payload = data.get("payload", {})
        action = payload.get("action", "dismiss")
        domain = payload.get("domain", "")
        issue_id = payload.get("issue_id", "")
        issue_key = payload.get("issue_key", f"{domain}/{issue_id}")

        if action == "reboot":
            from agents.ha_update_manager import execute_ha_reboot

            ssh = AsyncSSHClient()
            notifier = get_notifier(
                _config.NOTIFIER, _config.NOTIFY_URL, _config.NOTIFY_WATCH_DIR
            )
            success = await execute_ha_reboot(ssh, notifier)
            if success:
                from agents.ha_agent_advanced import mark_repair_resolved

                mark_repair_resolved(issue_key)
                data["fix_applied"] = True
                json_path.write_text(json.dumps(data, indent=2))
                (watch_dir / f"{nid}.approved").touch()
                # Wake the repair poller immediately so new post-reboot issues surface fast.
                asyncio.create_task(_post_reboot_repair_scan(settle_seconds=20))
            else:
                data["fix_error"] = "HA did not come back online after reboot"
                json_path.write_text(json.dumps(data, indent=2))
                (watch_dir / f"{nid}.rejected").touch()
        elif action == "restart":
            from agents.ha_update_manager import _poll_ha_api_ready

            ssh = AsyncSSHClient()
            await ssh.run("ha core restart")
            online = await _poll_ha_api_ready(
                _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
            )
            if online:
                from agents.ha_agent_advanced import mark_repair_resolved

                mark_repair_resolved(issue_key)
                data["fix_applied"] = True
                json_path.write_text(json.dumps(data, indent=2))
                (watch_dir / f"{nid}.approved").touch()
                asyncio.create_task(_post_reboot_repair_scan(settle_seconds=10))
            else:
                data["fix_error"] = "HA did not come back online after Core restart"
                json_path.write_text(json.dumps(data, indent=2))
                (watch_dir / f"{nid}.rejected").touch()
        else:
            from utils.ha.ha_ws_client import HAWebSocketClient

            ws = HAWebSocketClient(
                _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
            )
            await ws.ignore_repair_issue(domain, issue_id, ignore=True)
            from agents.ha_agent_advanced import mark_repair_resolved

            mark_repair_resolved(issue_key)
            data["fix_applied"] = True
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.approved").touch()
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_netalertx_heal(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Acknowledge a NetAlertX heal outcome card and verify the session for distillation.

    The heal AgentLoop already ran before this card was sent. Approving the card
    records the session outcome so distillation can fire for successful heals.
    """
    (watch_dir / f"{nid}.in_progress").touch()
    try:
        payload = data.get("payload", {})
        outcome = payload.get("outcome", "")
        heal_action = payload.get("heal_action", outcome)
        data["fix_applied"] = True
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()
        await _verify_card_execution(
            payload, "success" if outcome == "success" else "failure"
        )
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "netalertx_heal",
                f"NetAlertX heal acknowledged: {heal_action} — {outcome}",
                {"heal_action": heal_action, "outcome": outcome},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_resource_action(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Run a resource management action for an approved card."""
    import sqlite3 as _sqlite3

    import config as _config
    from agents.ha_agent_advanced import (
        enforce_ha_retention,
        offload_backup_to_local,
        purge_local_backups,
    )
    from utils.disk.resource import get_resource_status
    from utils.ha.ssh_client import AsyncSSHClient

    (watch_dir / f"{nid}.in_progress").touch()
    try:
        payload = data.get("payload", {})
        action = payload.get("action", "")
        ssh = AsyncSSHClient(_config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH)
        _rs = get_resource_status()
        _force_critical = _rs is not None and _rs.disk_critical

        if action == "offload_backups":

            def _fetch_pending_backups() -> list:
                with _sqlite3.connect(DB_PATH) as conn:
                    return conn.execute(
                        "SELECT backup_slug FROM backup_registry"
                        " WHERE location != 'both' AND deleted_from_ha_at IS NULL"
                    ).fetchall()

            rows = await asyncio.to_thread(_fetch_pending_backups)
            fail_count = 0
            for (slug,) in rows:
                ok = await offload_backup_to_local(slug, ssh_client=ssh)
                if not ok:
                    fail_count += 1
            if fail_count:
                try:
                    from utils.core.timeline import write_timeline_event

                    await asyncio.to_thread(
                        write_timeline_event,
                        "WARN",
                        "resource_action",
                        f"offload_backups: {fail_count}/{len(rows)} SFTP transfer(s) failed",
                        {"fail_count": fail_count, "total": len(rows)},
                    )
                except Exception:  # nosec B110
                    pass
            await enforce_ha_retention(ssh_client=ssh, force_critical=_force_critical)
            purge_local_backups()
        elif action == "enforce_retention":
            await enforce_ha_retention(ssh_client=ssh, force_critical=_force_critical)
            purge_local_backups()
        else:
            raise ValueError(f"Unknown resource action: {action!r}")

        data["fix_applied"] = True
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "resource_action",
                f"Resource action executed: {action}",
                {"action": action},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "ERROR",
                "resource_action",
                f"Resource action failed: {action} — {exc}",
                {"action": action},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_disk_recovery(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Run all approved disk recovery options from a disk_recovery card."""
    import config as _config
    from agents.ha_agent_advanced import (
        enforce_ha_retention,
        offload_backup_to_local,
        purge_local_backups,
    )
    from utils.disk.disk_recovery import (
        audit_supervisor_tmp,
        purge_recorder,
    )
    from utils.disk.resource import get_resource_status
    from utils.ha.ssh_client import AsyncSSHClient

    (watch_dir / f"{nid}.in_progress").touch()
    actions_run: list[str] = []
    try:
        ssh = AsyncSSHClient(_config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH)
        rest_client = None
        if _config.HA_API_TOKEN:
            from utils.ha.ha_rest_client import HARestClient

            rest_client = HARestClient(
                _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
            )

        payload = data.get("payload", {})
        hitl_opts = payload.get("ranked_hitl_options", [])
        action_keys = {opt["action_key"] for opt in hitl_opts}

        if "repack_recorder" in action_keys and rest_client is not None:
            act = await purge_recorder(
                rest_client,
                keep_days=_config.DISK_RECOVERY_RECORDER_KEEP_DAYS,
                repack=True,
            )
            actions_run.append(f"repack_recorder: {act.message}")

        if "aggressive_purge_7d" in action_keys and rest_client is not None:
            act = await purge_recorder(rest_client, keep_days=7, repack=False)
            actions_run.append(f"aggressive_purge_7d: {act.message}")

        if "clean_tmp" in action_keys:
            items = await audit_supervisor_tmp(ssh)
            if items:
                await ssh.run("rm -rf /mnt/data/supervisor/tmp/*", check=False)
                total_bytes = sum(i.size_bytes_approx for i in items)
                actions_run.append(
                    f"clean_tmp: removed {len(items)} item(s) (~{total_bytes // (1024*1024)} MB)"
                )
            else:
                actions_run.append("clean_tmp: directory empty")

        if "offload_backups" in action_keys:
            import sqlite3 as _sqlite3

            def _fetch_pending_backups_dr() -> list:
                with _sqlite3.connect(DB_PATH) as conn:
                    return conn.execute(
                        "SELECT backup_slug FROM backup_registry"
                        " WHERE location != 'both' AND deleted_from_ha_at IS NULL"
                    ).fetchall()

            rows = await asyncio.to_thread(_fetch_pending_backups_dr)
            for (slug,) in rows:
                await offload_backup_to_local(slug, ssh_client=ssh)
            _rs = get_resource_status()
            purged = await enforce_ha_retention(
                ssh_client=ssh,
                force_critical=_rs is not None and _rs.disk_critical,
            )
            purge_local_backups()
            actions_run.append(
                f"offload_backups: offloaded {len(rows)} backup(s), deleted {purged} from HA"
            )

        if "cleanup_orphaned_addon_dirs" in action_keys:
            orphan_opt = next(
                (
                    o
                    for o in hitl_opts
                    if o.get("action_key") == "cleanup_orphaned_addon_dirs"
                ),
                None,
            )
            orphaned_slugs = (orphan_opt or {}).get("orphaned_slugs", [])
            deleted_paths: list = []
            for entry in orphaned_slugs:
                for path in entry.get("paths", []):
                    await ssh.run(f"rm -rf {path}", check=False)
                    deleted_paths.append(path)
            actions_run.append(
                f"cleanup_orphaned_addon_dirs: removed {len(deleted_paths)} path(s)"
            )
            try:
                from utils.core.timeline import write_timeline_event as _write_ev

                await asyncio.to_thread(
                    _write_ev,
                    "INFO",
                    "disk_recovery",
                    f"Orphaned add-on dirs removed: {', '.join(deleted_paths)}",
                    {"deleted_paths": deleted_paths},
                )
            except Exception:  # nosec B110  # pragma: no cover
                pass

        data["fix_applied"] = True
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "disk_recovery",
                f"Disk recovery executed: {len(actions_run)} action(s)",
                {"actions": actions_run},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_config_entry_reload(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Reload a HA config entry via the REST API."""
    import config as _config

    payload = data.get("payload", {})
    entry_id = payload.get("entry_id", "")
    domain_or_entry_id = payload.get("domain_or_entry_id", entry_id)

    (watch_dir / f"{nid}.in_progress").touch()
    try:
        if not _config.HA_API_TOKEN:
            raise RuntimeError("HA_API_TOKEN not configured")
        from utils.ha.ha_rest_client import HARestClient

        rest = HARestClient(_config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN)
        await rest.reload_config_entry(entry_id)
        data["fix_applied"] = True
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()
        await _verify_card_execution(payload)
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "config_entry_reload",
                f"Config entry reloaded: {domain_or_entry_id} ({entry_id})",
                {"entry_id": entry_id, "domain_or_entry_id": domain_or_entry_id},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_companion_setup(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Run the companion provisioning chain for an approved setup card."""
    import config as _config
    from utils.ha.companion_setup import run_companion_setup
    from utils.ha.ha_rest_client import HARestClient
    from utils.ha.ha_ws_client import HAWebSocketClient
    from utils.ha.ssh_client import AsyncSSHClient

    (watch_dir / f"{nid}.in_progress").touch()
    try:
        payload = data.get("payload", {})
        domain = payload.get("domain", "")
        agent_id = payload.get("agent_id") or None

        from utils.hitl.notify import get_notifier

        ssh = AsyncSSHClient(_config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH)
        rest = HARestClient(_config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN)
        ws = HAWebSocketClient(
            _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
        )
        notifier = get_notifier(
            _config.NOTIFIER, _config.NOTIFY_URL, _config.NOTIFY_WATCH_DIR
        )

        result = await run_companion_setup(
            domain,
            choice=agent_id,
            rest=rest,
            ws=ws,
            ssh=ssh,
            notifier=notifier,
        )

        if result.success:
            data["fix_applied"] = True
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.approved").touch()
            try:
                from utils.core.timeline import write_timeline_event

                await asyncio.to_thread(
                    write_timeline_event,
                    "INFO",
                    "companion_setup",
                    f"Companion {domain} provisioned",
                    {"domain": domain, "steps": [s.name for s in result.steps_done]},
                )
            except Exception:  # nosec B110  # pragma: no cover
                pass
        else:
            data["fix_error"] = result.error or "companion setup failed"
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.rejected").touch()
            try:
                from utils.core.timeline import write_timeline_event

                await asyncio.to_thread(
                    write_timeline_event,
                    "ERROR",
                    "companion_setup",
                    f"Companion {domain} setup failed: {result.error}",
                    {"domain": domain},
                )
            except Exception:  # nosec B110  # pragma: no cover
                pass
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "ERROR",
                "companion_setup",
                f"Companion setup error for {data.get('payload', {}).get('domain', '')}: {exc}",
                {},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_integration_setup(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Run the integration setup chain for an approved CARD_TYPE_INTEGRATION_SETUP card.

    Order: preconditions (no backup) → backup → action → settle → verify.
    Actions: add (drive_config_flow), enable (WS disable with disabled_by=null),
    re_add (delete existing entry + drive_config_flow).
    """
    import config as _config
    from agents.ha_agent_sandbox_engine import execute_remote_backup, record_backup_slug
    from utils.ha.config_flow_driver import drive_config_flow
    from utils.ha.ha_rest_client import HARestClient
    from utils.ha.ha_ws_client import HAWebSocketClient
    from utils.ha.ssh_client import AsyncSSHClient

    (watch_dir / f"{nid}.in_progress").touch()
    payload = data.get("payload", {})
    domain = payload.get("domain", "")
    entry_action = payload.get("entry_action", "add")
    entry_id = payload.get("entry_id", "")
    steps_list: list[dict] = payload.get("steps", [])
    options: dict = payload.get("options") or {}

    try:
        # Preconditions — must run before the backup
        if entry_action in ("enable", "re_add") and not entry_id:
            raise ValueError(
                f"entry_action={entry_action!r} requires entry_id in card payload"
            )
        if entry_action in ("add", "re_add") and not steps_list:
            raise ValueError("Setup plan has no steps — cannot drive config flow")

        rest = HARestClient(_config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN)
        ws = HAWebSocketClient(
            _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
        )
        ssh = AsyncSSHClient(_config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH)

        # Backup — mandatory before any write
        slug = await execute_remote_backup(ssh_client=ssh)
        record_backup_slug(slug)

        # Action
        new_entry_ids: list[str] = []
        if entry_action == "enable":
            await ws.disable_config_entry(entry_id, disabled_by=None)
            new_entry_ids = [entry_id]
        else:
            if entry_action == "re_add":
                await rest.delete_config_entry(entry_id)

            plan = {s["step_id"]: s.get("answers", {}) for s in steps_list}
            flow_result = await drive_config_flow(rest, domain, plan)
            if not flow_result.success:
                raise RuntimeError(f"Config flow failed: {flow_result.error_message}")
            new_entry_ids = flow_result.entry_ids

            # Options flow when planned and there is a new entry to configure
            if options and new_entry_ids:
                options_entry_id = new_entry_ids[0]
                try:
                    opts_resp = await rest.start_options_flow(options_entry_id)
                    opts_flow_id = opts_resp.get("flow_id", "")
                    if opts_flow_id and opts_resp.get("type") == "form":
                        await rest.submit_options_flow(opts_flow_id, options)
                except Exception as _opts_exc:  # nosec B110
                    log.warning(
                        "setup_options_flow_failed",
                        nid=nid,
                        domain=domain,
                        error=str(_opts_exc),
                    )

        # Settle then verify
        await asyncio.sleep(10)
        verified = await _verify_integration_setup(ws, domain)

        if verified:
            data["fix_applied"] = True
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.approved").touch()
            try:
                from utils.core.timeline import write_timeline_event

                await asyncio.to_thread(
                    write_timeline_event,
                    "INFO",
                    "integration_setup",
                    f"Integration {domain} set up ({entry_action})",
                    {
                        "domain": domain,
                        "entry_action": entry_action,
                        "entry_ids": new_entry_ids,
                    },
                )
            except Exception:  # nosec B110  # pragma: no cover
                pass
            await _verify_card_execution(payload)
        else:
            raise RuntimeError(
                f"Post-setup verification failed: no loaded {domain!r} entries or no live entities"
            )

    except Exception as exc:
        error_msg = str(exc)
        data["fix_error"] = error_msg
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "ERROR",
                "integration_setup",
                f"Integration {domain} setup failed: {error_msg}",
                {"domain": domain},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
        await _verify_card_execution(payload, "failure")
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _verify_integration_setup(ws: Any, domain: str) -> bool:
    """Return True when the domain has at least one loaded entry and one live entity."""
    try:
        entries = await ws.get_all_config_entries()
        loaded = [
            e
            for e in entries
            if e.get("domain") == domain and e.get("state") == "loaded"
        ]
        if not loaded:
            return False
        entity_states = await ws.get_states()
        live = [
            s
            for s in entity_states
            if s.get("platform") == domain
            and s.get("state") not in ("unavailable", "unknown", None)
        ]
        return bool(live)
    except Exception:  # nosec B110
        return False


async def _execute_ha_command(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Run an approved state-changing HA CLI command over SSH."""
    from utils.agent.tool_executor import _ha_command_risk, _is_ha_command_allowed
    from utils.ha.ssh_client import AsyncSSHClient

    payload = data.get("payload", {})
    # Collapse internal whitespace (\n, \t) to prevent split()/exec mismatch.
    command = " ".join(payload.get("command", "").split())
    reason = payload.get("reason", "")

    (watch_dir / f"{nid}.in_progress").touch()
    try:
        # Defense-in-depth: re-validate at execution time against both the allowlist
        # and the risk map (card payload written to disk could be tampered with).
        if not _is_ha_command_allowed(command):
            raise RuntimeError(f"Command not in allowlist: {command!r}")
        if _ha_command_risk(command) is None:
            raise RuntimeError(
                f"Command not in risk map (not a state-changing command): {command!r}"
            )
        ssh = AsyncSSHClient()
        exit_code, stdout, stderr = await ssh.run(command, check=False)
        if exit_code != 0:
            raise RuntimeError(f"Command failed (exit {exit_code}): {stderr or stdout}")
        data["fix_applied"] = True
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()
        await _verify_card_execution(payload)
        if command in ("ha core restart", "ha host reboot"):
            try:
                import config as _cfg_da
                from utils.ha.device_availability import record_pueo_action

                kind = "core_restart" if "restart" in command else "host_reboot"
                await asyncio.to_thread(
                    record_pueo_action, _cfg_da.DB_PATH, kind, command
                )
            except Exception:  # nosec B110  # pragma: no cover
                pass
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "ha_command",
                f"HA command executed: {command}" + (f" — {reason}" if reason else ""),
                {"command": command, "reason": reason},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_service_call(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Call a HA service via the REST API."""
    import config as _config

    payload = data.get("payload", {})
    domain = payload.get("domain", "")
    service = payload.get("service", "")
    svc_data: dict = payload.get("data") or {}
    target: dict = payload.get("target") or {}
    reason = payload.get("reason", "")

    call_payload: dict = dict(svc_data)
    if target:
        call_payload["target"] = target

    (watch_dir / f"{nid}.in_progress").touch()
    try:
        # Re-validate blocklist at execution time (defense-in-depth: the card
        # payload is written to disk and could be tampered with before approval).
        from utils.ha.service_policy import classify_service_risk

        if classify_service_risk(domain, service) is None:
            raise RuntimeError(
                f"{domain}.{service} is blocked by service policy and cannot be executed"
            )
        if not _config.HA_API_TOKEN:
            raise RuntimeError("HA_API_TOKEN not configured")
        from utils.ha.ha_rest_client import HARestClient

        rest = HARestClient(_config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN)
        await rest.call_service(domain, service, call_payload)
        data["fix_applied"] = True
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()
        await _verify_card_execution(payload)
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "service_call",
                f"Service called: {domain}.{service} — {reason}",
                {"domain": domain, "service": service, "reason": reason},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_automation_create(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """backup → REST write → automation.reload → verify entity → timeline event."""
    import config as _config

    payload = data.get("payload", {})
    unique_id = payload.get("unique_id", "")
    alias = payload.get("alias", "")
    automation_config = {
        "alias": alias,
        "description": payload.get("description", ""),
        "mode": payload.get("mode", "single"),
        "trigger": payload.get("trigger", []),
        "condition": payload.get("condition", []),
        "action": payload.get("action", []),
    }

    (watch_dir / f"{nid}.in_progress").touch()
    try:
        if not _config.HA_API_TOKEN:
            raise RuntimeError("HA_API_TOKEN not configured")
        if not unique_id:
            raise RuntimeError("Card payload missing unique_id")

        from agents.ha_agent_sandbox_engine import (
            execute_remote_backup,
            record_backup_slug,
        )
        from utils.ha.ha_rest_client import HARestClient
        from utils.ha.ssh_client import AsyncSSHClient

        ssh = AsyncSSHClient()
        slug = await execute_remote_backup(ssh_client=ssh)
        record_backup_slug(slug)

        rest = HARestClient(_config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN)
        await rest.create_automation(unique_id, automation_config)
        await rest.call_service("automation", "reload", {})

        # Verify the automation entity appears (poll × 3, 2 s apart).
        verified = False
        for _ in range(3):
            try:
                entities = await rest.get_states("automation.")
                for ent in entities:
                    if ent.get("attributes", {}).get("id") == unique_id:
                        verified = True
                        break
                if verified:
                    break
            except Exception:  # nosec B110
                pass
            await asyncio.sleep(2)

        if not verified:
            raise RuntimeError(
                f"Automation {unique_id!r} did not appear in HA states after reload"
            )

        data["fix_applied"] = True
        data["fix_backup_slug"] = slug
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()
        await _verify_card_execution(payload)
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "automation_create",
                f"Automation created: {alias!r} ({unique_id})",
                {"unique_id": unique_id, "alias": alias},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_code_proposal(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Write approved tool code to state_dir/tools/, import it, and register it dynamically."""
    import importlib.util
    import sys

    from paths import get_dirs
    from utils.agent.supervisor import get_supervisor_instance, publish_event

    payload = data.get("payload", {})
    name = payload.get("tool_name", "")
    description = payload.get("tool_description", "")
    parameters_schema = payload.get("parameters_schema", "")
    code = payload.get("code", "")

    try:
        if not name or not code:
            data["error"] = "Missing tool_name or code in payload"
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.rejected").touch()
            return

        try:
            user_tools_dir = get_dirs().state_dir / "tools"
            user_tools_dir.mkdir(parents=True, exist_ok=True)
            init_file = user_tools_dir / "__init__.py"
            if not init_file.exists():
                init_file.write_text("")

            tool_file = user_tools_dir / f"{name}.py"
            tool_file.write_text(code)

            module_name = f"pueo_tools.{name}"
            if module_name in sys.modules:
                del sys.modules[module_name]
            spec = importlib.util.spec_from_file_location(module_name, tool_file)
            if spec is None or spec.loader is None:
                raise ImportError(f"Cannot load module spec for {module_name}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = mod
            spec.loader.exec_module(mod)  # type: ignore[union-attr]

            fn = getattr(mod, "tool_implementation", None) or getattr(mod, name, None)
            if fn is None:
                raise AttributeError(
                    f"Module must define 'tool_implementation' or '{name}'"
                )

            sv = get_supervisor_instance()
            if sv is not None and sv._tool_executor is not None:
                sv._tool_executor.register_dynamic_tool(name, fn)

            _tool_row = (name, description, parameters_schema, code, time.time())

            def _register_tool_in_db(_row: tuple) -> None:
                with sqlite3.connect(DB_PATH) as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO registered_tools"
                        " (name, description, parameters_json, code, created_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        _row,
                    )

            await asyncio.to_thread(_register_tool_in_db, _tool_row)

            data["tool_registered"] = True
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.approved").touch()
            publish_event({"event_type": "tool_registered", "name": name})

        except Exception as exc:
            data["error"] = str(exc)
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_cloud_escalation(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Re-run the HA repair agent loop with ClaudeAPIClient on approved escalation."""
    from utils.repair.billing import BillingCapError
    from utils.agent.autonomy import AutonomyGate
    from utils.repair.cloud_escalation import run_cloud_escalation
    from utils.hitl.notify import get_notifier
    from utils.ha.ssh_client import AsyncSSHClient
    from utils.agent.tool_registry import build_ha_tool_registry
    from config import AUTONOMY_LEVEL, NOTIFIER, NOTIFY_URL

    payload = data.get("payload", {})
    initial_context = payload.get("initial_context", "")
    card_id = nid

    async def _on_timeline(tool_name: str, status_line: str) -> None:
        try:
            from utils.core.timeline import write_timeline_event
            from utils.agent.supervisor import publish_event

            await asyncio.to_thread(
                write_timeline_event, "INFO", "agent_loop", status_line
            )
            publish_event(
                {
                    "event_type": "agent_step",
                    "tool": tool_name,
                    "status": status_line,
                    "card_id": card_id,
                    "activity": "ha_repair",
                }
            )
        except Exception:  # nosec B110 — best-effort SSE
            pass

    try:
        try:
            ssh = AsyncSSHClient()
            notifier = get_notifier(NOTIFIER, NOTIFY_URL, NOTIFY_WATCH_DIR)
            gate = AutonomyGate(AUTONOMY_LEVEL)
            registry = build_ha_tool_registry()

            result = await run_cloud_escalation(
                initial_context=initial_context,
                tool_registry=registry,
                gate=gate,
                ha_ssh_client=ssh,
                notifier=notifier,
                incident_id=nid,
                timeline_callback=_on_timeline,
            )

            data["cloud_outcome"] = result.outcome
            data["cloud_steps"] = len(result.steps)
            json_path.write_text(json.dumps(data, indent=2))

            if result.outcome == "success":
                (watch_dir / f"{nid}.approved").touch()
                from utils.agent.supervisor import publish_event as _pe

                _pe(
                    {
                        "event_type": "repair_done",
                        "outcome": result.outcome,
                        "card_id": card_id,
                        "activity": "ha_repair",
                    }
                )
            else:
                (watch_dir / f"{nid}.rejected").touch()
                from utils.agent.supervisor import publish_event as _pe

                _pe(
                    {
                        "event_type": "repair_failed",
                        "outcome": result.outcome,
                        "card_id": card_id,
                        "activity": "ha_repair",
                    }
                )

        except BillingCapError as exc:
            data["error"] = f"Billing cap exceeded: {exc}"
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.rejected").touch()
            try:
                from utils.agent.supervisor import publish_event as _pe

                _pe(
                    {
                        "event_type": "repair_failed",
                        "outcome": "failed",
                        "activity": "ha_repair",
                    }
                )
            except Exception:  # nosec B110 — best-effort SSE
                pass
        except Exception as exc:
            data["error"] = str(exc)
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.rejected").touch()
            try:
                from utils.agent.supervisor import publish_event as _pe

                _pe(
                    {
                        "event_type": "repair_failed",
                        "outcome": "failed",
                        "activity": "ha_repair",
                    }
                )
            except Exception:  # nosec B110 — best-effort SSE
                pass
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_open_pr(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Apply the pending patch to the live tree, commit, push, and open a GitHub PR."""
    import subprocess  # nosec B404 — commands are allowlisted git/gh calls

    from utils.agent.supervisor import publish_event

    payload = data.get("payload", {})
    pr_title = payload.get("pr_title", "")
    pr_body = payload.get("pr_body", "")
    branch_name = payload.get("branch_name", "")
    patch_files: dict[str, str] = payload.get("patch_files", {})

    if not pr_title or not patch_files:
        data["error"] = "Missing pr_title or patch_files in payload"
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
        return

    repo_root = _PUEO_DIR
    try:
        # Ensure we're on main before branching
        subprocess.run(  # nosec B603 B607 — fixed git args, no user input in cmd
            ["git", "-C", str(repo_root), "checkout", "main"],
            check=True,
            capture_output=True,
        )
        subprocess.run(  # nosec B603 B607 — fixed git args, no user input in cmd
            ["git", "-C", str(repo_root), "pull"],
            check=True,
            capture_output=True,
        )
        subprocess.run(  # nosec B603 B607 — branch_name is agent-generated, not raw user input
            ["git", "-C", str(repo_root), "checkout", "-b", branch_name],
            check=True,
            capture_output=True,
        )

        # Apply patch files
        for rel_path, content in patch_files.items():
            target = repo_root / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)

        # Stage and commit
        for rel_path in patch_files:
            subprocess.run(  # nosec B603 B607 — rel_path is a repo-relative path from agent
                ["git", "-C", str(repo_root), "add", rel_path],
                check=True,
                capture_output=True,
            )
        subprocess.run(  # nosec B603 B607 — pr_title is agent-generated commit message
            ["git", "-C", str(repo_root), "commit", "-m", pr_title],
            check=True,
            capture_output=True,
        )

        # Push
        subprocess.run(  # nosec B603 B607 — branch_name is agent-generated
            [
                "git",
                "-C",
                str(repo_root),
                "push",
                "-u",
                "origin",
                branch_name,
            ],
            check=True,
            capture_output=True,
        )

        # Open PR
        result = subprocess.run(  # nosec B603 B607 — gh with fixed subcommand; title/body are agent-generated strings, not shell input
            [
                "gh",
                "pr",
                "create",
                "--title",
                pr_title,
                "--body",
                pr_body,
            ],
            capture_output=True,
            text=True,
            cwd=str(repo_root),
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "gh pr create failed")

        pr_url = result.stdout.strip()
        data["pr_url"] = pr_url
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()
        publish_event({"event_type": "pr_opened", "pr_url": pr_url, "title": pr_title})
        log.info("open_pr_executed", pr_url=pr_url, branch=branch_name)

    except Exception as exc:
        # Best-effort cleanup: switch back to main so the repo is usable
        subprocess.run(  # nosec B603 B607 — fixed args, no user input
            ["git", "-C", str(repo_root), "checkout", "main"],
            capture_output=True,
        )
        data["error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_netalertx_migrate(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Handle an approved NetAlertX migration card.

    Starts the uninstall supervised task (which will issue its own approval card for
    final confirmation before removing the add-on). If docker_host is configured,
    also queues the docker installer to run after uninstall completes.
    """
    import config as _cfg
    from utils.agent.supervisor import get_supervisor_instance

    try:
        sv = get_supervisor_instance()
        if sv is not None:
            import netalertx.uninstaller as _uninstaller
            from utils.agent.autonomy import AutonomyGate
            from utils.hitl.notify import get_notifier

            _gate = AutonomyGate(_cfg.AUTONOMY_LEVEL)
            _notifier = get_notifier(
                _cfg.NOTIFIER, _cfg.NOTIFY_URL, _cfg.NOTIFY_WATCH_DIR
            )
            sv.start(
                "netalertx_uninstall_migrate",
                lambda: _uninstaller.main(gate=_gate, notifier=_notifier),
            )
            log.info("netalertx_migrate_uninstall_started", card_id=nid)

            if _cfg.NETALERTX_DOCKER_HOST:
                import netalertx.docker_installer as _docker_installer

                sv.start(
                    "netalertx_docker_setup_migrate",
                    lambda: _docker_installer.main(gate=_gate, notifier=_notifier),
                )
                log.info("netalertx_migrate_docker_setup_queued", card_id=nid)

        (watch_dir / f"{nid}.approved").touch()
    except Exception as exc:
        log.error("netalertx_migrate_failed", error=str(exc), card_id=nid)
        data["error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_netalertx_switch(
    nid: str,
    data: dict,
    json_path: "Path",
    watch_dir: "Path",
) -> None:
    """Handle an approved NetAlertX switch card (HA ↔ Docker)."""
    import config as _cfg
    from utils.agent.supervisor import get_supervisor_instance

    try:
        sv = get_supervisor_instance()
        if sv is not None:
            import netalertx.switch as _switch
            from utils.agent.autonomy import AutonomyGate
            from utils.hitl.notify import get_notifier

            _gate = AutonomyGate(_cfg.AUTONOMY_LEVEL)
            _notifier = get_notifier(
                _cfg.NOTIFIER, _cfg.NOTIFY_URL, _cfg.NOTIFY_WATCH_DIR
            )
            sv.start(
                "netalertx_switch",
                lambda: _switch.main(gate=_gate, notifier=_notifier),
            )
            log.info("netalertx_switch_started", card_id=nid)

        (watch_dir / f"{nid}.approved").touch()
    except Exception as exc:
        log.error("netalertx_switch_failed", error=str(exc), card_id=nid)
        data["error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_dashboard_entity_fix(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Handle an approved dashboard entity card — replace or remove the entity reference.

    Protocol:
    1. Read dashboard config via WS (lovelace/config).
    2. Apply structural edit (replace_entity_refs / remove_entity_refs).
    3. Abort if n_changes == 0 (entity not found in config).
    4. Write local JSON snapshot to state_dir/lovelace_snapshots/ before saving.
    5. Save via WS (lovelace/config/save).
    6. Re-read and verify: old id gone (replace) or absent (remove).
    7. Mark card approved and trigger distillation as a system verifier (ADR 046).
    """
    import config as _config

    try:
        from utils.ha.ha_ws_client import HAWebSocketClient, LovelaceConfigNotFound
        from utils.ha.lovelace_edit import remove_entity_refs, replace_entity_refs
        from paths import get_dirs

        payload = data.get("payload", {})
        action = payload.get("action", "investigate")
        entity_id = payload.get("entity_id", "")
        proposed = payload.get("proposed_entity_id")
        url_path = payload.get("url_path")  # None = default dashboard

        if action == "investigate":
            data["fix_applied"] = False
            data["fix_note"] = "investigate: no Lovelace config change made"
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.approved").touch()
            return

        ws = HAWebSocketClient(
            _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
        )

        try:
            cfg = await ws.get_lovelace_config(url_path)
        except LovelaceConfigNotFound as exc:
            raise RuntimeError(str(exc)) from exc

        if action == "replace" and proposed:
            updated_cfg, n_changes = replace_entity_refs(cfg, entity_id, proposed)
        elif action == "remove":
            updated_cfg, n_changes = remove_entity_refs(cfg, entity_id)
        else:
            data["fix_note"] = f"unknown action: {action}"
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.approved").touch()
            return

        if n_changes == 0:
            data["fix_applied"] = False
            data["fix_note"] = (
                f"entity_id {entity_id!r} not found in dashboard config — no edit made"
            )
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.approved").touch()
            return

        # Snapshot before writing.
        import datetime as _dt

        snapshots_dir = get_dirs().state_dir / "lovelace_snapshots"
        snapshots_dir.mkdir(parents=True, exist_ok=True)
        ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        label = url_path or "default"
        snapshot_path = snapshots_dir / f"{label}_{ts}.json"
        snapshot_path.write_text(json.dumps(cfg, indent=2))

        await ws.save_lovelace_config(updated_cfg, url_path)

        # Verify: re-read and confirm the edit took effect.
        verify_cfg = await ws.get_lovelace_config(url_path)
        verify_json = json.dumps(verify_cfg)
        if action == "replace" and proposed:
            if f'"{entity_id}"' in verify_json:
                raise RuntimeError(
                    f"Save succeeded but re-read still contains {entity_id!r} — "
                    "config may not have been persisted"
                )
        elif action == "remove":
            if f'"{entity_id}"' in verify_json:
                raise RuntimeError(
                    f"Save succeeded but re-read still contains {entity_id!r} — "
                    "config may not have been persisted"
                )

        data["fix_applied"] = True
        data["snapshot_path"] = str(snapshot_path)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()
        log.info(
            "lovelace_entity_fix_applied",
            entity_id=entity_id,
            action=action,
            proposed=proposed,
            url_path=url_path,
            n_changes=n_changes,
            snapshot=str(snapshot_path),
        )
        await _verify_card_execution(payload)
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


def _patch_unique_id(config_text: str, entity_id: str, unique_id: str) -> str | None:
    """
    Best-effort insertion of a unique_id line into a YAML entity block.

    Looks for a dict-key matching the entity_id suffix (e.g. ``  high_tide:`` for
    ``sensor.high_tide``).  If found and the block does not already have a
    ``unique_id:`` key, inserts the line at the same indentation level.
    Returns the patched text, or None when the pattern was not found.
    """
    suffix = entity_id.split(".", 1)[-1] if "." in entity_id else entity_id
    lines = config_text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        stripped = line.rstrip()
        if stripped.endswith(f"{suffix}:") and stripped.lstrip() == f"{suffix}:":
            indent = len(line) - len(line.lstrip())
            window = lines[i + 1 : i + 10]
            if any("unique_id:" in ln for ln in window):
                return None  # already has one
            lines.insert(i + 1, " " * indent + f"unique_id: {unique_id}\n")
            return "".join(lines)
    return None


async def _execute_unregistered_entity(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Handle an approved unregistered-entity card — best-effort unique_id write."""
    import config as _config

    payload = data.get("payload", {})
    entity_id = payload.get("entity_id", "")
    unique_id = payload.get("unique_id_override", "").strip() or payload.get(
        "proposed_unique_id", ""
    )

    try:
        from utils.ha.ssh_client import AsyncSSHClient
        from agents.ha_agent_sandbox_engine import (
            execute_remote_backup,
            record_backup_slug,
        )

        ssh = AsyncSSHClient()
        try:
            config_text = await ssh.read_file(_config.CONFIG_REMOTE_PATH)
        except Exception:
            config_text = ""

        write_succeeded = False
        if config_text:
            patched = _patch_unique_id(config_text, entity_id, unique_id)
            if patched and patched != config_text:
                slug = await execute_remote_backup(ssh_client=ssh)
                record_backup_slug(slug)
                await ssh.write_file(_config.CONFIG_REMOTE_PATH, patched)
                rc, _, _ = await ssh.run("ha core check")
                if rc == 0:
                    write_succeeded = True
                    data["fix_applied"] = True
                    data["fix_backup_slug"] = slug
                    log.info(
                        "unregistered_entity_unique_id_written",
                        entity_id=entity_id,
                        unique_id=unique_id,
                    )
                else:
                    await ssh.write_file(_config.CONFIG_REMOTE_PATH, config_text)
                    log.warning("unregistered_entity_check_failed", entity_id=entity_id)

        if not write_succeeded:
            data["fix_note"] = (
                f"Could not automatically patch YAML. "
                f"Add  unique_id: {unique_id}  to the entity definition for {entity_id}."
            )
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.approved").touch()  # card served its purpose
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


async def _execute_spook_item(
    nid: str,
    action: str,
    issue_id: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Handle a per-item action on a CARD_TYPE_SPOOK_DIGEST card.

    Fix path: backup → drive_repair_flow → verify gone → close card when done.
    Ignore path: WS ignore → verify ignored → close card when done.

    Both paths are MEDIUM risk; the fix path requires a backup first.
    """
    import config as _config
    from agents.ha_agent_advanced import mark_repair_resolved
    from agents.ha_agent_sandbox_engine import execute_remote_backup, record_backup_slug
    from utils.ha.config_flow_driver import drive_repair_flow
    from utils.ha.ha_rest_client import HARestClient, get_ha_repair_issues
    from utils.ha.ha_ws_client import HAWebSocketClient

    payload = data.get("payload", {})
    tkey = payload.get("translation_key", "")
    suppression_key = payload.get("suppression_key", f"spook/digest:{tkey}")
    domain = "spook"

    (watch_dir / f"{nid}.in_progress").touch()
    try:
        ws = HAWebSocketClient(
            _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
        )
        rest = HARestClient(_config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN)

        # Precondition: confirm the issue is still listed in HA.
        live_issues = await get_ha_repair_issues(ws)
        live_ids = {i.issue_id for i in live_issues}

        items_list = payload.get("items", [])
        item_meta: dict = next(
            (it for it in items_list if it.get("issue_id") == issue_id), {}
        )

        if action == "fix":
            if issue_id not in live_ids:
                # Already gone — treat as success; fall through to mark resolved.
                pass
            else:
                matching = next(
                    (i for i in live_issues if i.issue_id == issue_id), None
                )
                if matching and not matching.data.get("is_fixable", True):
                    raise RuntimeError(
                        f"Issue {issue_id!r} is not fixable via the repair flow"
                    )

                # Resolve menu_choice from the item metadata (empty_areas → "remove" etc.)
                mc = item_meta.get("menu_choice") or None

                # Backup before writing to HA.
                slug = await execute_remote_backup()
                await asyncio.to_thread(record_backup_slug, slug)

                result = await drive_repair_flow(rest, domain, issue_id, menu_choice=mc)
                if not result.success:
                    # Per-item failure: keep the card PENDING with an error note.
                    errors: dict = dict(payload.get("_errors") or {})
                    errors[issue_id] = result.error_message
                    payload["_errors"] = errors
                    data["payload"] = payload
                    json_path.write_text(json.dumps(data, indent=2))
                    log.warning(
                        "spook_item_fix_failed",
                        nid=nid,
                        issue_id=issue_id,
                        reason=result.abort_reason,
                        error=result.error_message,
                    )
                    try:
                        from utils.core.timeline import write_timeline_event

                        await asyncio.to_thread(
                            write_timeline_event,
                            "ERROR",
                            "spook_item",
                            f"Spook fix failed: {item_meta.get('label', issue_id)}"
                            f" ({tkey}) — {result.error_message}",
                            {
                                "issue_id": issue_id,
                                "translation_key": tkey,
                                "nid": nid,
                            },
                        )
                    except Exception:  # nosec B110  # pragma: no cover
                        pass
                    return

                # Verify the issue is gone after create_entry.
                post_issues = await get_ha_repair_issues(ws)
                if any(i.issue_id == issue_id for i in post_issues):
                    errors = dict(payload.get("_errors") or {})
                    errors[issue_id] = "Issue still listed after repair flow completed"
                    payload["_errors"] = errors
                    data["payload"] = payload
                    json_path.write_text(json.dumps(data, indent=2))
                    log.warning(
                        "spook_item_fix_not_verified",
                        nid=nid,
                        issue_id=issue_id,
                    )
                    try:
                        from utils.core.timeline import write_timeline_event

                        await asyncio.to_thread(
                            write_timeline_event,
                            "ERROR",
                            "spook_item",
                            f"Spook fix not verified: {item_meta.get('label', issue_id)}"
                            f" ({tkey}) still listed after repair",
                            {
                                "issue_id": issue_id,
                                "translation_key": tkey,
                                "nid": nid,
                            },
                        )
                    except Exception:  # nosec B110  # pragma: no cover
                        pass
                    return

        elif action == "ignore":
            if issue_id not in live_ids:
                pass
            else:
                await ws.ignore_repair_issue(domain, issue_id, ignore=True)

        else:
            raise RuntimeError(f"Unknown spook card action: {action!r}")

        # Clear any previous error for this item on success.
        errors = dict(payload.get("_errors") or {})
        errors.pop(issue_id, None)
        if errors:
            payload["_errors"] = errors
        elif "_errors" in payload:
            del payload["_errors"]

        # Update the per-item resolved status inside payload (accessible from template).
        items = payload.get("items", [])
        resolved_ids: list[str] = list(payload.get("_resolved", []))
        if issue_id not in resolved_ids:
            resolved_ids.append(issue_id)
        payload["_resolved"] = resolved_ids
        data["payload"] = payload
        json_path.write_text(json.dumps(data, indent=2))

        try:
            from utils.core.timeline import write_timeline_event

            _verb = "fixed" if action == "fix" else "ignored"
            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "spook_item",
                f"Spook issue {_verb}: {item_meta.get('label', issue_id)} ({tkey})",
                {
                    "issue_id": issue_id,
                    "translation_key": tkey,
                    "action": action,
                    "nid": nid,
                },
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass

        # Close the card only when every item is resolved.
        all_done = all(item.get("issue_id") in resolved_ids for item in items)
        if all_done:
            await asyncio.to_thread(mark_repair_resolved, suppression_key)
            (watch_dir / f"{nid}.approved").touch()
        # Individual item resolved — leave card open.

    except Exception as exc:
        # Unexpected exception: write fix_error and reject the whole card.
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        (watch_dir / f"{nid}.rejected").touch()
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "ERROR",
                "spook_item",
                f"Spook item error: {action} {item_meta.get('label', issue_id)}"
                f" ({tkey}) — {exc}",
                {
                    "issue_id": issue_id,
                    "translation_key": tkey,
                    "action": action,
                    "nid": nid,
                },
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


_CARD_DISPATCH: dict[
    str,
    Any,
] = {
    CARD_TYPE_UPDATE: _execute_queued_update,
    CARD_TYPE_HA_REPAIR: _execute_queued_ha_repair,
    CARD_TYPE_NETALERTX_HEAL: _execute_netalertx_heal,
    CARD_TYPE_NETALERTX_MIGRATE: _execute_netalertx_migrate,
    CARD_TYPE_NETALERTX_SWITCH: _execute_netalertx_switch,
    CARD_TYPE_RESOURCE_ACTION: _execute_resource_action,
    CARD_TYPE_DISK_RECOVERY: _execute_disk_recovery,
    CARD_TYPE_CODE_PROPOSAL: _execute_code_proposal,
    CARD_TYPE_CLOUD_ESCALATION: _execute_cloud_escalation,
    CARD_TYPE_OPEN_PR: _execute_open_pr,
    CARD_TYPE_DASHBOARD_ENTITY: _execute_dashboard_entity_fix,
    CARD_TYPE_UNREGISTERED_ENTITY: _execute_unregistered_entity,
    CARD_TYPE_COMPANION_SETUP: _execute_companion_setup,
    CARD_TYPE_INTEGRATION_SETUP: _execute_integration_setup,
    CARD_TYPE_CONFIG_ENTRY_RELOAD: _execute_config_entry_reload,
    CARD_TYPE_HA_COMMAND: _execute_ha_command,
    CARD_TYPE_SERVICE_CALL: _execute_service_call,
    CARD_TYPE_AUTOMATION_CREATE: _execute_automation_create,
    # CARD_TYPE_SPOOK_DIGEST intentionally absent: _execute_spook_item needs 6
    # args (action, issue_id included) but the generic dispatch lambda passes 4.
    # Per-item Fix/Ignore use dedicated routes; top-level Acknowledge just
    # touches .approved via the else branch below.
}

# Card types that approve() handles entirely in its own branches before reaching
# _CARD_DISPATCH.  These must NOT appear in _CARD_DISPATCH (enforced by the guard
# test).  Note: update, unregistered_entity, and companion_setup have pre-processing
# branches in approve() but still delegate to _CARD_DISPATCH; they live there only.
_APPROVE_SPECIAL_CASED: frozenset[str] = frozenset(
    {
        CARD_TYPE_REPAIR,  # first if-branch; returns before dispatch
        CARD_TYPE_DEVICE_RECURRING,  # mark_routine + ack; returns before dispatch
        CARD_TYPE_SENSOR_STATS,  # _submit_sensor_stats_fixes; returns before dispatch
    }
)

# Card types where touching .approved IS the meaningful action.  An installer or
# background loop polls the file via FileNotifier, or the card has dedicated routes
# that handle the action.  None of these belongs in _CARD_DISPATCH or
# _APPROVE_SPECIAL_CASED (enforced by the guard test).
_APPROVE_ACK_ONLY: dict[str, str] = {
    # In the is_actionable tuple – covered by the guard test.
    CARD_TYPE_NETALERTX_SETUP: "Installer loop polls .approved via FileNotifier to continue",
    CARD_TYPE_NETALERTX_UNINSTALL: "Uninstaller loop polls .approved via FileNotifier to continue",
    CARD_TYPE_KNOWN_ISSUE_REMINDER: "Own /remind,/remind-off,/resolve routes handle actions; Approve is a fallback ack",
    # Conditional in is_actionable – not in the tuple, not covered by guard test.
    CARD_TYPE_HOST_HEALTH: "Acknowledge-only; informational cards excluded from is_actionable",
    CARD_TYPE_SPOOK_DIGEST: "Per-item Fix/Ignore routes handle actions; top-level Approve is an ack",
}


@app.post("/approve/{nid}")
async def approve(nid: str, request: Request = None) -> RedirectResponse:  # type: ignore[assignment]
    from utils.agent.work_queue import PRIORITY_HIGH, WorkItem, get_work_queue_or_none

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    # Belt-and-suspenders guard: reject if handler already dispatched for this card.
    if (watch_dir / f"{nid}.in_progress").exists():
        return RedirectResponse(url="/queue", status_code=303)
    if json_path.exists() and _status(nid, watch_dir) == "PENDING":
        data = json.loads(json_path.read_text())
        payload = data.get("payload", {})
        card_type = payload.get("card_type", "")
        _wq = get_work_queue_or_none()

        if card_type == CARD_TYPE_REPAIR or (
            not card_type and payload.get("pending_fix_yaml")
        ):
            # Repair card (typed) or legacy card with pending_fix_yaml
            yaml_content = payload.get("pending_fix_yaml", "")
            description = payload.get("pending_fix_description", "")
            (watch_dir / f"{nid}.in_progress").touch()
            if _wq is not None:
                await _wq.submit(
                    WorkItem(
                        priority=PRIORITY_HIGH,
                        activity_type="card_execution",
                        description=f"Card {nid}: repair fix",
                        dedup_key=f"card_{nid}",
                        suppress_while_running=frozenset(),
                        coro_factory=lambda: _execute_queued_fix(
                            nid, yaml_content, description, data, json_path, watch_dir
                        ),
                    )
                )
            else:
                asyncio.create_task(
                    _execute_queued_fix(
                        nid, yaml_content, description, data, json_path, watch_dir
                    )
                )
            suppression_key = payload.get("suppression_key", "")
            if suppression_key:
                from utils.hitl.hitl_tracker import mark_card_approved as _mark_approved

                await asyncio.to_thread(_hitl_write, _mark_approved, suppression_key)
            return RedirectResponse(url="/queue", status_code=303)

        # Update ordering guard: block approving a lower-priority update if a
        # higher-priority update card is still pending.
        if card_type == CARD_TYPE_UPDATE:
            from agents.ha_update_manager import _pending_higher_priority_components

            this_component = payload.get("component", "")
            blockers = _pending_higher_priority_components(this_component, watch_dir)
            if blockers:
                blocker = blockers[0]
                return RedirectResponse(
                    url=f"/queue?order_error={blocker}", status_code=303
                )

        if card_type == CARD_TYPE_UNREGISTERED_ENTITY and request is not None:
            form = await request.form()
            override = str(form.get("unique_id_override", "")).strip()
            if override:
                data["payload"]["unique_id_override"] = override
                json_path.write_text(json.dumps(data, indent=2))

        if card_type == CARD_TYPE_COMPANION_SETUP and request is not None:
            form = await request.form()
            agent_id = str(form.get("agent_id", "")).strip()
            if agent_id:
                data["payload"]["agent_id"] = agent_id
                json_path.write_text(json.dumps(data, indent=2))

        # Write update_analyzed key before dispatching so poll_for_updates cannot
        # queue a duplicate analysis during the execution window.
        if card_type == CARD_TYPE_UPDATE:
            _entity_id = payload.get("entity_id", "")
            _latest_version = payload.get("latest_version", "")
            if _entity_id and _latest_version:
                from agents.ha_log_monitor import _update_mark_card_sent

                _analyzed_key = f"update_analyzed:{_entity_id}:{_latest_version}"
                await asyncio.to_thread(
                    _update_mark_card_sent,
                    _analyzed_key,
                    CARD_TYPE_UPDATE,
                    f"Executing: {payload.get('component', '')} → {_latest_version}",
                )

        if card_type == CARD_TYPE_DEVICE_RECURRING:
            # "Routine — stop alerting": mark the device as routine and acknowledge.
            suppression_key = payload.get("suppression_key", "")
            device_name = payload.get("device_name", "device")
            device_id = payload.get("device_id", "")
            domain_ = payload.get("domain", "")
            if device_id:
                from utils.ha.device_availability import mark_routine as _mark_routine

                _routine_devs = [
                    {"device_id": device_id, "name": device_name, "domain": domain_}
                ]
                await asyncio.to_thread(
                    _mark_routine, DB_PATH, _routine_devs, nid, "user"
                )
            if suppression_key:
                from utils.hitl.hitl_tracker import mark_card_acknowledged as _mk_ack

                await asyncio.to_thread(
                    _hitl_write,
                    _mk_ack,
                    suppression_key,
                    f"{device_name} routine offline — stop alerting",
                )
            (watch_dir / f"{nid}.approved").touch()
            return RedirectResponse(url="/queue", status_code=303)

        if card_type == CARD_TYPE_SENSOR_STATS:
            # Approve runs all pending stored-unit fixes (#1443).
            # With no pending fixes the card is stale — redirect without touching DB.
            sids = _pending_sensor_stats_fixes(payload)
            if sids:
                (watch_dir / f"{nid}.in_progress").touch()
                await _submit_sensor_stats_fixes(nid, sids, data, json_path, watch_dir)
            return RedirectResponse(url="/queue", status_code=303)

        handler = _CARD_DISPATCH.get(card_type)
        if handler:
            (watch_dir / f"{nid}.in_progress").touch()
            # Use descriptive activity types for update and reboot cards so the
            # activity widget shows meaningful headings during execution.
            if card_type == CARD_TYPE_UPDATE:
                _activity_type = "update_execution"
                _description = (
                    f"Update: {payload.get('component', '')} "
                    f"→ {payload.get('latest_version', '')}"
                )
            elif card_type == CARD_TYPE_HA_REPAIR and payload.get("action") == "reboot":
                _activity_type = "reboot_execution"
                _description = f"Card {nid}: reboot"
            else:
                _activity_type = "card_execution"
                _description = f"Card {nid}: {card_type}"
            if _wq is not None:
                await _wq.submit(
                    WorkItem(
                        priority=PRIORITY_HIGH,
                        activity_type=_activity_type,
                        description=_description,
                        dedup_key=f"card_{nid}",
                        suppress_while_running=frozenset(),
                        coro_factory=lambda: handler(nid, data, json_path, watch_dir),
                    )
                )
            else:
                asyncio.create_task(handler(nid, data, json_path, watch_dir))
        else:
            (watch_dir / f"{nid}.approved").touch()

        suppression_key = payload.get("suppression_key", "")
        if suppression_key:
            from utils.hitl.hitl_tracker import mark_card_approved as _mark_approved

            await asyncio.to_thread(_hitl_write, _mark_approved, suppression_key)
        # Approving verifies nothing (ADR 046): the executor or a system verifier
        # resolves the session once the action has actually run.
    return RedirectResponse(url="/queue", status_code=303)


async def _execute_queued_fix(
    nid: str,
    yaml_content: str,
    description: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Run the backup → sandbox → atomic-swap pipeline for a queued fix approval."""
    from agents.ha_agent_advanced import (
        enforce_ha_retention,
        offload_backup_to_local,
        purge_local_backups,
    )
    from agents.ha_agent_sandbox_engine import (
        commit_atomic_swap,
        deploy_and_test_in_sandbox,
        execute_remote_backup,
        record_backup_slug,
    )
    from utils.ha.ssh_client import AsyncSSHClient

    ssh = AsyncSSHClient()
    try:
        try:
            slug = await execute_remote_backup(ssh_client=ssh)
            record_backup_slug(slug)
            await offload_backup_to_local(slug, ssh_client=ssh)
            await enforce_ha_retention(ssh_client=ssh)
            purge_local_backups()

            passed = await deploy_and_test_in_sandbox(yaml_content, ssh_client=ssh)
            if not passed:
                data["fix_error"] = "Sandbox test failed; production not modified"
                json_path.write_text(json.dumps(data, indent=2))
                (watch_dir / f"{nid}.rejected").touch()
                return

            await commit_atomic_swap(yaml_content, ssh_client=ssh)
            data["fix_applied"] = True
            data["fix_backup_slug"] = slug
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.approved").touch()
            await _verify_card_execution(data.get("payload", {}))

        except Exception as exc:
            data["fix_error"] = str(exc)
            json_path.write_text(json.dumps(data, indent=2))
            (watch_dir / f"{nid}.rejected").touch()
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


class RepairInjectRequest(BaseModel):
    message: str


@app.post("/repair/inject")
async def repair_inject(body: RepairInjectRequest) -> JSONResponse:
    """Inject a user guidance message into the currently running repair loop.

    Returns 409 when no repair loop is active.
    """
    from utils.agent.supervisor import get_active_repair_loop

    loop = get_active_repair_loop()
    if loop is None:
        raise HTTPException(
            status_code=409, detail="No repair loop is currently running"
        )
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=422, detail="message must not be empty")
    loop.inject_context(message)
    return JSONResponse({"status": "injected"})


@app.post("/restore/{nid}")
async def restore_lovelace(nid: str) -> RedirectResponse:
    """Restore a Lovelace dashboard from the snapshot written before an approved edit.

    Reads the snapshot_path recorded on the card, saves the snapshot back via WS,
    and marks the card as restored.
    """
    import config as _config

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if not json_path.exists():
        return RedirectResponse(url="/queue?restore_error=not_found", status_code=303)
    data = json.loads(json_path.read_text())
    snapshot_path_str = data.get("snapshot_path", "")
    if not snapshot_path_str:
        return RedirectResponse(url="/queue?restore_error=no_snapshot", status_code=303)
    snapshot_path = Path(snapshot_path_str)
    if not snapshot_path.exists():
        return RedirectResponse(
            url="/queue?restore_error=snapshot_missing", status_code=303
        )
    try:
        from utils.ha.ha_ws_client import HAWebSocketClient

        cfg = json.loads(snapshot_path.read_text())
        payload = data.get("payload", {})
        url_path = payload.get("url_path")
        ws = HAWebSocketClient(
            _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
        )
        await ws.save_lovelace_config(cfg, url_path)
        data["restored"] = True
        json_path.write_text(json.dumps(data, indent=2))
        log.info(
            "lovelace_snapshot_restored",
            nid=nid,
            snapshot=snapshot_path_str,
            url_path=url_path,
        )
    except Exception as exc:
        log.warning("lovelace_restore_failed", nid=nid, error=str(exc))
        return RedirectResponse(url=f"/queue?restore_error={exc}", status_code=303)
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/reject/{nid}")
async def reject(nid: str) -> RedirectResponse:
    from config import REJECTION_COOLDOWN_HOURS
    from utils.hitl.hitl_tracker import mark_card_rejected

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if json_path.exists() and _status(nid, watch_dir) == "PENDING":
        (watch_dir / f"{nid}.rejected").touch()
        data = json.loads(json_path.read_text())
        suppression_key = data.get("payload", {}).get("suppression_key", "")
        if suppression_key:
            await asyncio.to_thread(
                _hitl_write,
                mark_card_rejected,
                suppression_key,
                REJECTION_COOLDOWN_HOURS,
            )
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/apply-fixes/{nid}")
async def apply_fixes(nid: str) -> RedirectResponse:
    """Run sandbox repair for each proposed config fix on an update card, then keep card PENDING."""
    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if not json_path.exists() or _status(nid, watch_dir) != "PENDING":
        return RedirectResponse(url="/queue", status_code=303)

    data = json.loads(json_path.read_text())
    payload = data.get("payload", {})
    fixes = payload.get("proposed_config_fixes", [])

    if not fixes:
        return RedirectResponse(url="/queue", status_code=303)

    from utils.agent.work_queue import PRIORITY_HIGH, WorkItem, get_work_queue_or_none

    _wq = get_work_queue_or_none()
    if _wq is not None:
        await _wq.submit(
            WorkItem(
                priority=PRIORITY_HIGH,
                activity_type="card_execution",
                description=f"Card {nid}: config fixes",
                dedup_key=f"config_fixes_{nid}",
                suppress_while_running=frozenset(),
                coro_factory=lambda: _execute_config_fixes(
                    nid, fixes, data, json_path, watch_dir
                ),
            )
        )
    else:
        asyncio.create_task(
            _execute_config_fixes(nid, fixes, data, json_path, watch_dir)
        )
    # Verification waits for the update install result (ADR 046).
    return RedirectResponse(url="/queue", status_code=303)


async def _execute_config_fixes(
    nid: str,
    fixes: list[dict],
    data: dict,
    json_path: "Path",
    watch_dir: "Path",
) -> None:
    """Apply each proposed config fix through the sandbox pipeline sequentially."""
    from agents.ha_agent_sandbox_engine import (
        commit_atomic_swap,
        deploy_and_test_in_sandbox,
        execute_remote_backup,
        record_backup_slug,
    )
    from utils.ha.ssh_client import AsyncSSHClient
    from utils.core.timeline import write_timeline_event

    ssh = AsyncSSHClient()
    in_progress = watch_dir / f"{nid}.in_progress"
    in_progress.touch()
    applied: list[str] = []
    failed: list[str] = []

    try:
        slug = await execute_remote_backup(ssh)
        record_backup_slug(slug, name="pre-fix-application")

        for fix in fixes:
            yaml_content = fix.get("config_fix_yaml", "")
            fix_desc = fix.get("fix_description") or fix.get(
                "description", "config fix"
            )
            if not yaml_content:
                continue
            try:
                sandbox_ok = await deploy_and_test_in_sandbox(
                    yaml_content, ssh_client=ssh
                )
                if sandbox_ok:
                    await commit_atomic_swap(yaml_content, ssh_client=ssh)
                    applied.append(fix_desc)
                else:
                    failed.append(f"{fix_desc}: sandbox check failed")
            except Exception as exc:
                failed.append(f"{fix_desc}: {exc}")

        outcome = (
            f"Applied {len(applied)} fix(es); {len(failed)} failed."
            if applied or failed
            else "No fixable changes."
        )
        try:
            write_timeline_event(
                "INFO",
                "update_fix_applied",
                outcome,
                {"applied": applied, "failed": failed, "nid": nid},
            )
        except Exception:  # nosec B110
            pass

        # Update card payload to reflect applied fixes so the user can see what happened.
        try:
            updated_payload = data.get("payload", {})
            updated_payload["fix_application_result"] = outcome
            updated_payload["fixes_applied"] = applied
            updated_payload["fixes_failed"] = failed
            data["payload"] = updated_payload
            json_path.write_text(json.dumps(data, indent=2))
        except Exception as exc:  # nosec B110
            log.warning("card_json_update_failed", path=str(json_path), error=str(exc))
    except Exception as exc:
        log.error("apply_fixes_pipeline_failed", nid=nid, error=str(exc))
    finally:
        in_progress.unlink(missing_ok=True)


@app.post("/keep-watching/{nid}")
async def keep_watching(nid: str) -> RedirectResponse:
    """Device-recurring 'Keep watching' — defer the recurrence card for 30 days."""
    from utils.hitl.hitl_tracker import mark_card_deferred

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if json_path.exists() and _status(nid, watch_dir) == "PENDING":
        (watch_dir / f"{nid}.deferred").touch()
        (watch_dir / f"{nid}.rejected").touch()
        data = json.loads(json_path.read_text())
        suppression_key = data.get("payload", {}).get("suppression_key", "")
        if suppression_key:
            await asyncio.to_thread(
                _hitl_write, mark_card_deferred, suppression_key, 30 * 24.0
            )
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/defer/{nid}")
async def defer(nid: str) -> RedirectResponse:
    from utils.hitl.hitl_tracker import mark_card_deferred

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if json_path.exists() and _status(nid, watch_dir) == "PENDING":
        (watch_dir / f"{nid}.deferred").touch()
        # Write .rejected so wait_for_approval() unblocks with False
        (watch_dir / f"{nid}.rejected").touch()
        data = json.loads(json_path.read_text())
        suppression_key = data.get("payload", {}).get("suppression_key", "")
        if suppression_key:
            await asyncio.to_thread(
                _hitl_write, mark_card_deferred, suppression_key, 24.0
            )
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/suppress/{nid}")
async def suppress(nid: str) -> RedirectResponse:
    """Mark a card as a Known Issue — suppress until the condition resolves."""
    from utils.hitl.hitl_tracker import build_card_summary, mark_card_acknowledged

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if json_path.exists() and _status(nid, watch_dir) == "PENDING":
        data = json.loads(json_path.read_text())
        suppression_key = data.get("payload", {}).get("suppression_key", "")
        if suppression_key:
            _summary = build_card_summary(data)
            _card_nid = nid
            _key = suppression_key

            def _write_suppress() -> None:
                with sqlite3.connect(DB_PATH) as _c:
                    mark_card_acknowledged(
                        _c, _key, summary=_summary, card_nid=_card_nid
                    )

            await asyncio.to_thread(_write_suppress)
        # Remove card from queue
        (watch_dir / f"{nid}.approved").touch()
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/acknowledge/{nid}")
async def acknowledge(nid: str) -> RedirectResponse:
    """Acknowledge an informational card — stores fingerprint for change detection."""
    from utils.hitl.hitl_tracker import build_card_summary, mark_card_acknowledged

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if json_path.exists() and _status(nid, watch_dir) == "PENDING":
        data = json.loads(json_path.read_text())
        payload = data.get("payload", {})
        suppression_key = payload.get("suppression_key", "")
        fingerprint = str(payload.get("fingerprint", ""))
        if suppression_key:
            _summary = build_card_summary(data)
            _card_nid = nid
            _key = suppression_key
            _fp = fingerprint

            def _write_ack() -> None:
                with sqlite3.connect(DB_PATH) as _c:
                    mark_card_acknowledged(
                        _c, _key, _fp, summary=_summary, card_nid=_card_nid
                    )

            await asyncio.to_thread(_write_ack)
        # Acknowledging means "seen", not "correct" (ADR 046); the session stays
        # pending until "Pueo was right"/"Pueo got this wrong" or the sweep.
        (watch_dir / f"{nid}.approved").touch()
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/spook/{nid}/{issue_id:path}/fix")
async def spook_fix_item(nid: str, issue_id: str) -> RedirectResponse:
    """Apply Spook's repair flow for one item in a CARD_TYPE_SPOOK_DIGEST card.

    Requires MEDIUM autonomy gate approval (routed via WorkItem).
    Backup is taken inside _execute_spook_item before the repair flow runs.
    """
    from utils.agent.work_queue import PRIORITY_HIGH, WorkItem, get_work_queue_or_none

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if not (json_path.exists() and _status(nid, watch_dir) == "PENDING"):
        return RedirectResponse(url="/queue", status_code=303)

    data = json.loads(json_path.read_text())
    payload = data.get("payload", {})
    if payload.get("card_type") != CARD_TYPE_SPOOK_DIGEST:
        return RedirectResponse(url="/queue", status_code=303)

    # Reject if already in progress for this card.
    if (watch_dir / f"{nid}.in_progress").exists():
        return RedirectResponse(url="/queue?busy=1", status_code=303)

    _wq = get_work_queue_or_none()
    _action, _iid = "fix", issue_id
    if _wq is not None:
        await _wq.submit(
            WorkItem(
                priority=PRIORITY_HIGH,
                activity_type="card_execution",
                description=f"Card {nid}: spook fix {issue_id}",
                dedup_key=f"card_{nid}:{issue_id}",
                suppress_while_running=frozenset(),
                coro_factory=lambda: _execute_spook_item(
                    nid, _action, _iid, data, json_path, watch_dir
                ),
            )
        )
    else:
        asyncio.create_task(
            _execute_spook_item(nid, _action, _iid, data, json_path, watch_dir)
        )
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/spook/{nid}/{issue_id:path}/ignore")
async def spook_ignore_item(nid: str, issue_id: str) -> RedirectResponse:
    """Ignore one item in a CARD_TYPE_SPOOK_DIGEST card via WS repairs/ignore_issue.

    No backup required (no config file is written).
    """
    from utils.agent.work_queue import PRIORITY_HIGH, WorkItem, get_work_queue_or_none

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if not (json_path.exists() and _status(nid, watch_dir) == "PENDING"):
        return RedirectResponse(url="/queue", status_code=303)

    data = json.loads(json_path.read_text())
    payload = data.get("payload", {})
    if payload.get("card_type") != CARD_TYPE_SPOOK_DIGEST:
        return RedirectResponse(url="/queue", status_code=303)

    if (watch_dir / f"{nid}.in_progress").exists():
        return RedirectResponse(url="/queue?busy=1", status_code=303)

    _wq = get_work_queue_or_none()
    _action, _iid = "ignore", issue_id
    if _wq is not None:
        await _wq.submit(
            WorkItem(
                priority=PRIORITY_HIGH,
                activity_type="card_execution",
                description=f"Card {nid}: spook ignore {issue_id}",
                dedup_key=f"card_{nid}:{issue_id}",
                suppress_while_running=frozenset(),
                coro_factory=lambda: _execute_spook_item(
                    nid, _action, _iid, data, json_path, watch_dir
                ),
            )
        )
    else:
        asyncio.create_task(
            _execute_spook_item(nid, _action, _iid, data, json_path, watch_dir)
        )
    return RedirectResponse(url="/queue", status_code=303)


async def _execute_sensor_stats_ignore_all(
    nid: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
) -> None:
    """Ignore all repair issues in a CARD_TYPE_SENSOR_STATS card via WS repairs/ignore_issue."""
    import config as _config
    from agents.ha_agent_advanced import mark_repair_resolved
    from utils.ha.ha_rest_client import get_ha_repair_issues
    from utils.ha.ha_ws_client import HAWebSocketClient

    payload = data.get("payload", {})
    group_key = payload.get("group_key", "")
    entities = payload.get("entities", [])

    (watch_dir / f"{nid}.in_progress").touch()
    try:
        ws = HAWebSocketClient(
            _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
        )
        live_issues = await get_ha_repair_issues(ws)
        live_ids = {i.issue_id for i in live_issues}

        errors: list[str] = []
        for ent in entities:
            domain = ent.get("domain", "sensor")
            issue_id = ent.get("issue_id", "")
            issue_key = ent.get("issue_key", "")
            if not issue_id:
                continue
            if issue_id not in live_ids:
                await asyncio.to_thread(mark_repair_resolved, issue_key)
                continue
            try:
                await ws.ignore_repair_issue(domain, issue_id, ignore=True)
                await asyncio.to_thread(mark_repair_resolved, issue_key)
            except Exception as exc:
                errors.append(f"{issue_id}: {exc}")
                log.warning(
                    "sensor_stats_ignore_failed",
                    nid=nid,
                    issue_id=issue_id,
                    error=str(exc),
                )

        if errors:
            payload["_errors"] = errors
            data["payload"] = payload
            json_path.write_text(json.dumps(data, indent=2))
            return

        # All ignored — resolve the group and close the card.
        if group_key:
            await asyncio.to_thread(mark_repair_resolved, group_key)
        json_path.unlink(missing_ok=True)
        (watch_dir / f"{nid}.rejected").unlink(missing_ok=True)
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                "INFO",
                "sensor_stats",
                f"Sensor stats ignored: {len(entities)} issue(s) on {group_key}",
                {"group_key": group_key, "nid": nid},
            )
        except Exception:  # nosec B110
            pass
    except Exception as exc:  # nosec B110
        log.error("sensor_stats_ignore_all_failed", nid=nid, error=str(exc))
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


@app.post("/sensor-stats/{nid}/ignore-all")
async def sensor_stats_ignore_all(nid: str) -> RedirectResponse:
    """Ignore all repair issues in a CARD_TYPE_SENSOR_STATS card."""
    from utils.agent.work_queue import PRIORITY_HIGH, WorkItem, get_work_queue_or_none

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if not (json_path.exists() and _status(nid, watch_dir) == "PENDING"):
        return RedirectResponse(url="/queue", status_code=303)

    data = json.loads(json_path.read_text())
    payload = data.get("payload", {})
    if payload.get("card_type") != CARD_TYPE_SENSOR_STATS:
        return RedirectResponse(url="/queue", status_code=303)

    if (watch_dir / f"{nid}.in_progress").exists():
        return RedirectResponse(url="/queue?busy=1", status_code=303)

    _wq = get_work_queue_or_none()
    if _wq is not None:
        await _wq.submit(
            WorkItem(
                priority=PRIORITY_HIGH,
                activity_type="card_execution",
                description=f"Card {nid}: sensor stats ignore all",
                dedup_key=f"card_{nid}",
                suppress_while_running=frozenset(),
                coro_factory=lambda: _execute_sensor_stats_ignore_all(
                    nid, data, json_path, watch_dir
                ),
            )
        )
    else:
        asyncio.create_task(
            _execute_sensor_stats_ignore_all(nid, data, json_path, watch_dir)
        )
    return RedirectResponse(url="/queue", status_code=303)


async def _execute_sensor_stats_fix_unit(
    nid: str,
    statistic_id: str,
    data: dict,
    json_path: Path,
    watch_dir: Path,
    ws: Any = None,
) -> None:
    """Update one sensor's stored statistics unit (CARD_TYPE_SENSOR_STATS, #1437).

    MEDIUM risk; runs only from the card button.  Order: preflight
    ``validate_statistics`` (abort if the problem is gone or changed) → HA backup
    + ``record_backup_slug`` (ADR 002) → WS ``recorder/update_statistics_metadata``
    → re-validate.  The re-validation is the system verifier (ADR 046).  The old
    unit and unit_class stay in the card payload for a manual revert.
    """
    import config as _config
    from agents.ha_agent_advanced import mark_repair_resolved
    from agents.ha_agent_sandbox_engine import execute_remote_backup, record_backup_slug
    from utils.ha.sensor_stats_evidence import stats_fix_still_needed
    from utils.hitl.hitl_tracker import mark_card_resolved

    payload = data.get("payload", {})
    group_key = payload.get("group_key", "")
    fixes = [f for f in payload.get("metadata_fixes", []) if isinstance(f, dict)]
    fix = next((f for f in fixes if f.get("statistic_id") == statistic_id), None)

    def _record_error(msg: str) -> None:
        errors = list(payload.get("_errors") or [])
        errors.append(msg)
        payload["_errors"] = errors
        data["payload"] = payload
        json_path.write_text(json.dumps(data, indent=2))

    async def _timeline(level: str, text: str) -> None:
        try:
            from utils.core.timeline import write_timeline_event

            await asyncio.to_thread(
                write_timeline_event,
                level,
                "sensor_stats",
                text,
                {"group_key": group_key, "statistic_id": statistic_id, "nid": nid},
            )
        except Exception:  # nosec B110  # pragma: no cover
            pass

    if fix is None:
        return
    (watch_dir / f"{nid}.in_progress").touch()
    try:
        if ws is None:  # pragma: no cover - real client in production only
            from utils.ha.ha_ws_client import HAWebSocketClient

            ws = HAWebSocketClient(
                _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
            )

        # Preflight: the fix must still match what HA reports right now.
        reason = stats_fix_still_needed(fix, await ws.validate_statistics())
        if reason:
            _record_error(f"Not applied: {reason}")
            log.warning("sensor_stats_fix_unit_skipped", nid=nid, reason=reason)
            await _timeline("WARNING", f"Sensor stats unit update skipped: {reason}")
            return

        slug = await execute_remote_backup()
        await asyncio.to_thread(record_backup_slug, slug, "pre-statistics-unit-update")

        await ws.update_statistics_metadata(
            statistic_id, fix.get("unit", ""), fix.get("unit_class")
        )

        remaining = (await ws.validate_statistics()).get(statistic_id, [])
        if remaining:
            kinds = ", ".join(str(p.get("type", "?")) for p in remaining)
            _record_error(f"{statistic_id}: HA still reports {kinds} after the update")
            log.warning(
                "sensor_stats_fix_unit_not_verified",
                nid=nid,
                statistic_id=statistic_id,
                problems=kinds,
            )
            await _timeline(
                "ERROR",
                f"Sensor stats unit update not verified: {statistic_id} ({kinds})",
            )
            await _verify_card_execution(payload, "failure")
            return

        await asyncio.to_thread(mark_repair_resolved, fix.get("issue_key", ""))
        done = list(payload.get("_fixed") or [])
        if statistic_id not in done:
            done.append(statistic_id)
        payload["_fixed"] = done
        data["payload"] = payload
        json_path.write_text(json.dumps(data, indent=2))
        log.info(
            "sensor_stats_fix_unit_applied",
            nid=nid,
            statistic_id=statistic_id,
            unit=fix.get("unit"),
            unit_class=fix.get("unit_class"),
            backup_slug=slug,
        )
        await _timeline(
            "INFO",
            f"Sensor stats unit updated: {statistic_id}"
            f" {fix.get('old_unit')} → {fix.get('unit')} (backup {slug})",
        )

        # Close the card once every proposed fix is applied and verified.
        if all(f.get("statistic_id") in done for f in fixes):
            await _verify_card_execution(payload, "success")
            suppression_key = payload.get("suppression_key", "")
            if suppression_key:
                await asyncio.to_thread(
                    _hitl_write, mark_card_resolved, suppression_key
                )
            if group_key and len(fixes) >= len(payload.get("entities", [])):
                await asyncio.to_thread(mark_repair_resolved, group_key)
            (watch_dir / f"{nid}.approved").touch()
    except Exception as exc:
        data["fix_error"] = str(exc)
        json_path.write_text(json.dumps(data, indent=2))
        log.error("sensor_stats_fix_unit_failed", nid=nid, error=str(exc))
        await _timeline(
            "ERROR", f"Sensor stats unit update failed: {statistic_id} — {exc}"
        )
    finally:
        (watch_dir / f"{nid}.in_progress").unlink(missing_ok=True)


def _pending_sensor_stats_fixes(payload: dict) -> list:
    """Return statistic_ids in metadata_fixes that have not been applied yet."""
    done = set(payload.get("_fixed") or [])
    return [
        f["statistic_id"]
        for f in payload.get("metadata_fixes", [])
        if isinstance(f, dict) and f.get("statistic_id") not in done
    ]


async def _execute_sensor_stats_fix_all(
    nid: str,
    sids: list,
    data: dict,
    json_path: "Path",
    watch_dir: "Path",
    ws: Any = None,
) -> None:
    """Run _execute_sensor_stats_fix_unit for each sid in order (#1443).

    Stops at the first sid that is not added to payload["_fixed"] (preflight skip,
    failed re-validation, or exception), leaving subsequent fixes pending.
    """
    for sid in sids:
        payload_before = set(data.get("payload", {}).get("_fixed") or [])
        await _execute_sensor_stats_fix_unit(
            nid, sid, data, json_path, watch_dir, ws=ws
        )
        # Re-read payload from disk — the executor writes it
        data = json.loads(json_path.read_text())
        payload_after = set(data.get("payload", {}).get("_fixed") or [])
        if sid not in payload_after - payload_before:
            break  # this fix did not apply; stop


async def _submit_sensor_stats_fixes(
    nid: str,
    sids: list,
    data: dict,
    json_path: "Path",
    watch_dir: "Path",
) -> None:
    """Queue all pending sensor_stats metadata fixes as one WorkItem (#1443)."""
    from utils.agent.work_queue import PRIORITY_HIGH, WorkItem, get_work_queue_or_none

    _wq = get_work_queue_or_none()
    if _wq is not None:
        await _wq.submit(
            WorkItem(
                priority=PRIORITY_HIGH,
                activity_type="card_execution",
                description=f"Card {nid}: update stored unit(s) for {', '.join(sids)}",
                dedup_key=f"card_{nid}",
                suppress_while_running=frozenset(),
                coro_factory=lambda: _execute_sensor_stats_fix_all(
                    nid, sids, data, json_path, watch_dir
                ),
            )
        )
    else:
        asyncio.create_task(
            _execute_sensor_stats_fix_all(nid, sids, data, json_path, watch_dir)
        )


@app.post("/sensor-stats/{nid}/fix-unit")
async def sensor_stats_fix_unit(nid: str, request: Request) -> RedirectResponse:
    """Apply one metadata fix from a CARD_TYPE_SENSOR_STATS card (#1437)."""
    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if not (json_path.exists() and _status(nid, watch_dir) == "PENDING"):
        return RedirectResponse(url="/queue", status_code=303)

    form = await request.form()
    statistic_id = str(form.get("statistic_id", ""))
    data = json.loads(json_path.read_text())
    payload = data.get("payload", {})
    if payload.get("card_type") != CARD_TYPE_SENSOR_STATS:
        return RedirectResponse(url="/queue", status_code=303)
    # Only a fix the finish tool validated and stored on the card may run.
    known = {
        f.get("statistic_id")
        for f in payload.get("metadata_fixes", [])
        if isinstance(f, dict)
    }
    if not statistic_id or statistic_id not in known:
        return RedirectResponse(url="/queue", status_code=303)

    if (watch_dir / f"{nid}.in_progress").exists():
        return RedirectResponse(url="/queue?busy=1", status_code=303)

    await _submit_sensor_stats_fixes(nid, [statistic_id], data, json_path, watch_dir)
    return RedirectResponse(url="/queue", status_code=303)


_VERDICT_RETURN_URLS = frozenset({"/queue", "/notifications"})


def _verdict_return_url(form: Any) -> str:
    """Redirect target for a verdict form; only known dashboard pages are allowed."""
    url = str(form.get("return_to", "/queue"))
    return url if url in _VERDICT_RETURN_URLS else "/queue"


@app.post("/right/{nid}")
async def right(nid: str, request: Request) -> RedirectResponse:
    """Record that Pueo was right — explicit user verification (ADR 046).

    Marks the session outcome success and enqueues distillation. With
    ``acknowledge=1`` (informational cards) the card is also acknowledged;
    otherwise an actionable card stays pending for Approve/Reject.
    """
    from utils.hitl.hitl_tracker import mark_card_acknowledged

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    form = await request.form()
    if json_path.exists() and _status(nid, watch_dir) == "PENDING":
        data = json.loads(json_path.read_text())
        payload = data.get("payload", {})
        _episode_id = payload.get("episode_id", "")
        if _episode_id:
            await asyncio.to_thread(_resolve_card_outcome, _episode_id, "success")
            await _trigger_post_verify_distillation(_episode_id, "success")
        _fact = str(payload.get("fact_if_yes", "")).strip()
        _question = str(payload.get("verification_question", "")).strip()
        if _fact and _question and _episode_id:
            await asyncio.to_thread(
                _write_user_verified_fact,
                nid,
                _episode_id,
                _fact,
                payload.get("signature", "") or _episode_id,
            )
        if str(form.get("acknowledge", "")) == "1":
            suppression_key = payload.get("suppression_key", "")
            fingerprint = str(payload.get("fingerprint", ""))
            if suppression_key:
                await asyncio.to_thread(
                    _hitl_write, mark_card_acknowledged, suppression_key, fingerprint
                )
            (watch_dir / f"{nid}.approved").touch()
        else:
            payload["user_verdict"] = "right"
            data["payload"] = payload
            json_path.write_text(json.dumps(data, indent=2))
    return RedirectResponse(url=_verdict_return_url(form), status_code=303)


@app.post("/wrong/{nid}")
async def wrong(nid: str, request: Request) -> RedirectResponse:
    """Record that Pueo got this wrong — marks session outcome as failure and acknowledges the card."""
    from utils.hitl.hitl_tracker import mark_card_acknowledged

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    form = await request.form()
    if json_path.exists() and _status(nid, watch_dir) == "PENDING":
        data = json.loads(json_path.read_text())
        payload = data.get("payload", {})
        correction = str(form.get("correction", "")).strip()
        _episode_id = payload.get("episode_id", "")
        if _episode_id:
            await asyncio.to_thread(
                _resolve_card_outcome, _episode_id, "failure", correction
            )
            await _trigger_post_verify_distillation(_episode_id, "failure", correction)
        suppression_key = payload.get("suppression_key", "")
        fingerprint = str(payload.get("fingerprint", ""))
        if suppression_key:
            await asyncio.to_thread(
                _hitl_write, mark_card_acknowledged, suppression_key, fingerprint
            )
        (watch_dir / f"{nid}.approved").touch()
    return RedirectResponse(url=_verdict_return_url(form), status_code=303)


@app.post("/off/{nid}")
async def turned_off(nid: str, request: Request) -> RedirectResponse:
    """Device-offline "I turned these off": disarm the devices until seen online.

    The user's answer is a verification.  A post-restart sweep is told to expect
    devices that were already off, so the answer confirms it (success).  A
    per-integration session blamed a fault, so it was wrong (failure + correction).
    """
    from utils.ha.device_availability import disarm_devices
    from utils.hitl.hitl_tracker import mark_card_resolved

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    form = await request.form()
    if json_path.exists() and _status(nid, watch_dir) == "PENDING":
        data = json.loads(json_path.read_text())
        payload = data.get("payload", {})
        devices = [d for d in payload.get("devices", []) if isinstance(d, dict)]
        if payload.get("card_type") == "device_offline" and devices:
            await asyncio.to_thread(disarm_devices, DB_PATH, devices, nid)
            names = ", ".join(str(d.get("name", "")) for d in devices[:10])
            correction = (
                f"The user switched these devices off on purpose: {names}."
                " Nothing was broken."
            )
            verification = "success" if payload.get("post_restart") else "failure"
            _episode_id = payload.get("episode_id", "")
            if _episode_id:
                await asyncio.to_thread(
                    _resolve_card_outcome, _episode_id, verification, correction
                )
                await _trigger_post_verify_distillation(
                    _episode_id, verification, correction
                )
            suppression_key = payload.get("suppression_key", "")
            if suppression_key:
                await asyncio.to_thread(
                    _hitl_write, mark_card_resolved, suppression_key
                )
            (watch_dir / f"{nid}.approved").touch()
    return RedirectResponse(url=_verdict_return_url(form), status_code=303)


@app.post("/routine/{nid}")
async def mark_device_routine_from_card(nid: str) -> RedirectResponse:
    """Mark devices on a device_offline card as routine-offline.

    Similar to /off but permanent: Pueo never re-arms them and will only alert
    again when an outage exceeds the escalation threshold.
    """
    from utils.ha.device_availability import mark_routine
    from utils.hitl.hitl_tracker import mark_card_resolved

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if json_path.exists() and _status(nid, watch_dir) == "PENDING":
        data = json.loads(json_path.read_text())
        payload = data.get("payload", {})
        devices = [d for d in payload.get("devices", []) if isinstance(d, dict)]
        if payload.get("card_type") == "device_offline" and devices:
            await asyncio.to_thread(mark_routine, DB_PATH, devices, nid, "user")
            suppression_key = payload.get("suppression_key", "")
            if suppression_key:
                await asyncio.to_thread(
                    _hitl_write, mark_card_resolved, suppression_key
                )
            (watch_dir / f"{nid}.approved").touch()
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/routine/{device_id}/unmark")
async def unmark_device_routine(device_id: str) -> RedirectResponse:
    """Remove a routine marker so Pueo resumes normal alerting for this device."""
    from utils.ha.device_availability import unmark_routine

    await asyncio.to_thread(unmark_routine, DB_PATH, device_id)
    return RedirectResponse(url="/settings", status_code=303)


@app.post("/chat/right/{episode_id}")
async def chat_right(episode_id: str, request: Request) -> JSONResponse:
    """Mark a chat session outcome as success and trigger distillation (S4b).

    The caller may pass ``signature`` in the JSON body to override the session
    signature (used when the user picks a family from the picker).  Pass
    ``signature=none`` to skip distillation entirely ("none — don't learn").
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    override_sig = str(body.get("signature", "")).strip()
    if override_sig.lower() == "none":
        return JSONResponse({"status": "skipped"})
    await asyncio.to_thread(_resolve_chat_outcome, episode_id, "success", override_sig)
    await _trigger_chat_distillation(episode_id, "success", override_sig)
    return JSONResponse({"status": "ok"})


@app.post("/chat/wrong/{episode_id}")
async def chat_wrong(episode_id: str, request: Request) -> JSONResponse:
    """Mark a chat session outcome as failure and trigger distillation (S4b).

    Pass ``correction`` in the JSON body to record what the right answer was.
    Pass ``signature=none`` to skip distillation.
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    override_sig = str(body.get("signature", "")).strip()
    correction = str(body.get("correction", "")).strip()
    if override_sig.lower() == "none":
        return JSONResponse({"status": "skipped"})
    await asyncio.to_thread(
        _resolve_chat_outcome, episode_id, "failure", override_sig, correction
    )
    await _trigger_chat_distillation(episode_id, "failure", override_sig, correction)
    return JSONResponse({"status": "ok"})


def _resolve_chat_outcome(
    episode_id: str,
    verification: str,
    override_sig: str = "",
    correction: str = "",
) -> None:
    """Sync: resolve session_outcomes for a chat episode and optionally update signature."""
    from agents.ha_agent_advanced import resolve_session_outcome_by_episode_id

    if override_sig:
        try:
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    "UPDATE session_outcomes SET signature = ? WHERE episode_id = ?",
                    (override_sig, episode_id),
                )
                conn.commit()
        except Exception as exc:  # nosec B110
            log.warning("chat_sig_update_failed", error=str(exc))
    resolve_session_outcome_by_episode_id(
        episode_id,
        verification,
        "user",
        correction or None,
        _get_strategy_store(),
    )


async def _trigger_chat_distillation(
    episode_id: str,
    verification: str,
    override_sig: str = "",
    correction: str = "",
) -> None:
    """Enqueue verdict distillation for a chat episode (S4b)."""
    import config as _cfg
    from utils.knowledge.runbook_distiller import (
        enqueue_distillation_after_verification,
    )
    from utils.agent.supervisor import get_supervisor_instance

    sv = get_supervisor_instance()
    if sv is None:
        return
    ks = getattr(getattr(sv, "_tool_executor", None), "_knowledge_store", None)
    if ks is None:
        return
    # Determine effective signature: prefer the override, then the stored signature.
    eff_sig = override_sig
    if not eff_sig:
        try:
            with sqlite3.connect(DB_PATH) as conn:
                row = conn.execute(
                    "SELECT signature FROM session_outcomes WHERE episode_id = ?",
                    (episode_id,),
                ).fetchone()
            eff_sig = (row[0] or "") if row else ""
        except Exception:  # nosec B110
            eff_sig = ""
    # Strip the "chat:" prefix for the distillation signature.
    if eff_sig.startswith("chat:"):
        eff_sig = eff_sig[len("chat:") :]
    if not eff_sig or eff_sig == "unclassified":
        log.info("chat_distillation_skipped_no_sig", episode_id=episode_id)
        return
    await enqueue_distillation_after_verification(
        episode_id=episode_id,
        verification=verification,
        correction=correction or None,
        db_path=_cfg.DB_PATH,
        knowledge_store=ks,
        model=_cfg.OLLAMA_MODEL,
    )


@app.get("/known-issues")
async def known_issues() -> JSONResponse:
    """Return all active Known Issues as JSON."""
    from utils.hitl.hitl_tracker import backfill_summary, get_known_issues

    def _load() -> list:
        with sqlite3.connect(DB_PATH) as conn:
            issues = get_known_issues(conn)
            for iss in issues:
                if not iss.get("summary"):
                    backfill_summary(conn, iss["card_key"], NOTIFY_WATCH_DIR)
            return get_known_issues(conn)

    issues = await asyncio.to_thread(_load)
    return JSONResponse(issues)


@app.post("/known-issues/resolve/{card_key:path}")
async def resolve_known_issue(card_key: str) -> RedirectResponse:
    """Clear a Known Issue; next occurrence will start fresh."""
    from utils.hitl.hitl_tracker import close_known_issue_reminder, mark_card_resolved

    await asyncio.to_thread(_hitl_write, mark_card_resolved, card_key)
    await asyncio.to_thread(close_known_issue_reminder, NOTIFY_WATCH_DIR, card_key)
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/known-issues/keep/{card_key:path}")
async def keep_known_issue(card_key: str) -> RedirectResponse:
    """Keep the Known Issue suppressed and reset the reminder clock."""
    from utils.hitl.hitl_tracker import close_known_issue_reminder, touch_reminder_sent

    await asyncio.to_thread(_hitl_write, touch_reminder_sent, card_key)
    await asyncio.to_thread(close_known_issue_reminder, NOTIFY_WATCH_DIR, card_key)
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/known-issues/mute/{card_key:path}")
async def mute_known_issue(card_key: str) -> RedirectResponse:
    """Stop sending reminder cards for this Known Issue."""
    from utils.hitl.hitl_tracker import close_known_issue_reminder, set_reminders_off

    def _mute(conn: sqlite3.Connection, key: str) -> None:
        set_reminders_off(conn, key, True)

    await asyncio.to_thread(_hitl_write, _mute, card_key)
    await asyncio.to_thread(close_known_issue_reminder, NOTIFY_WATCH_DIR, card_key)
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/known-issues/unmute/{card_key:path}")
async def unmute_known_issue(card_key: str) -> RedirectResponse:
    """Resume reminder cards for this Known Issue."""
    from utils.hitl.hitl_tracker import set_reminders_off

    def _unmute(conn: sqlite3.Connection, key: str) -> None:
        set_reminders_off(conn, key, False)

    await asyncio.to_thread(_hitl_write, _unmute, card_key)
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/dismiss-notification/{card_id}")
async def dismiss_notification(card_id: str) -> RedirectResponse:
    from config import HA_API_PORT, HA_API_TOKEN, HA_HOST
    from agents.ha_notification_manager import mark_notification_dismissed
    from utils.ha.ha_rest_client import HARestClient

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{card_id}.json"
    if json_path.exists() and _status(card_id, watch_dir) in ("PENDING", "APPROVED"):
        data = json.loads(json_path.read_text())
        ha_nid = data.get("payload", {}).get("ha_notification_id", "")
        if ha_nid:
            try:
                rest = HARestClient(HA_HOST, HA_API_PORT, HA_API_TOKEN)
                await rest.call_service(
                    "persistent_notification", "dismiss", {"notification_id": ha_nid}
                )
                mark_notification_dismissed(ha_nid, dismissed_by="user")
                (watch_dir / f"{card_id}.approved").touch()
            except Exception as exc:
                log.error(
                    "notification_dismiss_failed",
                    ha_notification_id=ha_nid,
                    error=str(exc),
                )
                return RedirectResponse(
                    url="/notifications?dismiss_error=1", status_code=303
                )
        else:
            (watch_dir / f"{card_id}.approved").touch()
    return RedirectResponse(url="/notifications", status_code=303)


@app.post("/notifications/keep/{card_id}")
async def notifications_keep(card_id: str) -> RedirectResponse:
    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{card_id}.json"
    if json_path.exists() and _status(card_id, watch_dir) == "PENDING":
        (watch_dir / f"{card_id}.rejected").touch()
    return RedirectResponse(url="/notifications", status_code=303)


def _load_backup_inventory() -> list[dict]:
    """Return backup_registry rows ordered newest-first for the dashboard tab."""
    try:
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT backup_slug, size_bytes, timestamp, location,"
                " deleted_from_ha_at, offloaded_at, name, ha_created_at"
                " FROM backup_registry ORDER BY COALESCE(ha_created_at, timestamp) DESC"
            ).fetchall()
    except Exception as exc:
        log.error("dashboard_db_query_failed", query="backup_registry", error=str(exc))
        return []

    now = time.time()
    result = []
    for (
        slug,
        size_bytes,
        ts,
        location,
        deleted_from_ha_at,
        offloaded_at,
        name,
        ha_created_at,
    ) in rows:
        # Prefer HA-reported creation time; fall back to when Pueo recorded the backup
        age_ref = ha_created_at or ts or now
        age_secs = now - age_ref
        age_days = age_secs / 86400
        age_str = f"{age_days:.0f}d" if age_days >= 1 else f"{age_days * 24:.0f}h"
        result.append(
            {
                "slug": slug,
                "name": name or slug,
                "size_mb": round((size_bytes or 0) / (1024 * 1024), 1),
                "age": age_str,
                "on_ha": deleted_from_ha_at is None,
                "on_pueo": location in ("both", "pueo"),
                "offloaded_at": offloaded_at,
                "deleted_from_ha_at": deleted_from_ha_at,
            }
        )
    return result


@app.get("/backups", response_class=HTMLResponse)
async def backups(request: Request) -> HTMLResponse:
    inventory = await asyncio.to_thread(_load_backup_inventory)
    return templates.TemplateResponse(
        request,
        "backups.html",
        {"inventory": inventory},
    )


@app.post("/backups/trigger")
async def trigger_backup_now() -> JSONResponse:
    """Run the full Pueo backup lifecycle and refresh the registry."""
    from agents.ha_agent_advanced import (
        enforce_ha_retention,
        execute_remote_backup,
        offload_backup_to_local,
        purge_local_backups,
        reconcile_backup_inventory,
        record_backup_slug,
    )
    from utils.ha.ssh_client import AsyncSSHClient

    ssh = AsyncSSHClient()
    try:
        await reconcile_backup_inventory(ssh_client=ssh)
        slug = await execute_remote_backup(ssh_client=ssh)
        record_backup_slug(slug)
        offloaded = await offload_backup_to_local(slug, ssh_client=ssh)
        await enforce_ha_retention(ssh_client=ssh)
        purge_local_backups()
        await reconcile_backup_inventory(ssh_client=ssh)
        return JSONResponse({"ok": True, "slug": slug, "offloaded": offloaded})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/backups/preflight")
async def run_backup_preflight() -> JSONResponse:
    """Run an on-demand update pre-flight: disk clearance and Supervisor status check."""
    from agents.ha_update_manager import run_update_preflight
    from utils.ha.ha_rest_client import HARestClient
    from utils.ha.ssh_client import AsyncSSHClient
    import config as _config

    ssh = AsyncSSHClient()
    rest = (
        HARestClient(_config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN)
        if _config.HA_API_TOKEN
        else None
    )
    try:
        result = await run_update_preflight(ssh_client=ssh, rest_client=rest)
        return JSONResponse(
            {
                "ok": True,
                "disk_before_gb": round(result.disk_before_gb, 2),
                "disk_after_gb": round(result.disk_after_gb, 2),
                "backups_purged_count": result.backups_purged_count,
                "disk_ok": result.disk_ok,
                "supervisor_status": result.supervisor_status,
                "problems": result.problems,
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/backups/sync")
async def sync_backup_inventory() -> JSONResponse:
    """Reconcile the local backup registry against HA and return a change summary."""
    from agents.ha_agent_advanced import reconcile_backup_inventory
    from utils.ha.ssh_client import AsyncSSHClient

    ssh = AsyncSSHClient()
    try:
        added, marked_deleted = await reconcile_backup_inventory(ssh_client=ssh)
        return JSONResponse(
            {"ok": True, "added": added, "marked_deleted": marked_deleted}
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.get("/resources", response_class=HTMLResponse)
async def resources_tab(request: Request) -> HTMLResponse:
    import time as _time

    import utils.disk.disk_usage as _du
    import utils.disk.memory_usage as _mu
    import utils.disk.host_health as _hh
    from config import HA_DISK_CRITICAL_GB, HA_DISK_WARN_GB, PUEO_LOCAL_MAX_GB
    from utils.disk.pueo_storage import measure_pueo_footprint

    breakdown = _du.get_disk_breakdown()
    mem_breakdown = _mu.get_memory_breakdown()
    host_health = _hh.get_host_health()
    age_seconds = None
    disk_warn = False
    disk_critical = False
    if breakdown is not None:
        age_seconds = int(_time.time() - breakdown.fetched_at)
        disk_warn = breakdown.disk_free_gb < HA_DISK_WARN_GB
        disk_critical = breakdown.disk_free_gb < HA_DISK_CRITICAL_GB

    try:
        pueo_footprint = await asyncio.to_thread(measure_pueo_footprint)
    except Exception:
        pueo_footprint = None

    return templates.TemplateResponse(
        request,
        "resources.html",
        {
            "breakdown": breakdown,
            "mem_breakdown": mem_breakdown,
            "host_health": host_health,
            "age_seconds": age_seconds,
            "disk_warn": disk_warn,
            "disk_critical": disk_critical,
            "pueo_footprint": pueo_footprint,
            "pueo_local_max_gb": PUEO_LOCAL_MAX_GB,
        },
    )


@app.get("/disk", response_class=HTMLResponse)
async def disk_redirect(request: Request) -> Response:
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/resources", status_code=301)


@app.post("/resources/queue-orphan-cleanup")
async def resources_queue_orphan_cleanup() -> JSONResponse:
    """Queue an approval card to clean up orphaned add-on data directories."""
    import config as _config
    from utils.hitl.card_types import CARD_TYPE_DISK_RECOVERY
    from utils.disk.disk_recovery import scan_orphaned_addon_dirs
    from utils.hitl.notify import get_notifier
    from utils.ha.ssh_client import AsyncSSHClient

    ssh = AsyncSSHClient(_config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH)
    try:
        orphans = await scan_orphaned_addon_dirs(ssh)
        if not orphans:
            return JSONResponse(
                {"ok": True, "message": "No orphaned directories found."}
            )
        total_bytes = sum(o.size_bytes for o in orphans)
        slugs = ", ".join(o.slug for o in orphans)
        notifier = get_notifier(_config.NOTIFY_WATCH_DIR)
        await notifier.send(
            subject="Pueo: orphaned add-on data cleanup requested",
            body=(
                f"Found {len(orphans)} orphaned add-on data directory(s) ({slugs}), "
                f"totalling ~{total_bytes // (1024 * 1024)} MB. "
                "Approve to delete them from the HA host."
            ),
            payload={
                "card_type": CARD_TYPE_DISK_RECOVERY,
                "type": "resource_alert",
                "severity": "INFO",
                "ranked_hitl_options": [
                    {
                        "name": "Remove orphaned app data directories",
                        "description": (
                            f"Delete leftover data directories for uninstalled apps: {slugs}."
                        ),
                        "estimated_savings": f"~{total_bytes // (1024 * 1024)} MB",
                        "risk": "LOW",
                        "action_key": "cleanup_orphaned_addon_dirs",
                        "orphaned_slugs": [
                            {
                                "slug": o.slug,
                                "paths": o.paths,
                                "size_display": o.size_display,
                            }
                            for o in orphans
                        ],
                    }
                ],
            },
        )
        return JSONResponse(
            {
                "ok": True,
                "message": f"Cleanup card queued for {len(orphans)} orphan(s).",
            }
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/resources/refresh")
async def resources_refresh() -> JSONResponse:
    import utils.disk.disk_usage as _du
    import utils.disk.memory_usage as _mu
    import utils.disk.host_health as _hh
    from utils.ha.ssh_client import AsyncSSHClient

    import config as _config

    ssh = AsyncSSHClient(_config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH)
    try:
        disk_bd, mem_bd, host_hth = await asyncio.gather(
            _du.fetch_disk_breakdown(ssh),
            _mu.fetch_memory_breakdown(ssh),
            _hh.fetch_host_health(ssh),
        )
        _du.update_disk_breakdown(disk_bd)
        _mu.update_memory_breakdown(mem_bd)
        _hh.update_host_health(host_hth)
        return JSONResponse({"ok": True})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/disk/refresh")
async def disk_refresh_redirect() -> Response:
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/resources/refresh", status_code=308)


def _load_notification_dashboard_data(
    watch_dir: Path,
    category_filter: str = "",
    severity_filter: str = "",
    sort_by: str = "first_seen_at",
) -> tuple[list[dict], list[dict]]:
    """Load notification_history rows enriched with approval card payload data.

    Returns (pending, history) where pending items have dismissed_at IS NULL.
    history contains all records (filtered and sorted).
    """
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM notification_history ORDER BY first_seen_at DESC"
            ).fetchall()
    except Exception as exc:
        log.error(
            "dashboard_db_query_failed", query="notification_history", error=str(exc)
        )
        return [], []

    records: list[dict] = []
    for row in rows:
        record: dict = dict(row)
        nid = record["notification_id"]
        card_id = f"notif_{nid}"
        json_path = watch_dir / f"{card_id}.json"
        record["card_id"] = card_id
        record["card_exists"] = json_path.exists()
        if json_path.exists():
            try:
                card_data = json.loads(json_path.read_text())
                payload = card_data.get("payload", {})
                record.setdefault(
                    "human_explanation", payload.get("human_explanation", "")
                )
                record.setdefault(
                    "recommended_action", payload.get("recommended_action", "")
                )
                record.setdefault(
                    "enriched_context", payload.get("enriched_context", {})
                )
                record.setdefault(
                    "original_message", payload.get("original_message", "")
                )
                record.setdefault("original_title", payload.get("original_title", ""))
                record.setdefault("ha_created_at", payload.get("ha_created_at"))
                record["episode_id"] = payload.get("episode_id", "")
                record["user_verdict"] = payload.get("user_verdict", "")
            except Exception:  # nosec B110 — skip malformed card JSON
                pass
        records.append(record)

    if category_filter:
        records = [r for r in records if r.get("category") == category_filter]
    if severity_filter:
        records = [r for r in records if r.get("severity") == severity_filter]

    valid_sorts = {"first_seen_at", "category", "severity"}
    sk = sort_by if sort_by in valid_sorts else "first_seen_at"
    records = sorted(
        records, key=lambda r: r.get(sk) or "", reverse=(sk == "first_seen_at")
    )

    pending = [r for r in records if not r.get("dismissed_at")]
    return pending, records


@app.get("/notifications", response_class=HTMLResponse)
async def notifications_tab(
    request: Request,
    category: str = Query(default=""),
    severity: str = Query(default=""),
    sort_by: str = Query(default="first_seen_at"),
) -> HTMLResponse:
    watch_dir = Path(NOTIFY_WATCH_DIR)
    watch_dir.mkdir(parents=True, exist_ok=True)
    pending, history = await asyncio.to_thread(
        _load_notification_dashboard_data,
        watch_dir,
        category,
        severity,
        sort_by,
    )
    return templates.TemplateResponse(
        request,
        "notifications.html",
        {
            "pending": pending,
            "history": history,
            "category_filter": category,
            "severity_filter": severity,
            "sort_by": sort_by,
        },
    )


@app.get("/timeline", response_class=HTMLResponse)
async def timeline(
    request: Request,
    page: int = Query(default=1, ge=1),
    level: str = Query(default=""),
    source: str = Query(default=""),
) -> HTMLResponse:
    from utils.core.timeline import count_timeline_events, load_timeline_events
    from config import TIMELINE_PAGE_SIZE

    offset = (page - 1) * TIMELINE_PAGE_SIZE
    events, total = await asyncio.gather(
        asyncio.to_thread(
            load_timeline_events, TIMELINE_PAGE_SIZE, offset, level, source
        ),
        asyncio.to_thread(count_timeline_events, level, source),
    )
    total_pages = max(1, (total + TIMELINE_PAGE_SIZE - 1) // TIMELINE_PAGE_SIZE)
    return templates.TemplateResponse(
        request,
        "timeline.html",
        {
            "events": events,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "level_filter": level,
            "source_filter": source,
        },
    )


@app.get("/timeline/{event_id}", response_class=HTMLResponse)
async def timeline_detail(request: Request, event_id: int) -> HTMLResponse:
    from fastapi.responses import Response as _Response
    from utils.core.timeline import get_timeline_event

    event = await asyncio.to_thread(get_timeline_event, event_id)
    if event is None:
        return _Response(content="Event not found", status_code=404)  # type: ignore[return-value]
    return templates.TemplateResponse(
        request,
        "timeline_detail.html",
        {"event": event},
    )


_HISTORY_MAX_AGE_DAYS = 30


def _load_history_cards(watch_dir: Path, type_filter: str = "") -> list[HITLRequest]:
    """Return non-pending cards from the last 30 days, newest first."""
    cutoff = int(time.time()) - _HISTORY_MAX_AGE_DAYS * 86400
    cards = [
        r
        for r in _load_all_cards(watch_dir)
        if r.status != "PENDING" and r.sent_at >= cutoff
    ]
    if type_filter:
        cards = [r for r in cards if r.payload.get("card_type", "") == type_filter]
    return sorted(cards, key=lambda r: r.sent_at, reverse=True)


@app.get("/history", response_class=HTMLResponse)
async def history(request: Request, type: str = Query(default="")) -> HTMLResponse:
    watch_dir = Path(NOTIFY_WATCH_DIR)
    watch_dir.mkdir(parents=True, exist_ok=True)
    cards = await asyncio.to_thread(_load_history_cards, watch_dir, type)
    return templates.TemplateResponse(
        request,
        "history.html",
        {"cards": cards, "type_filter": type, "total": len(cards)},
    )


@app.get("/history/{nid}", response_class=HTMLResponse)
async def history_detail(request: Request, nid: str) -> HTMLResponse:
    from fastapi.responses import Response as _Response

    watch_dir = Path(NOTIFY_WATCH_DIR)
    card_file = watch_dir / f"{nid}.json"
    if not card_file.exists():
        return _Response(content="Card not found", status_code=404)  # type: ignore[return-value]
    try:
        data = json.loads(await asyncio.to_thread(card_file.read_text))
    except Exception:  # nosec B110
        return _Response(content="Card not found", status_code=404)  # type: ignore[return-value]
    now = int(time.time())
    sent_at = int(data.get("sent_at", now))
    card = HITLRequest(
        notification_id=data.get("notification_id", nid),
        subject=str(data.get("subject", "")),
        body=str(data.get("body", "")),
        payload=data.get("payload", {}),
        sent_at=sent_at,
        status=_status(nid, watch_dir),
        elapsed_seconds=now - sent_at,
        in_progress=(watch_dir / f"{nid}.in_progress").exists(),
        fix_error=str(data.get("fix_error", "")),
        fix_error_at=int(data.get("fix_error_at", 0)),
    )
    return templates.TemplateResponse(
        request,
        "history_detail.html",
        {"card": card},
    )


def _load_routine_devices(db_path: str) -> list[dict]:
    """Return a list of {device_id, ts, source} dicts for the Settings routine table."""
    import sqlite3 as _sq

    from utils.ha.device_availability import _ROUTINE_PREFIX, load_snapshot

    try:
        with _sq.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT key, value FROM user_prefs WHERE key LIKE ?",
                (_ROUTINE_PREFIX + "%",),
            ).fetchall()
            snap = load_snapshot(conn)
    except Exception:  # nosec B110
        return []
    result = []
    for key, val in rows:
        device_id = key[len(_ROUTINE_PREFIX) :]
        try:
            meta = json.loads(val)
        except Exception:  # nosec B110
            meta = {}
        snap_entry = snap.get(device_id, {})
        result.append(
            {
                "device_id": device_id,
                "ts": meta.get("ts", 0),
                "source": meta.get("source", ""),
                "nid": meta.get("nid", ""),
                "name": snap_entry.get("name", device_id),
            }
        )
    return sorted(result, key=lambda d: d.get("name", ""))


def _build_companion_status(profile: Any, cfg: Any) -> list[Any]:
    """Return a list of companion dicts for the Settings UI companion card."""
    from utils.ha.companion_setup import COMPANION_DOMAINS

    unknown = profile is None
    unloaded: set[str] = set(getattr(profile, "hacs_unloaded_domains", None) or [])

    def _flag(attr: str, domain: str = "") -> str:
        if unknown:
            return "unknown"
        if getattr(profile, attr, False):
            return "active"
        if domain and domain in unloaded:
            return "downloaded_not_setup"
        return "not_installed"

    def _setup_url(domain: str, status: str) -> str | None:
        if domain in COMPANION_DOMAINS and status in (
            "not_installed",
            "downloaded_not_setup",
        ):
            return f"/companions/{domain}/setup"
        return None

    _spook_status = _flag("spook_installed", "spook")
    _advisor_status = _flag("upgrade_advisor_installed", "upgrade_advisor")
    companions = [
        {
            "name": "Spook",
            "slug": "spook",
            "status": _spook_status,
            "description": "Entity registry health — dead entity detection and automation health checks",
            "install_url": "https://spook.boo",
            "install_hint": "Install via HACS",
            "setup_url": _setup_url("spook", _spook_status),
        },
        {
            "name": "ha-upgrade-advisor",
            "slug": "upgrade_advisor",
            "status": _advisor_status,
            "description": "Breaking-change analysis before HA Core updates",
            "install_url": "https://github.com/brianegge/ha-upgrade-advisor",
            "install_hint": "Install via HACS",
            "setup_url": _setup_url("upgrade_advisor", _advisor_status),
        },
        {
            "name": "ai_agent_ha",
            "slug": "ai_agent_ha",
            "status": _flag("ai_agent_ha_installed"),
            "description": "LLM sidebar chat for HA; Pueo detects automations and state changes from it",
            "install_url": "https://github.com/sbenodiz/ai_agent_ha",
            "install_hint": "Install via HACS",
        },
        {
            "name": "HA Sentinel",
            "slug": "ha_sentinel",
            "status": _flag("sentinel_installed"),
            "description": "Real-time integration and device health monitoring via binary_sensor entities",
            "install_url": "https://github.com/GuiPoM/ha-sentinel",
            "install_hint": "Install via HACS",
        },
        {
            "name": "Battery Notes",
            "slug": "battery_notes",
            "status": _flag("battery_notes_installed"),
            "description": "Battery health tracking for HA devices",
            "install_url": "https://github.com/andrew-codechimp/HA-Battery-Notes",
            "install_hint": "Install via HACS",
        },
        {
            "name": "NetAlertX",
            "slug": "netalertx",
            "status": (
                "active" if getattr(cfg, "NETALERTX_ENABLED", False) else "disabled"
            ),
            "description": "Network device monitoring and ARP scanning",
            "install_url": None,
            "install_hint": "Enable netalertx.enabled in config.yaml",
        },
    ]
    return companions


def _build_settings_groups() -> list[dict]:
    """Return params grouped for rendering, with current config values attached."""
    import config as _config

    groups: dict[str, list[dict]] = {}
    for key, spec in _EDITABLE_PARAMS.items():
        group = spec["group"]
        if group not in groups:
            groups[group] = []
        groups[group].append(
            {
                "key": key,
                "value": getattr(_config, spec["config_attr"], ""),
                **spec,
            }
        )
    return [{"name": name, "params": params} for name, params in groups.items()]


@app.get("/settings", response_class=HTMLResponse)
async def settings_tab(request: Request) -> HTMLResponse:
    import os as _os

    import config as _config
    from utils.disk.hardware import (
        detect_local_hardware,
        list_ollama_models,
        recommend_model,
    )
    from utils.ha.ha_environment import load_environment_profile
    from utils.system.service import PLIST_TARGET, service_status

    profile, available, svc, ha_env_profile = await asyncio.gather(
        asyncio.to_thread(detect_local_hardware),
        asyncio.to_thread(list_ollama_models),
        asyncio.to_thread(service_status),
        asyncio.to_thread(load_environment_profile, _config.DB_PATH),
    )
    svc["plist_exists"] = PLIST_TARGET.exists()
    # Expose the current PID so the template can warn when Pueo is running outside
    # launchd and installing a service would start a colliding second copy.
    if not svc.get("error") and not svc.get("plist_exists"):
        svc["self_pid"] = _os.getpid()
    recommended = recommend_model(profile, available)

    from utils.system.sleep_guard import get_sleep_guard

    _sg = get_sleep_guard()
    if not _sg.supported():
        sleep_guard_status = "unsupported"
    elif _sg.is_active():
        sleep_guard_status = "active"
    else:
        sleep_guard_status = "inactive"

    routine_devices = await asyncio.to_thread(_load_routine_devices, _config.DB_PATH)

    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "groups": _build_settings_groups(),
            "companions": _build_companion_status(ha_env_profile, _config),
            "profile_available": ha_env_profile is not None,
            "service": svc,
            "api_key_set": bool(_config.ANTHROPIC_API_KEY),
            "sleep_guard_status": sleep_guard_status,
            "model_info": {
                "current": _config.OLLAMA_MODEL,
                "chip": profile.chip,
                "ram_gb": profile.ram_gb,
                "recommended": recommended,
                "available": [
                    {"name": m.name, "size_gb": m.size_gb, "has_tools": m.has_tools}
                    for m in sorted(available, key=lambda m: m.size_gb, reverse=True)
                ],
            },
            "routine_devices": routine_devices,
            "netalertx_enabled": bool(_config.NETALERTX_ENABLED),
        },
    )


@app.post("/companions/{domain}/setup")
async def companion_setup_card(domain: str, request: Request) -> RedirectResponse:
    """Create a CARD_TYPE_COMPANION_SETUP card for the given companion domain."""
    import config as _config
    from utils.ha.companion_setup import COMPANION_DOMAINS
    from utils.hitl.hitl_tracker import mark_card_sent, should_send_card
    from utils.hitl.notify import get_notifier

    if domain not in COMPANION_DOMAINS:
        raise HTTPException(
            status_code=400, detail=f"Unknown companion domain: {domain!r}"
        )

    # Fetch conversation agents for upgrade_advisor if a WS client is available.
    conversation_agents: list[dict] = []
    if domain == "upgrade_advisor":
        try:
            from utils.ha.ha_ws_client import HAWebSocketClient

            _ws = HAWebSocketClient(
                _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
            )
            conversation_agents = await _ws.list_conversation_agents()
        except Exception:  # nosec B110
            pass

    card_key = hacs_unloaded_card_key(domain)
    notifier = get_notifier(
        _config.NOTIFIER, _config.NOTIFY_URL, _config.NOTIFY_WATCH_DIR
    )
    await notifier.send(
        subject=f"Set up companion integration: {domain}",
        body=(
            f"Approve to install and configure the {domain} companion via HACS — "
            "Pueo will take a backup first."
        ),
        payload={
            "card_type": CARD_TYPE_COMPANION_SETUP,
            "suppression_key": card_key,
            "fingerprint": domain,
            "domain": domain,
            "conversation_agents": conversation_agents,
        },
    )

    def _mark(k: str = card_key) -> None:
        import sqlite3 as _sqlite3

        _domain = k.removeprefix("hacs_unloaded:")
        with _sqlite3.connect(_config.DB_PATH) as conn:
            if should_send_card(conn, k):
                mark_card_sent(
                    conn,
                    k,
                    CARD_TYPE_COMPANION_SETUP,
                    f"HACS integration not loaded: {_domain}",
                )

    await asyncio.to_thread(_mark)
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/setup/{nid}")
async def start_setup_investigation(nid: str) -> RedirectResponse:
    """Queue an integration setup investigation for the domain in the given card."""
    import config as _config
    from utils.agent.work_queue import PRIORITY_NORMAL, WorkItem, get_work_queue_or_none
    from utils.hitl.notify import get_notifier

    watch_dir = Path(NOTIFY_WATCH_DIR)
    json_path = watch_dir / f"{nid}.json"
    if not json_path.exists():
        raise HTTPException(status_code=404, detail="Card not found")
    data = json.loads(json_path.read_text())
    payload = data.get("payload", {})
    domain = payload.get("domain", "")
    if not domain:
        raise HTTPException(status_code=400, detail="Card has no domain")

    card_key = payload.get("suppression_key", hacs_unloaded_card_key(domain))
    notifier = get_notifier(
        _config.NOTIFIER, _config.NOTIFY_URL, _config.NOTIFY_WATCH_DIR
    )

    from utils.ha.integration_setup_investigation import run_setup_investigation

    _d = domain
    _ck = card_key
    _wq = get_work_queue_or_none()
    if _wq is not None:
        asyncio.create_task(
            _wq.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="setup_investigation",
                    description=f"Integration setup: {_d}",
                    dedup_key=f"setup:{_d}",
                    suppress_while_running=frozenset(),
                    coro_factory=lambda: run_setup_investigation(
                        domain=_d,
                        notifier=notifier,
                        db_path=_config.DB_PATH,
                        triggering_card_key=_ck,
                    ),
                )
            )
        )
    else:
        asyncio.create_task(
            run_setup_investigation(
                domain=_d,
                notifier=notifier,
                db_path=_config.DB_PATH,
                triggering_card_key=_ck,
            )
        )
    return RedirectResponse(url="/queue", status_code=303)


@app.post("/config")
async def update_config(req: ConfigUpdateRequest) -> JSONResponse:
    import config as _config
    import yaml as _yaml

    spec = _EDITABLE_PARAMS.get(req.key)
    if not spec:
        raise HTTPException(status_code=400, detail=f"Unknown config key: {req.key!r}")

    # Cast and validate value
    try:
        val_type = spec["val_type"]
        if val_type == "int":
            value: Any = int(req.value)
        elif val_type == "float":
            value = float(req.value)
        elif val_type == "bool":
            value = req.value.lower() in ("true", "1", "yes", "on")
        else:
            value = str(req.value)
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid value for {req.key}: {exc}"
        )

    if spec.get("min_val") is not None and value < spec["min_val"]:
        raise HTTPException(
            status_code=400, detail=f"{req.key} must be >= {spec['min_val']}"
        )
    if spec.get("max_val") is not None and value > spec["max_val"]:
        raise HTTPException(
            status_code=400, detail=f"{req.key} must be <= {spec['max_val']}"
        )
    if spec.get("options") and str(value) not in spec["options"]:
        raise HTTPException(
            status_code=400,
            detail=f"{req.key} must be one of {spec['options']}",
        )

    # Read → update → write config.yaml
    cfg_path = _config._config_path
    cfg: dict = {}
    if cfg_path.exists():
        cfg = _yaml.safe_load(cfg_path.read_text()) or {}

    section = spec["yaml_section"]
    if section not in cfg or not isinstance(cfg[section], dict):
        cfg[section] = {}
    cfg[section][spec["yaml_key"]] = value
    cfg_path.write_text(_yaml.dump(cfg, default_flow_style=False, allow_unicode=True))

    # Update in-memory module attribute (runtime params take effect immediately)
    setattr(_config, spec["config_attr"], value)

    # Sync debug global and log level when debug_level is toggled via Settings
    if req.key == "debug_level":
        global _debug_level_enabled
        _debug_level_enabled = int(_config.DEBUG_LEVEL)
        set_log_level("DEBUG" if _debug_level_enabled >= 1 else "INFO")
        templates.env.globals["debug_level_enabled"] = _debug_level_enabled >= 1

    # Apply or release the sleep guard immediately when toggled via Settings
    if req.key == "prevent_idle_sleep":
        from utils.system.sleep_guard import apply_sleep_policy

        await asyncio.to_thread(apply_sleep_policy, bool(value))

    # Emit SSE event so the browser can flash a confirmation
    try:
        from utils.agent.supervisor import publish_event

        publish_event(
            {"event_type": "config_saved", "key": req.key, "new_value": value}
        )
    except (
        Exception
    ):  # nosec B110 — SSE bus may not be running in one-shot mode  # pragma: no cover
        pass  # pragma: no cover

    return JSONResponse(
        {"ok": True, "restart_required": spec.get("restart_required", False)}
    )


@app.get("/model/status")
async def model_status() -> JSONResponse:
    """Return current model, hardware profile, available models, and recommendation."""
    import asyncio as _asyncio
    import config as _config
    from utils.disk.hardware import (
        detect_local_hardware,
        list_ollama_models,
        recommend_model,
    )

    profile = await _asyncio.to_thread(detect_local_hardware)
    available = await _asyncio.to_thread(list_ollama_models)
    recommended = recommend_model(profile, available)
    return JSONResponse(
        {
            "current_model": _config.OLLAMA_MODEL,
            "model_auto": _config.OLLAMA_MODEL_AUTO,
            "hardware": {
                "chip": profile.chip,
                "arch": profile.arch,
                "ram_gb": profile.ram_gb,
                "cpu_cores": profile.cpu_cores,
            },
            "available_models": [
                {
                    "name": m.name,
                    "size_gb": m.size_gb,
                    "has_tools": m.has_tools,
                }
                for m in sorted(available, key=lambda m: m.size_gb, reverse=True)
            ],
            "recommended": recommended,
        }
    )


@app.post("/model/switch")
async def model_switch(request: Request) -> JSONResponse:
    """Switch the active Ollama model. POST body: {model_name?: str}."""
    import asyncio as _asyncio
    import config as _config
    from utils.disk.hardware import (
        apply_model_selection,
        detect_local_hardware,
        list_ollama_models,
        recommend_model,
    )

    body = (
        await request.json()
        if request.headers.get("content-type", "").startswith("application/json")
        else {}
    )
    model_name: str | None = body.get("model_name") if body else None

    if model_name:
        available = await _asyncio.to_thread(list_ollama_models)
        names = [m.name for m in available]
        if model_name not in names:
            raise HTTPException(
                status_code=400,
                detail=f"Model {model_name!r} not installed. Available: {names}",
            )
        selected = model_name
    else:
        profile = await _asyncio.to_thread(detect_local_hardware)
        available = await _asyncio.to_thread(list_ollama_models)
        _candidate = recommend_model(profile, available)
        if _candidate is None:
            raise HTTPException(
                status_code=400,
                detail="No suitable tools-capable model found for this hardware.",
            )
        selected = _candidate

    previous = _config.OLLAMA_MODEL
    await _asyncio.to_thread(apply_model_selection, selected)
    return JSONResponse({"ok": True, "previous": previous, "model": selected})


@app.post("/model/refresh-cache")
async def model_refresh_cache() -> JSONResponse:
    """Re-query Ollama and update the model cache in SQLite."""
    import asyncio as _asyncio
    from agents.ha_agent_advanced import store_model_cache
    from utils.disk.hardware import list_ollama_models

    models = await _asyncio.to_thread(list_ollama_models)
    store_model_cache(
        [
            {
                "name": m.name,
                "size_gb": m.size_gb,
                "has_tools": m.has_tools,
                "context_length": m.context_length,
                "last_seen_at": m.last_seen_at,
            }
            for m in models
        ]
    )
    return JSONResponse(
        {
            "ok": True,
            "count": len(models),
            "models": [m.name for m in models],
        }
    )


@app.get("/loops/{loop_name}/sparkline")
async def loop_sparkline(
    loop_name: str, bucket_size: str = "1m", time_range: str = "1h"
) -> JSONResponse:
    """Return sparkline data for any stream-metrics loop."""
    if loop_name == "netalertx":
        from netalertx.log_monitor import get_netalertx_sparkline_data

        return JSONResponse(
            get_netalertx_sparkline_data(bucket_size=bucket_size, time_range=time_range)
        )
    from agents.ha_log_monitor import get_sparkline_data_for_loop

    data = await asyncio.to_thread(
        get_sparkline_data_for_loop,
        loop_name,
        bucket_size=bucket_size,
        time_range=time_range,
    )
    return JSONResponse(data)


@app.post("/loops/{loop_name}/pause")
async def loop_pause(loop_name: str) -> JSONResponse:
    from utils.agent.supervisor import get_supervisor_instance

    sv = get_supervisor_instance()
    if sv is None:
        raise HTTPException(status_code=503, detail="Supervisor not running")
    try:
        sv.pause(loop_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Loop {loop_name!r} not found")
    return JSONResponse({"ok": True})


@app.post("/loops/{loop_name}/resume")
async def loop_resume(loop_name: str) -> JSONResponse:
    from utils.agent.supervisor import get_supervisor_instance

    sv = get_supervisor_instance()
    if sv is None:
        raise HTTPException(status_code=503, detail="Supervisor not running")
    try:
        sv.resume(loop_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Loop {loop_name!r} not found")
    return JSONResponse({"ok": True})


@app.post("/loops/{loop_name}/run-now")
async def loop_run_now(loop_name: str) -> JSONResponse:
    from utils.agent.supervisor import get_supervisor_instance

    sv = get_supervisor_instance()
    if sv is None:
        raise HTTPException(status_code=503, detail="Supervisor not running")
    if loop_name in _WAKE_ONLY_LOOPS:
        # Sleep-first loops: wake() interrupts the sleep without cancelling the
        # coroutine.  run_now() would cancel it and the bootstrap guard would
        # immediately skip the work if collections are non-empty.
        sv.wake(loop_name)
    else:
        try:
            sv.run_now(loop_name)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Loop {loop_name!r} not found")
    log.info("loop_run_now", loop=loop_name)
    return JSONResponse({"ok": True})


@app.get("/service/status")
async def service_status_endpoint() -> JSONResponse:
    from utils.system.service import service_status

    return JSONResponse(await asyncio.to_thread(service_status))


@app.post("/service/install")
async def service_install() -> JSONResponse:
    from utils.system.service import install_service

    try:
        await asyncio.to_thread(install_service)
        return JSONResponse({"ok": True})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/service/restart")
async def service_restart_endpoint() -> JSONResponse:
    from utils.system.service import restart_service

    try:
        await asyncio.to_thread(restart_service)
        return JSONResponse({"ok": True})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/service/uninstall")
async def service_uninstall() -> JSONResponse:
    from utils.system.service import uninstall_service

    try:
        await asyncio.to_thread(uninstall_service)
        return JSONResponse({"ok": True})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/service/stop")
async def service_stop() -> JSONResponse:
    from utils.system.service import stop_service

    try:
        await asyncio.to_thread(stop_service)
        return JSONResponse({"ok": True})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/service/start")
async def service_start() -> JSONResponse:
    from utils.system.service import start_service

    try:
        await asyncio.to_thread(start_service)
        return JSONResponse({"ok": True})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# These loops sleep before their first work cycle (no immediate run on start).
# wake() interrupts the sleep; run_now() would cancel the coroutine and the
# restarted task would go straight back to sleep for the full interval.
_WAKE_ONLY_LOOPS: frozenset[str] = frozenset(
    {"rag_refresh", "repair_poll", "notification_poll"}
)

_PUEO_DIR = _get_dirs().resources_dir

# Module-level handle for an in-progress netalertx diagnose task.
_netalertx_diagnose_task: "asyncio.Task[None] | None" = None


@app.post("/netalertx/diagnose")
async def netalertx_diagnose() -> JSONResponse:
    global _netalertx_diagnose_task
    from utils.agent.supervisor import get_supervisor_instance

    sv = get_supervisor_instance()
    if sv is None:
        raise HTTPException(status_code=503, detail="Supervisor not running")

    if _netalertx_diagnose_task is not None and not _netalertx_diagnose_task.done():
        return JSONResponse({"ok": True, "already_running": True})

    from netalertx.one_shot_diagnose import run_diagnose

    _exec = sv._tool_executor
    knowledge_store = getattr(_exec, "_knowledge_store", None)
    rest_client = getattr(_exec, "_rest_client", None)
    ws_client = getattr(_exec, "_ws_client", None)
    ha_profile = getattr(_exec, "_ha_profile", None)

    _netalertx_diagnose_task = asyncio.create_task(
        run_diagnose(
            knowledge_store=knowledge_store,
            rest_client=rest_client,
            ws_client=ws_client,
            ha_profile=ha_profile,
        )
    )
    return JSONResponse({"ok": True})


# ── Network links ─────────────────────────────────────────────────────────────


def _network_links_nax_client(cfg: Any) -> Any:
    """Build a NetAlertX API client from config (base URL + token, #1352)."""
    from netalertx.api_client import NetAlertXAPIClient  # type: ignore[import-not-found]

    return NetAlertXAPIClient(
        f"http://{cfg.NETALERTX_HOST}:{cfg.NETALERTX_API_PORT}",
        cfg.NETALERTX_API_TOKEN,
    )


async def _load_network_links_full(
    db_path: str,
    show_all: bool = False,
    nax_client: Any = None,
    ws_client: Any = None,
    ssh_client: Any = None,
) -> dict:
    """Fetch HA device registry + NetAlertX devices and build the page context.

    Row ``method`` values: ``manual`` (user link), ``mac`` / ``ip`` /
    ``config_entry`` (auto-matched), ``not_in_netalertx`` (has a MAC/IP that
    NetAlertX has never seen), ``none`` (no network identifiers; only listed
    when ``show_all``).  Fetch failures are logged and reported in ``errors``
    instead of being rendered as an empty inventory (#1352).
    """
    import config as _config
    from utils.ha.network_identity import (
        candidates_for_device,
        load_config_entry_hosts,
        load_manual_links,
        match_netalertx,
    )

    nax_enabled: bool = bool(_config.NETALERTX_ENABLED)
    ctx: dict = {
        "netalertx_enabled": nax_enabled,
        "nax_ready": False,
        "devices": [],
        "nax_devices": [],
        "errors": [],
        "show_all": show_all,
        "hidden_count": 0,
    }
    if not nax_enabled:
        return ctx

    if not _config.NETALERTX_API_TOKEN:
        return ctx
    ctx["nax_ready"] = True

    _nax = nax_client or _network_links_nax_client(_config)
    nax_raw: list[dict] = []
    try:
        nax_raw = await _nax.get_devices()
    except Exception as exc:
        log.warning("network_links_netalertx_fetch_failed", error=str(exc))
        ctx["errors"].append(f"Could not read NetAlertX devices: {exc}")

    nax_by_mac: dict[str, dict] = {}
    nax_devices_for_picker = []
    for d in nax_raw:
        mac = (d.get("devMac") or "").lower()
        if not mac:
            continue
        nax_by_mac[mac] = d
        nax_devices_for_picker.append(
            {
                "mac": mac,
                "label": (
                    f"{d.get('devName') or d.get('devAlias') or '(unnamed)'}"
                    f" — {d.get('devLastIP') or '?'}"
                    f" — {mac.upper()}"
                ),
            }
        )
    nax_devices_for_picker.sort(key=lambda x: x["label"])
    ctx["nax_devices"] = nax_devices_for_picker

    manual_links = await asyncio.to_thread(load_manual_links, db_path)

    dev_reg: list[dict] = []
    entry_domain: dict[str, str] = {}
    host_by_entry: dict[str, str] = {}
    try:
        if ws_client is None:
            from utils.ha.ha_ws_client import HAWebSocketClient

            ws_client = HAWebSocketClient(
                _config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN
            )
        dev_reg = await ws_client.get_device_registry()
        config_entries = await ws_client.get_all_config_entries()
        entry_domain = {e["entry_id"]: e.get("domain", "") for e in config_entries}
    except Exception as exc:
        log.warning("network_links_ha_registry_failed", error=str(exc))
        ctx["errors"].append(f"Could not read the HA device registry: {exc}")

    if ssh_client is None:
        from utils.ha.ssh_client import AsyncSSHClient

        ssh_client = AsyncSSHClient(
            _config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH
        )
    # load_config_entry_hosts returns {} on any error (config-entry IPs are a
    # fallback match source only).
    host_by_entry = await load_config_entry_hosts(ssh_client)

    rows = []
    hidden = 0
    for dev in dev_reg:
        device_id = dev.get("id", "")
        if not device_id:
            continue
        cands = candidates_for_device(dev, host_by_entry, manual_links)
        manual_mac = manual_links.get(device_id, "").lower()

        if manual_mac:
            method = "manual"
            nax_match = nax_by_mac.get(manual_mac)
        else:
            nax_match, method = match_netalertx(cands, nax_raw)
            if nax_match is None:
                method = "not_in_netalertx" if cands else "none"

        if method == "none" and not show_all:
            hidden += 1
            continue

        integration = ""
        for entry_id in dev.get("config_entries") or []:
            dom = entry_domain.get(entry_id, "")
            if dom:
                integration = dom
                break

        rows.append(
            {
                "device_id": device_id,
                "name": dev.get("name_by_user") or dev.get("name") or device_id,
                "model": dev.get("model") or "",
                "integration": integration,
                "method": method,
                "nax_mac": (
                    manual_mac
                    or ((nax_match.get("devMac") or "").lower() if nax_match else "")
                ),
                "nax_name": (
                    (nax_match.get("devName") or nax_match.get("devAlias") or "")
                    if nax_match
                    else ""
                ),
                "identifiers": ", ".join(v for k, v in cands if k != "manual"),
            }
        )

    _order = {"not_in_netalertx": 0, "none": 1}
    rows.sort(key=lambda r: (_order.get(r["method"], 2), r["name"].lower()))
    ctx["devices"] = rows
    ctx["hidden_count"] = hidden
    return ctx


def _network_links_summary(ctx: dict) -> dict:
    """Count rows by mapping state for the Settings block."""
    counts = {"linked": 0, "matched": 0, "not_in_netalertx": 0}
    for r in ctx.get("devices", []):
        m = r["method"]
        if m == "manual":
            counts["linked"] += 1
        elif m in ("mac", "ip", "config_entry"):
            counts["matched"] += 1
        elif m == "not_in_netalertx":
            counts["not_in_netalertx"] += 1
    return {
        "enabled": ctx.get("netalertx_enabled", False),
        "ready": ctx.get("nax_ready", False),
        "errors": ctx.get("errors", []),
        **counts,
    }


@app.get("/network-links", response_class=HTMLResponse)
async def network_links_page(request: Request, show_all: int = 0) -> HTMLResponse:
    import config as _config

    ctx = await _load_network_links_full(_config.DB_PATH, show_all=bool(show_all))
    return templates.TemplateResponse(request, "network_links.html", ctx)


@app.get("/network-links/summary")
async def network_links_summary() -> JSONResponse:
    import config as _config

    ctx = await _load_network_links_full(_config.DB_PATH)
    return JSONResponse(_network_links_summary(ctx))


@app.post("/network-links/save")
async def network_links_save(
    device_id: str = Form(...),
    mac: str = Form(...),
) -> JSONResponse:
    import config as _config

    mac = mac.strip().lower()
    if not device_id or not mac:
        return JSONResponse(
            {"ok": False, "error": "missing parameters"}, status_code=400
        )

    def _save(did: str = device_id, m: str = mac) -> None:
        import sqlite3 as _sqlite3

        with _sqlite3.connect(_config.DB_PATH) as conn:
            conn.execute(
                "INSERT INTO user_prefs(key, value) VALUES(?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"netalertx:link:{did}", m),
            )

    await asyncio.to_thread(_save)
    log.info("network_link_saved", device_id=device_id, mac=mac)
    return JSONResponse({"ok": True})


@app.post("/network-links/unlink")
async def network_links_unlink(
    device_id: str = Form(...),
) -> JSONResponse:
    import config as _config

    if not device_id:
        return JSONResponse(
            {"ok": False, "error": "missing device_id"}, status_code=400
        )

    def _delete(did: str = device_id) -> None:
        import sqlite3 as _sqlite3

        with _sqlite3.connect(_config.DB_PATH) as conn:
            conn.execute(
                "DELETE FROM user_prefs WHERE key=?",
                (f"netalertx:link:{did}",),
            )

    await asyncio.to_thread(_delete)
    log.info("network_link_removed", device_id=device_id)
    return JSONResponse({"ok": True})


# ── Chat routes ───────────────────────────────────────────────────────────────


def _load_chat_sessions() -> list[dict]:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT s.id, s.created_at, s.title, s.debug_log_path,"
                " COUNT(m.id) AS message_count"
                " FROM chat_sessions s"
                " LEFT JOIN chat_messages m ON m.session_id = s.id"
                " GROUP BY s.id ORDER BY s.created_at DESC"
            ).fetchall()
    except Exception as exc:
        log.error("dashboard_db_query_failed", query="chat_sessions", error=str(exc))
        return []
    return [dict(r) for r in rows]


@app.get("/chat", response_class=HTMLResponse)
async def chat_tab(request: Request) -> HTMLResponse:
    sessions = await asyncio.to_thread(_load_chat_sessions)
    return templates.TemplateResponse(
        request, "chat.html", {"sessions": sessions, "dev_mode": DEVELOPMENT_MODE}
    )


@app.get("/chat/sessions")
async def chat_sessions() -> JSONResponse:
    return JSONResponse(await asyncio.to_thread(_load_chat_sessions))


def _load_chat_messages(session_id: int) -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT role, content, tool_calls_json, ts"
            " FROM chat_messages WHERE session_id = ? ORDER BY ts ASC",
            (session_id,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/chat/sessions/{session_id}/messages")
async def chat_session_messages(session_id: int) -> JSONResponse:
    try:
        rows = await asyncio.to_thread(_load_chat_messages, session_id)
    except Exception:
        return JSONResponse([])
    return JSONResponse(rows)


def _delete_chat_session_db(session_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM chat_sessions WHERE id = ?", (session_id,))


@app.delete("/chat/sessions/{session_id}")
async def delete_chat_session(session_id: int) -> Response:
    try:
        await asyncio.to_thread(_delete_chat_session_db, session_id)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return Response(status_code=204)


@app.post("/api/debug-mode")
async def set_debug_mode(body: DebugModeRequest) -> JSONResponse:
    """Toggle debug level at runtime (no restart required)."""
    global _debug_level_enabled
    if body.level >= 0:
        _debug_level_enabled = body.level
    elif body.verbose:
        _debug_level_enabled = 2
    elif body.enabled:
        _debug_level_enabled = 1
    else:
        _debug_level_enabled = 0
    set_log_level("DEBUG" if _debug_level_enabled >= 1 else "INFO")
    templates.env.globals["debug_level_enabled"] = _debug_level_enabled >= 1
    return JSONResponse(
        {
            "enabled": _debug_level_enabled >= 1,
            "verbose": _debug_level_enabled >= 2,
            "level": _debug_level_enabled,
        }
    )


@app.get("/api/debug-mode")
async def get_debug_mode() -> JSONResponse:
    """Return current debug level state."""
    return JSONResponse(
        {
            "enabled": _debug_level_enabled >= 1,
            "verbose": _debug_level_enabled >= 2,
            "level": _debug_level_enabled,
        }
    )


@app.get("/debug-episodes/{ep_dir}/{filename:path}")
async def serve_debug_episode(ep_dir: str, filename: str) -> Response:
    """Serve debug episode files for both chat sessions and repair episodes."""
    if _debug_level_enabled < 1:
        raise HTTPException(status_code=404, detail="Debug mode is off")
    import re

    if not re.match(r"^[a-zA-Z0-9_-]+$", ep_dir):
        raise HTTPException(status_code=400, detail="Invalid episode directory")
    safe_filename = Path(filename).name
    file_path = _get_dirs().data_dir / "debug_episodes" / ep_dir / safe_filename
    if not await asyncio.to_thread(file_path.is_file):
        raise HTTPException(status_code=404, detail="Episode file not found")
    content = await asyncio.to_thread(file_path.read_bytes)
    return Response(content=content, media_type=_debug_file_media_type(safe_filename))


def _debug_file_media_type(filename: str) -> str:
    """Content type for a debug episode file (legacy side files included)."""
    suffix = Path(filename).suffix.lower()
    if suffix == ".json":
        return "application/json"
    if suffix == ".txt":
        return "text/plain; charset=utf-8"
    return "text/html; charset=utf-8"


@app.get("/chat/events")
async def chat_sse_events() -> StreamingResponse:
    """SSE stream for chat progress: chat_thinking, chat_done, chat_error."""
    from utils.agent.supervisor import subscribe_chat, unsubscribe_chat

    async def event_stream():
        q = subscribe_chat()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=30)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            unsubscribe_chat(q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class ChatMessageRequest(BaseModel):
    session_id: int | None = None
    message: str


@app.post("/chat/message")
async def post_chat_message(req: ChatMessageRequest) -> JSONResponse:
    """Accept a user message, persist it, and dispatch an async agent loop."""
    session_id = req.session_id
    message = req.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="message is required")

    def _persist_message(sid: int | None, msg: str) -> tuple[int, list[dict]]:
        with sqlite3.connect(DB_PATH) as conn:
            if sid is None:
                cur = conn.execute(
                    "INSERT INTO chat_sessions (created_at, title) VALUES (?, ?)",
                    (time.time(), msg[:60]),
                )
                sid = cur.lastrowid
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, ts)"
                " VALUES (?, ?, ?, ?)",
                (sid, "user", msg, time.time()),
            )
            history = conn.execute(
                "SELECT role, content, ts FROM chat_messages"
                " WHERE session_id = ? ORDER BY ts ASC",
                (sid,),
            ).fetchall()
        return sid, [  # type: ignore[return-value]
            {"role": r, "content": c, "ts": t} for r, c, t in history
        ]

    try:
        session_id, history = await asyncio.to_thread(
            _persist_message, session_id, message
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    if session_id is None:
        raise HTTPException(status_code=500, detail="session creation failed")
    prior = history[:-1]
    from utils.agent.work_queue import PRIORITY_NORMAL, WorkItem, get_work_queue_or_none

    _sid = session_id
    _msg = message
    _prior = prior
    _wq = get_work_queue_or_none()
    if _wq is not None:
        asyncio.create_task(
            _wq.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="chat",
                    description=f"Chat session {_sid}",
                    dedup_key="chat",
                    suppress_while_running=frozenset(),
                    coro_factory=lambda: _run_chat_loop(_sid, _msg, _prior),
                )
            )
        )
    else:
        asyncio.create_task(_run_chat_loop(_sid, _msg, _prior))
    return JSONResponse({"session_id": session_id}, status_code=202)


_REDACTED_ARG_KEYS = frozenset({"key", "token", "password", "secret", "credential"})


def _sanitize_args_preview(args: dict) -> str:
    parts = []
    for k, v in args.items():
        if any(r in k.lower() for r in _REDACTED_ARG_KEYS):
            parts.append(f"{k}=***")
        else:
            parts.append(f"{k}={str(v)[:40]}")
    preview = ", ".join(parts)
    return preview[:120] if len(preview) > 120 else preview


async def _pre_inject_chat_context(
    message: str,
    executor: Any,
) -> str:
    """Pre-call recall and prepend memories to the user message (chat-specific).

    query_knowledge injection is handled by AgentLoop._pre_inject_knowledge when
    a knowledge_store is passed to the constructor.  Only recall (persistent chat
    memory) is done here since it is specific to the chat session flow.
    Best-effort — any failure or empty result returns the original message unchanged.
    """
    from utils.agent.tool_registry import ToolCall
    import paths as _paths

    blocks: list[str] = []

    # Always inject runtime directory paths so the agent knows where to find
    # live data (hitl cards, SQLite DB, logs) vs the repo source checkout.
    try:
        dirs = _paths.get_dirs()
        hitl_dir = dirs.state_dir / "hitl"
        db_path = dirs.state_dir / "ha_agent_state.db"
        blocks.append(
            "[Pueo runtime directories on this machine]\n"
            f"  hitl cards:  {hitl_dir}\n"
            f"  SQLite DB:   {db_path}\n"
            f"  logs:        {dirs.log_dir}\n"
            f"  cache:       {dirs.cache_dir}\n"
            f"  data:        {dirs.data_dir}\n"
            "(Source code lives in the working directory, not these paths.)"
        )
    except Exception:  # nosec B110
        pass

    try:
        r = await executor.execute(
            ToolCall(name="recall", arguments={"query": message})
        )
        if (
            r.success
            and r.output
            and "No memories" not in r.output
            and "Nothing found" not in r.output
        ):
            blocks.append(f"Relevant memories:\n{r.output}")
    except Exception:  # nosec B110
        pass
    if not blocks:
        return message
    context = "\n\n".join(blocks)
    return f"{context}\n\n---\nUser question: {message}"


def _persist_chat_results(session_id: int, result: Any, summary: str) -> None:
    """Sync helper: write all tool-call steps and final assistant message to DB."""
    with sqlite3.connect(DB_PATH) as conn:
        for step in result.steps:
            if step.tool_call.name == "finish_chat":
                continue
            conn.execute(
                "INSERT INTO chat_messages"
                " (session_id, role, content, tool_calls_json, ts)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    session_id,
                    "assistant",
                    "",
                    json.dumps(
                        [
                            {
                                "name": step.tool_call.name,
                                "arguments": step.tool_call.arguments,
                            }
                        ]
                    ),
                    step.timestamp,
                ),
            )
            output = (step.tool_result.output or step.tool_result.error or "")[:4000]
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, ts)"
                " VALUES (?, ?, ?, ?)",
                (session_id, "tool", output, step.timestamp + 0.0005),
            )
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, ts)"
            " VALUES (?, ?, ?, ?)",
            (session_id, "assistant", summary, time.time()),
        )


def _chat_episode_meta(
    loop_meta: dict[str, Any],
    *,
    session_id: int,
    outcome: str,
    model: str,
    agent_episode_id: str | None,
) -> dict[str, Any]:
    """Debug episode meta for a chat turn: the loop's v2 meta, chat-keyed."""
    meta: dict[str, Any] = dict(loop_meta or {})
    meta.setdefault("model", model)
    meta.setdefault("provider", "local")
    meta.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
    meta.update(
        {
            "session_id": session_id,
            "outcome": outcome,
            "trigger": "chat",
            "session_type": "chat",
            "agent_episode_id": agent_episode_id or "",
        }
    )
    return meta


# Prior chat turns older than this are labelled as historical (#1412).
_CHAT_TURN_STALE_SECONDS = 3600


def _age_label_prior_turns(history: list[dict], now: float) -> list[dict]:
    """Return prior user/assistant turns, prefixing old ones with their age.

    A chat session can span days. Replayed unlabelled, a week-old finding
    (e.g. an error that has since been fixed) reads as current, so the model
    restates it (#1412).
    """
    from utils.core.timefmt import format_age

    out: list[dict] = []
    for m in history:
        if m.get("role") not in ("user", "assistant"):
            continue
        content = m.get("content") or ""
        ts = m.get("ts")
        if isinstance(ts, (int, float)) and now - ts > _CHAT_TURN_STALE_SECONDS:
            content = (
                f"[{format_age(ts, now)} — historical, may be outdated; "
                f"re-check live state before restating]\n{content}"
            )
        out.append({"role": m["role"], "content": content})
    return out


async def _run_chat_loop(
    session_id: int,
    message: str,
    history: list[dict],
) -> None:
    """Run one AgentLoop turn for a chat session and publish SSE progress events."""
    from config import (
        AUTONOMY_LEVEL,
        HA_API_PORT,
        HA_API_TOKEN,
        HA_HOST,
        HA_USER,
        NETALERTX_API_PORT,
        NETALERTX_API_TOKEN,
        NETALERTX_HOST,
        NOTIFIER,
        NOTIFY_URL,
        NOTIFY_WATCH_DIR,
        SSH_KEY_PATH,
    )
    from utils.agent.agent_loop import AgentLoop
    from utils.agent.autonomy import AutonomyGate
    from utils.hitl.notify import get_notifier
    from utils.llm.llm_factory import make_llm_client
    from utils.agent.supervisor import (
        decrement_active_chat,
        get_supervisor_instance,
        increment_active_chat,
        make_activity_timeline_callback,
        publish_chat_event,
    )
    from utils.agent.tool_executor import ToolExecutor
    from utils.agent.tool_registry import AgentStep, ToolCall, build_chat_tool_registry

    increment_active_chat()
    sv = get_supervisor_instance()
    executor: ToolExecutor
    if (
        sv is not None
        and hasattr(sv, "_tool_executor")
        and sv._tool_executor is not None
    ):
        executor = sv._tool_executor
    else:
        from interfaces import SSHClientProtocol

        ssh: SSHClientProtocol
        try:
            from utils.ha.ssh_client import AsyncSSHClient

            ssh = AsyncSSHClient(HA_HOST, HA_USER, SSH_KEY_PATH)
        except Exception:
            from utils.ha.ssh_client import FakeSSHClient

            ssh = FakeSSHClient()
        gate = AutonomyGate(AUTONOMY_LEVEL)
        notifier = get_notifier(NOTIFIER, NOTIFY_URL, NOTIFY_WATCH_DIR)
        _rest = None
        if HA_API_TOKEN:
            from utils.ha.ha_rest_client import HARestClient as _HARestClient

            _rest = _HARestClient(HA_HOST, HA_API_PORT, HA_API_TOKEN)
        _nax = None
        if NETALERTX_HOST:
            from netalertx.api_client import NetAlertXAPIClient as _NAXAPI

            _nax = _NAXAPI(
                f"http://{NETALERTX_HOST}:{NETALERTX_API_PORT}",
                NETALERTX_API_TOKEN,
            )
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=gate,
            notifier=notifier,
            ha_rest_client=_rest,
            netalertx_api_client=_nax,
        )

    async def on_pre_step(tool_call: ToolCall) -> None:
        publish_chat_event(
            {
                "event_type": "chat_pre_step",
                "session_id": session_id,
                "tool": tool_call.name,
                "args_preview": _sanitize_args_preview(tool_call.arguments),
            }
        )

    def on_step(step: AgentStep) -> None:
        publish_chat_event(
            {
                "event_type": "chat_thinking",
                "session_id": session_id,
                "tool": step.tool_call.name,
                "step": step.step_number,
            }
        )
        output_summary = (step.tool_result.output or step.tool_result.error or "")[:300]
        publish_chat_event(
            {
                "event_type": "chat_step_result",
                "session_id": session_id,
                "tool": step.tool_call.name,
                "step": step.step_number,
                "output_summary": output_summary,
                "success": step.tool_result.success,
            }
        )

    # Pass prior turns as structured messages so the model has proper
    # multi-turn context rather than a flattened text block.
    prior_messages = _age_label_prior_turns(history, time.time())

    def _store_pre_inject(content: str) -> None:
        with sqlite3.connect(DB_PATH) as _c:
            _c.execute(
                "INSERT INTO chat_messages (session_id, role, content, ts)"
                " VALUES (?, ?, ?, ?)",
                (session_id, "pre_inject", content[:2000], time.time()),
            )

    log.info(
        "chat_session_start",
        session_id=session_id,
        message_preview=message[:200],
        history_turns=len(prior_messages),
    )
    try:
        try:
            from utils.agent.supervisor import (
                clear_llm_active as _clr_llm,
                set_llm_active as _set_llm,
            )

            def _on_chat_llm_start(model: str, trigger: str) -> None:
                _set_llm("chat", model)

            def _on_chat_llm_done(model: str, latency_ms: float) -> None:
                _clr_llm("chat")

        except Exception:  # nosec B110
            _on_chat_llm_start = None  # type: ignore[assignment]
            _on_chat_llm_done = None  # type: ignore[assignment]

        from utils.core.prompts import load_agent_prompt as _lap

        agent_loop = AgentLoop(
            llm_client=make_llm_client(),
            tool_executor=executor,
            tool_registry=build_chat_tool_registry(),
            system_prompt=_lap("chat", "finish_chat"),
            terminal_tool_name="finish_chat",
            max_tool_calls=20,
            max_wall_seconds=AGENT_MAX_WALL_SECONDS,
            trigger="manual",
            activity_type="chat",
            step_callback=on_step,
            pre_step_callback=on_pre_step,
            timeline_callback=make_activity_timeline_callback(
                "chat", trigger="Chat session"
            ),
            knowledge_store=getattr(executor, "_knowledge_store", None),
            context_inject_callback=_store_pre_inject,
            db_path=DB_PATH,
            on_llm_call_start=_on_chat_llm_start,
            on_llm_call_done=_on_chat_llm_done,
            capture_llm=_debug_level_enabled >= 1,
        )
        enriched_message = await _pre_inject_chat_context(message, executor)
        if prior_messages:
            enriched_message = (
                "[PRIOR INVESTIGATION IN HISTORY]\n"
                "This conversation's history already contains tool results and evidence "
                "gathered in previous turns. Before calling any tools to gather data you "
                "may already have, check the history above for existing reads, entity "
                "states, log excerpts, and diagnostics.\n\n"
            ) + enriched_message
        if enriched_message != message:
            await asyncio.to_thread(_store_pre_inject, enriched_message)
        from utils.knowledge.runbook_signature import sig_chat

        result = await agent_loop.run(
            enriched_message,
            initial_messages=prior_messages or None,
            signature=sig_chat(None),
        )

        summary = result.episode_stub.get("summary", "") if result.episode_stub else ""
        if not summary:
            for step in reversed(result.steps):
                if step.tool_call.name == "finish_chat":
                    summary = step.tool_call.arguments.get("summary", "")
                    break
        if not summary:
            # Build a partial-findings summary from accumulated steps.
            # Handles both "exhausted" and "stuck" outcomes without an extra LLM call.
            evidence_parts = []
            for step in result.steps:
                out = (step.tool_result.output or "").strip()
                if out and step.tool_call.name not in ("recall",):
                    snippet = out[:300].rstrip()
                    evidence_parts.append(f"**{step.tool_call.name}**: {snippet}")
            if evidence_parts:
                findings = "\n\n".join(evidence_parts[-4:])
                summary = (
                    f"I ran out of budget ({len(result.steps)} tool calls, "
                    f"outcome: {result.outcome}) before completing my investigation. "
                    f"Here is what I found:\n\n{findings}\n\n"
                    "_(Ask again and I'll build on this context to finish the answer.)_"
                )
            else:
                summary = (
                    f"I ran into a problem ({result.outcome}) and could not complete "
                    "my investigation. Please try again."
                )

        await asyncio.to_thread(_persist_chat_results, session_id, result, summary)

        debug_log_path: str | None = None
        if _debug_level_enabled >= 1 and result.llm_captures:
            try:
                from utils.debug.episode_writer import write_episode_html

                episode_dir = (
                    _get_dirs().data_dir / "debug_episodes" / f"session_{session_id}"
                )
                _session_meta = _chat_episode_meta(
                    result.debug_session_meta,
                    session_id=session_id,
                    outcome=result.outcome,
                    model=agent_loop._model,
                    agent_episode_id=result.episode_id,
                )
                # Full turn: prior history, the user message and every
                # assistant / tool reply produced this turn (schema v2).
                _conv = list(result.debug_messages) or (
                    [
                        {"role": m.get("role"), "content": m.get("content")}
                        for m in prior_messages
                    ]
                    + [{"role": "user", "content": message}]
                )
                await asyncio.to_thread(
                    write_episode_html,
                    episode_dir,
                    _session_meta,
                    result.llm_captures,
                    _conv,
                    list(result.tool_call_records),
                )
                debug_log_path = str(episode_dir)

                def _update_debug_log_path(sid: int, path: str) -> None:
                    with sqlite3.connect(DB_PATH) as _c:
                        _c.execute(
                            "UPDATE chat_sessions SET debug_log_path = ? WHERE id = ?",
                            (path, sid),
                        )

                await asyncio.to_thread(
                    _update_debug_log_path, session_id, debug_log_path
                )
            except Exception as _exc:
                log.error("debug_episode_write_failed", error=str(_exc))

        _finish_chat_called = any(
            s.tool_call.name == "finish_chat" for s in result.steps
        )
        log.info(
            "chat_session_complete",
            session_id=session_id,
            outcome=result.outcome,
            steps=len(result.steps),
            finish_chat_called=_finish_chat_called,
            debug_episode=debug_log_path is not None,
        )
        publish_chat_event(
            {
                "event_type": "chat_done",
                "session_id": session_id,
                "content": summary,
                "episode_id": result.episode_id or "",
                "top_sig": result.top_retrieved_signature or "",
            }
        )
    except Exception as exc:
        log.error(
            "chat_session_error", session_id=session_id, error=str(exc), exc_info=True
        )
        publish_chat_event(
            {
                "event_type": "chat_error",
                "session_id": session_id,
                "error": str(exc),
            }
        )
    finally:
        decrement_active_chat()


def _load_episode_rows() -> list[Any]:
    """Every debug episode folder joined with session_outcomes (sync)."""
    from utils.debug.episode_list import join_session_outcomes, scan_episode_dirs

    rows = scan_episode_dirs(_get_dirs().data_dir / "debug_episodes")
    return join_session_outcomes(rows, DB_PATH)


@app.get("/episodes", response_class=HTMLResponse)
async def episodes_tab(
    request: Request,
    session_type: str = Query(default=""),
    outcome: str = Query(default=""),
) -> HTMLResponse:
    """All debug episodes (every outcome), newest first, each linking to
    ``/episodes/{id}``."""
    import config as _config

    if _debug_level_enabled < 1 and not _config.DEVELOPMENT_MODE:
        raise HTTPException(
            status_code=404,
            detail="Episodes requires debug_level >= 1 or development_mode: true",
        )
    from utils.debug.episode_list import filter_rows, format_started, outcome_options

    all_rows = await asyncio.to_thread(_load_episode_rows)
    rows = filter_rows(all_rows, outcome=outcome, session_type=session_type)
    return templates.TemplateResponse(
        request,
        "episodes.html",
        {
            "rows": rows,
            "total": len(all_rows),
            "started": {r.folder: format_started(r) for r in rows},
            "outcome_options": outcome_options(all_rows),
            "session_types": sorted({r.session_type for r in all_rows}),
            "filter_session_type": session_type,
            "filter_outcome": outcome,
        },
    )


@app.get("/episodes/export")
async def export_episodes(
    since: str = Query(default=""),
) -> StreamingResponse:
    """Return anonymized YAML of all episodes (optionally filtered by --since date)."""
    import config as _config

    if _debug_level_enabled < 1 and not _config.DEVELOPMENT_MODE:
        raise HTTPException(
            status_code=404,
            detail="Episodes requires debug_level >= 1 or development_mode: true",
        )
    from datetime import datetime

    from utils.repair.repair_episode import export_episodes_yaml, load_episodes

    since_ts = None
    if since:
        try:
            since_ts = datetime.fromisoformat(since).timestamp()
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid date: {since!r}")
    episodes = await asyncio.to_thread(load_episodes, DB_PATH, since_ts)
    content = export_episodes_yaml(episodes) if episodes else "# No episodes found.\n"
    return StreamingResponse(
        iter([content]),
        media_type="application/x-yaml",
        headers={"Content-Disposition": "attachment; filename=repair-episodes.yaml"},
    )


def _render_episode_page(episode_id: str) -> str | None:
    """Load, join and render one debug episode (sync; run via to_thread)."""
    from utils.debug.episode_extras import find_episode_dir, load_episode_extras
    from utils.debug.episode_report import build_episode_view, render_episode_html

    ep_dir = find_episode_dir(_get_dirs().data_dir / "debug_episodes", episode_id)
    if ep_dir is None:
        return None
    data = json.loads((ep_dir / "episode_data.json").read_text(encoding="utf-8"))
    extras = load_episode_extras(
        DB_PATH,
        str(data.get("episode_id") or episode_id),
        Path(NOTIFY_WATCH_DIR),
        data.get("started_at"),
    )
    return render_episode_html(build_episode_view(data, extras))


# Registered after /episodes/export so "export" is never taken as an id.
@app.get("/episodes/{episode_id}", response_class=HTMLResponse)
async def episode_page(episode_id: str) -> HTMLResponse:
    """One debug episode as a single chronological page, with DB extras."""
    import config as _config

    if _debug_level_enabled < 1 and not _config.DEVELOPMENT_MODE:
        raise HTTPException(
            status_code=404,
            detail="Episodes requires debug_level >= 1 or development_mode: true",
        )
    page = await asyncio.to_thread(_render_episode_page, episode_id)
    if page is None:
        raise HTTPException(status_code=404, detail="Episode not found")
    return HTMLResponse(page)


@app.get("/logs", response_class=HTMLResponse)
async def logs_tab(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "logs.html", {})


# ─── timestamp regex for HA log lines ────────────────────────────────────────
# Matches: "2026-09-03 14:22:15.123 INFO ..." or "2026-09-03T14:22:15+00:00 ..."
_HA_TS_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
)


def _parse_log_line_ts(text: str) -> int:
    """Return Unix epoch for the log line's timestamp, or 0 on failure.

    ``Z``/offset stamps are honoured; naive ones are read as server-local.
    """
    from utils.core.timefmt import log_ts_epoch

    m = _HA_TS_RE.search(text)
    if not m:
        return 0
    epoch = log_ts_epoch(m.group(1))
    return int(epoch) if epoch is not None else 0


def _logs_source_to_command(source: str, limit: int) -> str:
    """Return the SSH command to fetch logs for the given source."""
    if source.startswith("apps:"):
        slug = source[5:]
        return f"ha apps logs {slug} 2>&1 | tail -n {limit}"
    if source == "netalertx":
        return f"tail -n {limit} /data/netalertx/db/app.log 2>/dev/null || tail -n {limit} /netalertx/db/app.log 2>/dev/null || echo ''"
    if source == "ha_core":
        return f"ha core logs 2>&1 | tail -n {limit}"
    if source == "ha_supervisor":
        return f"ha supervisor logs 2>&1 | tail -n {limit}"
    return f"tail -n {limit} /var/log/messages 2>/dev/null"


@app.get("/logs/ha-apps")
async def logs_ha_apps() -> JSONResponse:
    """Return installed HA apps (slug + name) sorted by name, for the Logs tab dropdown."""
    import config as _config
    from utils.ha.ssh_client import AsyncSSHClient

    ssh = AsyncSSHClient(_config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH)
    try:
        _, stdout, _ = await ssh.run("ha apps list --raw-json", check=False)
        import json as _json

        data = _json.loads(stdout)
        addons = data.get("data", {}).get("addons", [])
        apps = sorted(
            [
                {"slug": a["slug"], "name": a["name"]}
                for a in addons
                if "slug" in a and "name" in a
            ],
            key=lambda x: x["name"].lower(),
        )
    except Exception:  # nosec B110
        apps = []
    return JSONResponse({"apps": apps})


@app.get("/logs/fetch")
async def logs_fetch(source: str, limit: int = 5000) -> JSONResponse:
    """SSH one-shot fetch of log lines for the given source."""
    import config as _config
    import time as _time
    from agents.ha_log_monitor import CRITICAL_LOG_PATTERN
    from utils.ha.ssh_client import AsyncSSHClient

    if not source:
        raise HTTPException(status_code=400, detail="source required")
    limit = min(max(1, limit), 20000)
    start = _time.monotonic()
    ssh = AsyncSSHClient(_config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH)
    cmd = _logs_source_to_command(source, limit)
    try:
        _, stdout, _ = await ssh.run(cmd, check=False)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"SSH error: {exc}") from exc
    elapsed_ms = int((_time.monotonic() - start) * 1000)
    fetched_at = int(_time.time())

    lines = []
    for raw in (stdout or "").splitlines():
        ts = _parse_log_line_ts(raw)
        is_match = bool(CRITICAL_LOG_PATTERN.search(raw))
        lines.append(
            {"ts": ts if ts else fetched_at, "text": raw, "is_match": is_match}
        )
    return JSONResponse(
        {
            "lines": lines,
            "source": source,
            "fetched_at": fetched_at,
            "fetch_duration_ms": elapsed_ms,
        }
    )


@app.get("/logs/prefs")
async def logs_prefs_get() -> JSONResponse:
    """Return saved log source list from user_prefs."""

    def _read() -> str:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key = 'logs_sources'"
            ).fetchone()
        return row[0] if row else "[]"

    raw = await asyncio.to_thread(_read)
    try:
        sources = json.loads(raw)
    except Exception:  # nosec B110
        sources = []
    return JSONResponse({"sources": sources})


class _LogsPrefsBody(BaseModel):
    sources: list[str]


@app.post("/logs/prefs")
async def logs_prefs_set(body: _LogsPrefsBody) -> JSONResponse:
    """Save log source list to user_prefs."""
    raw = json.dumps(body.sources)

    def _write() -> None:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO user_prefs (key, value) VALUES ('logs_sources', ?)",
                (raw,),
            )

    await asyncio.to_thread(_write)
    return JSONResponse({"ok": True})


@app.get("/runbooks", response_class=HTMLResponse)
async def runbooks_tab(request: Request) -> HTMLResponse:
    """Runbook Review tab — gated by DEVELOPMENT_MODE."""
    if not DEVELOPMENT_MODE:
        raise HTTPException(
            status_code=404,
            detail="Runbook Review requires development_mode: true in config.yaml.",
        )
    from utils.knowledge.kb_meta_analyzer import analyze_local_runbooks

    store = _get_strategy_store()
    report = await asyncio.to_thread(analyze_local_runbooks, DB_PATH, store)
    return templates.TemplateResponse(
        request,
        "runbooks.html",
        {
            "report": report,
            "kb_repo_configured": bool(PUEO_KB_REPO),
            "kb_repo": PUEO_KB_REPO,
        },
    )


def _get_strategy_store() -> Any:
    """Return the shared knowledge store if available, else None."""
    from utils.agent.supervisor import get_supervisor_instance

    sv = get_supervisor_instance()
    if (
        sv is not None
        and hasattr(sv, "_tool_executor")
        and sv._tool_executor is not None
    ):
        return getattr(sv._tool_executor, "_knowledge_store", None)
    return None


@app.post("/runbooks/{runbook_id}/promote")
async def promote_runbook(runbook_id: str) -> JSONResponse:
    """Promote a candidate runbook to seed state."""
    if not DEVELOPMENT_MODE:
        raise HTTPException(status_code=404)

    now = datetime.utcnow().isoformat()

    def _promote() -> bool:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                "UPDATE agent_strategies"
                " SET runbook_state='seed', promoted_at=?, reviewed_at=COALESCE(reviewed_at, ?)"
                " WHERE id=? AND runbook_state='candidate'",
                (now, now, runbook_id),
            )
            conn.commit()
            return cur.rowcount > 0

    updated = await asyncio.to_thread(_promote)
    if not updated:
        raise HTTPException(
            status_code=404,
            detail=f"Runbook {runbook_id!r} not found or not a candidate.",
        )
    store = _get_strategy_store()
    if store is not None:
        from utils.knowledge.strategy_seeder import sync_strategy_to_chroma

        await asyncio.to_thread(sync_strategy_to_chroma, runbook_id, DB_PATH, store)
    return JSONResponse({"ok": True, "promoted_at": now})


@app.post("/runbooks/{runbook_id}/review")
async def review_runbook(runbook_id: str) -> JSONResponse:
    """Mark a runbook as reviewed (sets reviewed_at) without promoting."""
    if not DEVELOPMENT_MODE:
        raise HTTPException(status_code=404)

    now = datetime.utcnow().isoformat()

    def _review() -> bool:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                "UPDATE agent_strategies SET reviewed_at=? WHERE id=?",
                (now, runbook_id),
            )
            conn.commit()
            return cur.rowcount > 0

    updated = await asyncio.to_thread(_review)
    if not updated:
        raise HTTPException(
            status_code=404, detail=f"Runbook {runbook_id!r} not found."
        )
    store = _get_strategy_store()
    if store is not None:
        from utils.knowledge.strategy_seeder import sync_strategy_to_chroma

        await asyncio.to_thread(sync_strategy_to_chroma, runbook_id, DB_PATH, store)
    return JSONResponse({"ok": True, "reviewed_at": now})


@app.post("/runbooks/{runbook_id}/discard")
async def discard_runbook(runbook_id: str) -> JSONResponse:
    """Discard a gap or candidate runbook (deletes from SQLite and Chroma)."""
    if not DEVELOPMENT_MODE:
        raise HTTPException(status_code=404)

    def _delete() -> bool:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                "DELETE FROM agent_strategies"
                " WHERE id=? AND runbook_state IN ('gap', 'candidate')",
                (runbook_id,),
            )
            conn.commit()
            return cur.rowcount > 0

    deleted = await asyncio.to_thread(_delete)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail=f"Runbook {runbook_id!r} not found or not discardable (seed runbooks cannot be discarded).",
        )
    store = _get_strategy_store()
    if store is not None:
        await asyncio.to_thread(store.delete_ids, "strategies", [runbook_id])
    log.info("runbook_discarded", runbook_id=runbook_id)
    return JSONResponse({"ok": True})


@app.post("/runbooks/{runbook_id}/mark-contribution")
async def mark_runbook_contribution(runbook_id: str) -> JSONResponse:
    """Queue a validated/seed runbook for KB contribution (sets contributed_at)."""
    if not DEVELOPMENT_MODE:
        raise HTTPException(status_code=404)

    def _check_eligible() -> bool:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id=?", (runbook_id,)
            ).fetchone()
            return row is not None and row[0] in ("validated", "seed")

    if not await asyncio.to_thread(_check_eligible):
        raise HTTPException(
            status_code=400,
            detail="Only validated or seed runbooks can be queued for contribution.",
        )

    now = datetime.utcnow().isoformat()

    def _mark() -> bool:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                "UPDATE agent_strategies SET contributed_at=? WHERE id=?",
                (now, runbook_id),
            )
            conn.commit()
            return cur.rowcount > 0

    updated = await asyncio.to_thread(_mark)
    if not updated:
        raise HTTPException(
            status_code=404, detail=f"Runbook {runbook_id!r} not found."
        )
    return JSONResponse({"ok": True, "contributed_at": now})


@app.post("/runbooks/contribute")
async def submit_runbooks_to_kb() -> JSONResponse:
    """Submit all queued runbooks to pueo-kb via a single GitHub PR."""
    if not DEVELOPMENT_MODE:
        raise HTTPException(status_code=404)
    if not PUEO_KB_REPO:
        raise HTTPException(
            status_code=400,
            detail="PUEO_KB_REPO is not configured. "
            "Add 'pueo_kb_repo: owner/pueo-kb' under 'agent:' in config.yaml.",
        )

    def _load_queued() -> tuple[list[dict], list[dict], list[dict]]:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            runbook_rows = conn.execute(
                "SELECT id, title, trigger_pattern, approach, contributed_at,"
                " COALESCE(signature, '') AS signature, runbook_state"
                " FROM agent_strategies"
                " WHERE contributed_at IS NOT NULL AND kb_pr_url IS NULL"
                " AND runbook_state IN ('validated', 'seed')"
            ).fetchall()
            candidate_rows = conn.execute(
                "SELECT id, title, trigger_pattern, approach,"
                " COALESCE(signature, '') AS signature, runbook_state"
                " FROM agent_strategies"
                " WHERE runbook_state = 'candidate'"
            ).fetchall()
            gap_rows = conn.execute(
                "SELECT id, title, trigger_pattern, approach,"
                " COALESCE(signature, '') AS signature,"
                " created_at"
                " FROM agent_strategies"
                " WHERE runbook_state = 'gap'"
                " ORDER BY created_at DESC"
            ).fetchall()
        return (
            [dict(r) for r in runbook_rows],
            [dict(r) for r in candidate_rows],
            [dict(r) for r in gap_rows],
        )

    queued, candidate_runbooks, open_gaps = await asyncio.to_thread(_load_queued)
    if not queued and not candidate_runbooks and not open_gaps:
        return JSONResponse(
            {
                "ok": True,
                "pr_url": None,
                "count": 0,
                "message": "No runbooks queued and no open gaps to contribute.",
            }
        )

    from utils.knowledge.kb_contributor import (
        KbContributeError,
        build_evidence,
        compute_kb_id,
        load_contributed_gap_keys,
        mark_gaps_contributed,
        prepare_contribution_batch,
        submit_batch,
    )
    from utils.instance import get_instance_id
    from importlib.metadata import version as _pkg_version, PackageNotFoundError

    try:
        pueo_version = _pkg_version("pueo")
    except PackageNotFoundError:
        pueo_version = "dev"

    def _load_gap_keys() -> set[str]:
        with sqlite3.connect(DB_PATH) as conn:
            return load_contributed_gap_keys(conn)

    skip_gap_keys = await asyncio.to_thread(_load_gap_keys)

    try:
        batch = prepare_contribution_batch(
            queued,
            gap_reports=open_gaps,
            candidates=candidate_runbooks,
            skip_gap_keys=skip_gap_keys,
        )
    except KbContributeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    def _build_ev():  # type: ignore[return]
        instance_id = get_instance_id(_get_dirs().state_dir)
        with sqlite3.connect(DB_PATH) as conn:
            return build_evidence(conn, instance_id, pueo_version, batch)

    evidence_file = await asyncio.to_thread(_build_ev)
    if evidence_file is not None:
        batch.append(evidence_file)

    if not batch:
        return JSONResponse(
            {
                "ok": True,
                "pr_url": None,
                "count": 0,
                "message": "Nothing new to contribute (no federatable runbooks;"
                " open gaps unchanged since their last submission).",
            }
        )

    try:
        pr_url = await submit_batch(batch, PUEO_KB_REPO)
    except KbContributeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    now = datetime.utcnow().isoformat()
    ids = [r["id"] for r in queued]

    def _mark_submitted() -> None:
        if not ids:
            return
        with sqlite3.connect(DB_PATH) as conn:
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE agent_strategies SET kb_pr_url=? WHERE id IN ({placeholders})",  # nosec B608 — placeholders built from len(ids) only, no user input
                [now + "|" + pr_url] + ids,
            )
            conn.commit()

    def _mark_gaps() -> int:
        with sqlite3.connect(DB_PATH) as conn:
            return mark_gaps_contributed(conn, batch, now + "|" + pr_url)

    await asyncio.to_thread(_mark_submitted)
    gaps_sent = await asyncio.to_thread(_mark_gaps)
    total = len(queued) + len(candidate_runbooks) + gaps_sent
    log.info(
        "runbooks_contributed",
        runbooks=len(queued),
        candidates=len(candidate_runbooks),
        gaps=gaps_sent,
        gaps_unchanged=len(open_gaps) - gaps_sent,
        pr_url=pr_url,
    )
    return JSONResponse({"ok": True, "pr_url": pr_url, "count": total})


_REPORT_ID_RE = re.compile(r"^core_[\d.]+$")


@app.get("/updates/report/{report_id}", response_class=HTMLResponse)
async def update_report_page(request: Request, report_id: str) -> HTMLResponse:
    """Full release report page for a Core update."""
    if not _REPORT_ID_RE.match(report_id):
        raise HTTPException(status_code=404, detail="Report not found")

    from utils.knowledge.ha_release_report import CoreReleaseReport

    report_path = _get_dirs().state_dir / "update_reports" / f"{report_id}.json"

    def _load() -> "CoreReleaseReport | None":
        if not report_path.exists():
            return None
        try:
            return CoreReleaseReport.model_validate_json(
                report_path.read_text(encoding="utf-8")
            )
        except Exception:  # nosec B110
            return None

    report = await asyncio.to_thread(_load)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")

    return templates.TemplateResponse(
        request,
        "update_report.html",
        {"report": report, "report_id": report_id},
    )


def run_dashboard() -> None:
    import uvicorn

    print(f"Pueo Dashboard → http://localhost:{DASHBOARD_PORT}")
    uvicorn.run(
        app,
        host="0.0.0.0",  # nosec B104 — local dashboard, binding all interfaces is intentional
        port=DASHBOARD_PORT,
        log_level="warning",
    )
