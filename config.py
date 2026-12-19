#!/usr/bin/env python3
"""
Loads config.yaml and exposes settings as module-level constants.

Path resolution order:
  1. PUEO_CONFIG environment variable (set by main.py for non-default paths)
  2. config.yaml next to this file (default for scripts run directly)
"""

import os
from pathlib import Path

import yaml

import paths as _paths

_dirs = _paths.get_dirs()

_config_path = Path(
    os.environ.get("PUEO_CONFIG", Path(__file__).parent / "config.yaml")
)

_cfg: dict = {}
if _config_path.exists():
    with open(_config_path) as _f:
        _cfg = yaml.safe_load(_f) or {}

_ha = _cfg.get("home_assistant", {})
_ollama = _cfg.get("ollama", {})
_agent = _cfg.get("agent", {})

HA_HOST: str = _ha.get("host", "homeassistant.local")
HA_KNOWN_VERSION: str = _ha.get("known_version", "")
HA_USER: str = _ha.get("user", "root")
SSH_KEY_PATH: str = os.path.expanduser(_ha.get("ssh_key_path", "~/.ssh/id_ed25519"))
HA_API_TOKEN: str = _ha.get("api_token", "")
HA_API_PORT: int = int(_ha.get("api_port", 8123))
CONFIG_REMOTE_PATH: str = _ha.get("config_path", "/config/configuration.yaml")

OLLAMA_MODEL: str = _ollama.get("model", "qwen2.5-coder:7b")
OLLAMA_MODEL_AUTO: bool = bool(_ollama.get("model_auto", False))
OLLAMA_ENDPOINT: str = _ollama.get("endpoint", "http://localhost:11434")
RAG_EMBED_MODEL: str = _ollama.get("embed_model", "nomic-embed-text")
OLLAMA_THINK_MODE: str = _ollama.get("think_mode", "auto")
# "auto": think=False in production (DEBUG_LEVEL=0), 'low' at level 1, 'high' at level 2+
# "off":  always disable thinking (maximum reliability)
# "low" / "medium" / "high": fixed budget (debug/inspection use)
OLLAMA_NUM_CTX: int = int(_ollama.get("num_ctx", 0))
# 0 = auto-derive from model context_length + available RAM
# Derived: 131072 on 40+ GB available, 32768 on 20-40 GB, 16384 on 10-20 GB, 8192 else
OLLAMA_KEEP_ALIVE: str = _ollama.get("keep_alive", "auto")
# "auto" = "-1" in supervisor mode, "5m" in one-shot; or set a duration string
OLLAMA_IDLE_UNLOAD_MINUTES: int = int(_ollama.get("idle_unload_minutes", 30))
# 0 = keep model loaded forever (old behavior); >0 = unload after N idle minutes
# Ignored when OLLAMA_KEEP_ALIVE is set explicitly (not "auto").

DB_PATH: str = _agent.get("db_path", str(_dirs.state_dir / "ha_agent_state.db"))
CONFIDENCE_THRESHOLD: float = float(_agent.get("log_confidence_threshold", 0.7))
SELF_HEALING_ENABLED: bool = bool(_agent.get("self_healing_enabled", True))
SSH_RETRY_ATTEMPTS: int = int(_agent.get("ssh_retry_attempts", 3))
SSH_RETRY_BASE_DELAY: float = float(_agent.get("ssh_retry_base_delay", 2.0))
DEBOUNCE_WINDOW_SECONDS: float = float(_agent.get("debounce_window_seconds", 30))
REPAIR_COOLDOWN_SECONDS: float = float(_agent.get("repair_cooldown_seconds", 300))
MAX_REPAIRS_PER_HOUR: int = int(_agent.get("max_repairs_per_hour", 10))
LOG_LEVEL: str = _agent.get("log_level", "INFO")
LOG_FILE: str = _agent.get("log_file", str(_dirs.log_dir / "pueo.log"))
MAX_PROMPT_TOKENS: int = int(_agent.get("max_prompt_tokens", 7000))
NOTIFIER: str = _agent.get("notifier", "file")
NOTIFY_URL: str = _agent.get("notify_url", "")
NOTIFY_WATCH_DIR: str = _agent.get("notify_watch_dir", str(_dirs.state_dir / "hitl"))
DASHBOARD_PORT: int = int(_agent.get("dashboard_port", 8080))
TIMELINE_PAGE_SIZE: int = int(_agent.get("timeline_page_size", 25))
RESOURCE_POLL_INTERVAL_SECONDS: float = float(
    _agent.get("resource_poll_interval_seconds", 300)
)
DISK_USAGE_POLL_INTERVAL_SECONDS: float = float(
    _agent.get("disk_usage_poll_interval_seconds", 300)
)
HA_DISK_WARN_GB: float = float(_agent.get("ha_disk_warn_gb", 5.0))
HA_DISK_CRITICAL_GB: float = float(_agent.get("ha_disk_critical_gb", 3.0))
HA_MEM_WARN_MB: float = float(_agent.get("ha_mem_warn_mb", 256.0))
BACKUP_OFFLOAD_ENABLED: bool = bool(_agent.get("backup_offload_enabled", True))
BACKUP_LOCAL_DIR: str = _agent.get("backup_local_dir", str(_dirs.data_dir / "backups"))
BACKUP_RETAIN_ON_HA: int = int(_agent.get("backup_retain_on_ha", 2))
BACKUP_RETAIN_LOCAL_DAYS: int = int(_agent.get("backup_retain_local_days", 30))
BACKUP_MAX_PER_HOUR: int = int(_agent.get("backup_max_per_hour", 6))

# Host-health detection and LLM investigation
# DEPRECATED: host_swap_warn_pct is no longer used; memory_pressure fires on PSI/OOM signals instead.
HOST_SWAP_WARN_PCT: float = float(_agent.get("host_swap_warn_pct", 80.0))
_HOST_SWAP_WARN_PCT_EXPLICIT: bool = "host_swap_warn_pct" in _agent
# PSI some avg300 threshold (%) for memory_pressure WARN; 0.0 disables PSI trigger.
HOST_MEM_PSI_WARN_PCT: float = float(_agent.get("host_mem_psi_warn_pct", 10.0))
# Consecutive polls a finding must be present before firing, and absent before clearing.
HOST_HEALTH_CONFIRM_POLLS: int = int(_agent.get("host_health_confirm_polls", 3))
# Reboots/restarts within this many minutes of a Pueo-initiated action are expected
# and suppress unexpected_reboot host-health investigations.
PUEO_ACTION_REBOOT_WINDOW_MINUTES: int = int(
    _agent.get("pueo_action_reboot_window_minutes", 20)
)
HOST_DISK_LIFE_WARN_PCT: float = float(_agent.get("host_disk_life_warn_pct", 80.0))
HOST_HEALTH_INVESTIGATION_ENABLED: bool = bool(
    _agent.get("host_health_investigation_enabled", True)
)
# Min hours between investigations for the same recurring finding; re-fires sooner
# when severity rises or a new OOM kill is detected.
HOST_HEALTH_REINVESTIGATE_HOURS: int = int(
    _agent.get("host_health_reinvestigate_hours", 24)
)

# Disk recovery — safe auto-steps on disk critical
DISK_RECOVERY_AUTO_ENABLED: bool = bool(_agent.get("disk_recovery_auto_enabled", True))
DISK_RECOVERY_RECORDER_KEEP_DAYS: int = int(
    _agent.get("disk_recovery_recorder_keep_days", 30)
)
DISK_RECOVERY_JOURNAL_MAX_MB: int = int(_agent.get("disk_recovery_journal_max_mb", 200))

# Local archive — copy HA data to Pueo before deletion
PUEO_ARCHIVE_DIR: str = _agent.get("pueo_archive_dir", str(_dirs.data_dir / "archives"))
ARCHIVE_HA_LOG_ENABLED: bool = bool(_agent.get("archive_ha_log_enabled", True))
ARCHIVE_JOURNAL_ENABLED: bool = bool(_agent.get("archive_journal_enabled", False))
PUEO_ARCHIVE_MAX_GB: float = float(_agent.get("pueo_archive_max_gb", 2.0))
PUEO_LOCAL_MAX_GB: float = float(_agent.get("pueo_local_max_gb", 20.0))

# HA reload — wait up to this many seconds for a config-entry reload before treating it as stuck
HA_RELOAD_STUCK_SECONDS: int = int(_agent.get("ha_reload_stuck_seconds", 600))

# HA Update Manager
HA_UPDATE_CHECK_INTERVAL_HOURS: float = float(
    _agent.get("update_check_interval_hours", 0.0)
)
HA_UPDATE_NOTIFY_ON_AVAILABLE: bool = bool(
    _agent.get("update_notify_on_available", True)
)
HA_UPDATE_RELEASE_NOTES_CACHE_DIR: str = _agent.get(
    "update_release_notes_cache_dir", str(_dirs.cache_dir / "ha_release_notes")
)

# HA Notification Intelligence
HA_NOTIFICATION_POLL_INTERVAL_MINUTES: float = float(
    _agent.get("notification_poll_interval_minutes", 5)
)

# HA Repairs polling
HA_REPAIR_POLL_INTERVAL_MINUTES: float = float(
    _agent.get("ha_repair_poll_interval_minutes", 5)
)

# HA Lovelace dashboard entity health check
HA_LOVELACE_CHECK_INTERVAL_MINUTES: int = int(
    _agent.get("lovelace_check_interval_minutes", 30)
)

# Device availability monitoring
DEVICE_AVAILABILITY_ENABLED: bool = bool(
    _agent.get("device_availability_enabled", True)
)
DEVICE_AVAILABILITY_GRACE_MINUTES: int = int(
    _agent.get("device_availability_grace_minutes", 10)
)
# Skip a poll whose states payload covers less than this fraction of registry
# entities (HA still starting up).
DEVICE_AVAILABILITY_MIN_STATE_COVERAGE: float = float(
    _agent.get("device_availability_min_state_coverage", 0.5)
)
# No offline/recovered transitions for this long after an HA start.
DEVICE_AVAILABILITY_RESTART_SETTLE_MINUTES: int = int(
    _agent.get("device_availability_restart_settle_minutes", 15)
)
DEVICE_RECURRENCE_COUNT: int = int(_agent.get("device_recurrence_count", 3))
DEVICE_RECURRENCE_WINDOW_DAYS: int = int(
    _agent.get("device_recurrence_window_days", 14)
)
# Local hour (0–23) of the daily card listing open verification questions; -1 = off.
VERIFICATION_DIGEST_HOUR: int = int(_agent.get("verification_digest_hour", 9))

# HA event subscriber (long-lived WS ring buffer)
HA_EVENT_SUBSCRIBE: bool = bool(_agent.get("ha_event_subscribe", True))
HA_EVENT_BUFFER_SIZE: int = int(_agent.get("ha_event_buffer_size", 500))
# Fallback poll interval while the event subscriber is connected and healthy
HA_EVENT_FALLBACK_POLL_MINUTES: float = float(
    _agent.get("ha_event_fallback_poll_minutes", 60)
)

# Log triage deduplication — suppress repeat approval cards for the same recurring error
LOG_TRIAGE_COOLDOWN_HOURS: int = int(_agent.get("log_triage_cooldown_hours", 4))

# Approval queue deduplication — rejection memory and Known Issues
REJECTION_COOLDOWN_HOURS: float = float(_agent.get("rejection_cooldown_hours", 24.0))
KNOWN_ISSUE_REMINDER_DAYS: int = int(_agent.get("known_issue_reminder_days", 7))

# RAG knowledge layer
CHROMADB_PATH: str = _agent.get("chromadb_path", str(_dirs.data_dir / "chromadb"))
RAG_TOP_K: int = int(_agent.get("rag_top_k", 5))
RAG_HA_VERSIONS_TO_FETCH: int = int(_agent.get("rag_ha_versions_to_fetch", 24))
RAG_HACS_CACHE_DIR: str = _agent.get(
    "rag_hacs_cache_dir", str(_dirs.cache_dir / "hacs_changelogs")
)
RAG_HA_DOCS_CACHE_DIR: str = _agent.get(
    "rag_ha_docs_cache_dir", str(_dirs.cache_dir / "ha_docs")
)
HA_SOURCE_CACHE_DIR: str = _agent.get(
    "ha_source_cache_dir", str(_dirs.cache_dir / "ha_source")
)
HA_CONCEPTS_CACHE_DIR: str = _agent.get(
    "ha_concepts_cache_dir", str(_dirs.cache_dir / "ha_concepts")
)
HA_DEVELOPER_DOCS_CACHE_DIR: str = _agent.get(
    "ha_developer_docs_cache_dir", str(_dirs.cache_dir / "ha_developer_docs")
)
HA_SKILLS_CACHE_DIR: str = _agent.get(
    "ha_skills_cache_dir", str(_dirs.cache_dir / "ha_skills")
)
RAG_REFRESH_INTERVAL_HOURS: int = int(_agent.get("rag_refresh_interval_hours", 168))
RAG_HYBRID_WEIGHT: float = float(_agent.get("rag_hybrid_weight", 0.3))
RAG_MIN_SCORE: float = float(_agent.get("rag_min_score", 0.35))
RUNBOOK_VALIDATE_MIN_SUCCESSES: int = int(
    _agent.get("runbook_validate_min_successes", 3)
)

# Tool-calling agent loop
AGENT_MAX_TOOL_CALLS: int = int(_agent.get("agent_max_tool_calls", 30))
AGENT_MAX_EXTENSION_CALLS: int = int(_agent.get("agent_max_extension_calls", 15))
AGENT_MAX_TOTAL_CALLS: int = int(_agent.get("agent_max_total_calls", 60))

# Adaptive per-call LLM timeout (replaces AGENT_MAX_WALL_SECONDS)
AGENT_PER_CALL_TIMEOUT_FACTOR: float = float(
    _agent.get("agent_per_call_timeout_factor", 5.0)
)
AGENT_PER_CALL_MIN_TIMEOUT_SECONDS: float = float(
    _agent.get("agent_per_call_min_timeout_seconds", 300.0)
)
AGENT_PER_CALL_MAX_TIMEOUT_SECONDS: float = float(
    _agent.get("agent_per_call_max_timeout_seconds", 1800.0)
)
AGENT_LLM_LATENCY_LOOKBACK: int = int(_agent.get("agent_llm_latency_lookback", 100))
AGENT_LLM_LATENCY_PERCENTILE: float = float(
    _agent.get("agent_llm_latency_percentile", 95.0)
)
AGENT_MAX_TOOL_RESULT_TOKENS: int = int(
    _agent.get("agent_max_tool_result_tokens", 4000)
)

# Deprecated — use AGENT_PER_CALL_MIN_TIMEOUT_SECONDS instead
AGENT_MAX_WALL_SECONDS: float = AGENT_PER_CALL_MIN_TIMEOUT_SECONDS

# HA environment profile
HA_PROFILE_REFRESH_HOURS: int = int(_agent.get("ha_profile_refresh_hours", 24))

# Federated Knowledge Base — manifest-driven runbook/case sharing
PUEO_KB_REPO: str = _agent.get("pueo_kb_repo", "AndysWorth/pueo-kb")
KB_SYNC_INTERVAL_HOURS: int = int(_agent.get("kb_sync_interval_hours", 168))
KB_SYNC_CACHE_DIR: str = _agent.get(
    "kb_sync_cache_dir", str(_dirs.cache_dir / "kb_sync")
)

# LLM provider selection
_llm_cfg = _cfg.get("llm", {})
_cloud_cfg = _cfg.get("cloud", {})
LLM_PROVIDER: str = _llm_cfg.get(
    "provider", "local"
)  # "local" | "cloud" | "both" | "openai_compat"
CLOUD_MODEL: str = _cloud_cfg.get("model", "claude-sonnet-5")
CLOUD_MAX_COST_PER_INCIDENT_USD: float = float(
    _cloud_cfg.get("max_cost_per_incident_usd", 0.50)
)
CLOUD_MAX_DAILY_SPEND_USD: float = float(_cloud_cfg.get("max_daily_spend_usd", 5.00))
ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")

_openai_compat_cfg = _llm_cfg.get("openai_compat", {})
OPENAI_COMPAT_BASE_URL: str = _openai_compat_cfg.get(
    "base_url", "http://localhost:1234/v1"
)
OPENAI_COMPAT_MODEL: str = _openai_compat_cfg.get("model", "qwen2.5-coder:7b")
OPENAI_COMPAT_NUM_CTX: int = int(_openai_compat_cfg.get("num_ctx", 8192))

# Startup guards — fire at import time so the process fails fast at launch
if LLM_PROVIDER in ("cloud", "both") and not ANTHROPIC_API_KEY:
    raise RuntimeError(
        "ANTHROPIC_API_KEY environment variable is not set. "
        f"LLM_PROVIDER={LLM_PROVIDER!r} requires it. "
        "Export it in ~/.zshenv: export ANTHROPIC_API_KEY=<your-key>"
    )

if _config_path.exists():
    _raw_yaml = _config_path.read_text()
    if "ANTHROPIC_API_KEY:" in _raw_yaml or "anthropic_api_key:" in _raw_yaml:
        raise RuntimeError(
            f"ANTHROPIC_API_KEY must not appear as a key in {_config_path}. "
            "Store it in the environment only (e.g. ~/.zshenv). "
            "Remove it from config.yaml and reload your shell."
        )

# Conversational agent
CHAT_MEMORY_TOP_K: int = int(_agent.get("chat_memory_top_k", 10))
CHAT_ALLOW_TOOL_REGISTRATION: bool = bool(
    _agent.get("chat_allow_tool_registration", False)
)
HA_NOTIFICATION_ENRICH_AUTH_FAILURES: bool = bool(
    _agent.get("notification_enrich_auth_failures", True)
)
ALLOW_DIAGNOSTIC_WAN: bool = bool(_agent.get("allow_diagnostic_wan", True))
DIAGNOSTIC_WAN_TIMEOUT_SECONDS: int = int(
    _agent.get("diagnostic_wan_timeout_seconds", 60)
)

# Development mode — unlocks dev-only dashboard surfaces (Runbook Review tab,
# community KB submission, cloud escalation cards, code proposals, debug toggle).
# Leave false for appliance / production operation.
DEVELOPMENT_MODE: bool = bool(_agent.get("development_mode", False))

# KB contribution mode: "off" = no contribution; "review" = generate the
# anonymized atomic-entry payload locally but do not open a PR (see C2b for
# the preview screen and PR step).  Default is "off" (opt-in).
KB_CONTRIBUTE: str = str(_agent.get("kb_contribute", "off")).lower()


# Numeric debug level: 0=off, 1=debug (tool previews + LLM headers),
# 2=verbose (full payloads), 3=ultra (RAG internals + all state).
DEBUG_LEVEL: int = int(_agent.get("debug_level", 0))

# How long to keep episode HTML files before rotating (days).
DEBUG_EPISODE_RETENTION_DAYS: int = int(_agent.get("debug_episode_retention_days", 30))

# Block macOS idle sleep while Pueo is running.
# Default is False (not breaking on upgrade). See utils/system/sleep_guard.py.
PREVENT_IDLE_SLEEP: bool = bool(_agent.get("prevent_idle_sleep", False))

# NetAlertX integration
_nax = _cfg.get("netalertx", {})

NETALERTX_SETUP_DESIRED: bool = bool(_nax.get("setup_desired", False))
NETALERTX_ENABLED: bool = bool(_nax.get("enabled", _nax.get("setup_desired", False)))
NETALERTX_DEPLOYMENT: str = _nax.get("deployment", "auto")
NETALERTX_HOST: str = _nax.get("host", _ha.get("host", "homeassistant.local"))
NETALERTX_API_PORT: int = int(_nax.get("api_port", 20212))
NETALERTX_API_TOKEN: str = _nax.get("api_token", "")
NETALERTX_SSH_HOST: str = _nax.get("ssh_host", _ha.get("host", "homeassistant.local"))
NETALERTX_SSH_USER: str = _nax.get("ssh_user", _ha.get("user", "root"))
NETALERTX_SSH_KEY_PATH: str = os.path.expanduser(
    _nax.get("ssh_key_path", _ha.get("ssh_key_path", "~/.ssh/id_ed25519"))
)
NETALERTX_ADDON_REPOSITORY_URL: str = _nax.get(
    "addon_repository_url", "https://github.com/alexbelgium/hassio-addons"
)
NETALERTX_ADDON_SLUG: str = _nax.get("addon_slug", "")
NETALERTX_SCAN_INTERFACE: str = _nax.get("scan_interface", "")
NETALERTX_AUTO_GENERATED_NAME_PATTERNS: list[str] = _nax.get(
    "auto_generated_name_patterns",
    ["^unknown-", "^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$"],
)
NETALERTX_MAX_SCAN_AGE_MINUTES: int = int(_nax.get("max_scan_age_minutes", 20))
NETALERTX_EVENT_POLL_INTERVAL_MINUTES: int = int(
    _nax.get("event_poll_interval_minutes", 5)
)
NETALERTX_EVENT_POLL_FAILURE_THRESHOLD: int = int(
    _nax.get("event_poll_failure_threshold", 3)
)
NETALERTX_LOG_CONTAINER_NAME: str = _nax.get("log_container_name", "netalertx")
NETALERTX_MAX_DB_HISTORY_ROWS: int = int(_nax.get("max_db_history_rows", 100000))
NETALERTX_SIDEBAR: bool = bool(_nax.get("sidebar", True))

# Docker / separate-machine install target
NETALERTX_DEPLOY_TARGET: str = _nax.get("deploy_target", "ha")
NETALERTX_DOCKER_HOST: str = _nax.get("docker_host", "")
NETALERTX_DOCKER_SSH_USER: str = _nax.get("docker_ssh_user", "")
NETALERTX_DOCKER_SSH_KEY_PATH: str = os.path.expanduser(
    _nax.get("docker_ssh_key_path", _ha.get("ssh_key_path", "~/.ssh/id_ed25519"))
)
NETALERTX_DOCKER_CONFIG_PATH: str = _nax.get(
    "docker_config_path", "/opt/netalertx/config"
)
NETALERTX_DOCKER_IMAGE: str = _nax.get(
    "docker_image", "ghcr.io/netalertx/netalertx:latest"
)
NETALERTX_DOCKER_MIN_DISK_GB: float = float(_nax.get("docker_min_disk_gb", 5.0))
NETALERTX_SEVERITY_CONFIDENCE_THRESHOLD: float = float(
    _nax.get("severity_confidence_threshold", 0.9)
)

# Autonomy control
_netalertx_mode = _nax.get("mode", "")
_NETALERTX_MODE_MAP: dict[str, int] = {"diagnose": 0, "auto_fix": 2, "autonomous": 3}
_autonomy_raw = _agent.get("autonomy_level", None)
if _netalertx_mode in _NETALERTX_MODE_MAP and _autonomy_raw is None:
    import logging as _logging

    _logging.warning(
        "config: netalertx.mode is deprecated; migrate to agent.autonomy_level"
    )
    _autonomy_raw = _NETALERTX_MODE_MAP[_netalertx_mode]
AUTONOMY_LEVEL: int = int(_autonomy_raw if _autonomy_raw is not None else 1)
AUTO_APPLY_CONFIDENCE_THRESHOLD: float = float(
    _agent.get("auto_apply_confidence_threshold", 0.85)
)

# Escalation routing when the agent is stuck and calls request_escalation()
ESCALATION_PREFERENCE: str = str(_agent.get("escalation_preference", "hitl"))

# MCP server — expose diagnostic tools to HA's conversation agents
_mcp = _cfg.get("mcp", {})
MCP_ENABLED: bool = bool(_mcp.get("enabled", False))
MCP_PORT: int = int(_mcp.get("port", 8765))
MCP_TOKEN: str = str(_mcp.get("token", ""))
