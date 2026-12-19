"""Tool registry for the agent tool-calling loop (Phase 14 / items 42–43).

Pydantic schemas: ToolDefinition, ToolCall, ToolResult, AgentStep, AgentLoopResult.
ToolRegistry: maintains tool definitions and produces Ollama-compatible JSON schemas.
Standard tool definitions for both HA and NetAlertX pipelines.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Pydantic schemas — item 42
# ---------------------------------------------------------------------------


class FixEnrichment(BaseModel):
    relevant_config_section: str
    explanation: str
    confidence: Literal["high", "medium", "low"]
    suggested_fix_summary: str | None = None


class ToolCall(BaseModel):
    name: str
    arguments: dict[str, Any] = {}


class ToolResult(BaseModel):
    tool_name: str
    success: bool
    output: str
    error: str | None = None
    awaiting_approval: bool = False
    discard_previous: bool = False


class AgentStep(BaseModel):
    step_number: int
    tool_call: ToolCall
    tool_result: ToolResult
    timestamp: float


AgentLoopOutcome = Literal[
    "success",
    "exhausted",
    "timeout",
    "fix_failed",
    "awaiting_approval",
    "stuck",
    "failed",
    "error",
    "finish_invalid",
]


class AgentLoopResult(BaseModel):
    outcome: AgentLoopOutcome
    steps: list[AgentStep] = []
    episode_stub: dict[str, Any] | None = None
    episode_id: str | None = None
    capability_gap: bool = False
    gap_description: str = ""
    llm_captures: list[Any] = []  # list[LLMCallRecord] when capture_llm=True
    tool_call_records: list[Any] = []  # list[ToolCallRecord] when capture_llm=True
    debug_log_path: str | None = None  # path to HTML episode file when capture_llm=True
    top_retrieved_signature: str = (
        ""  # top strategy chunk signature from pre-inject (S4b)
    )
    stuck_reason: str = (
        ""  # "host_sleep" when a per-call timeout was caused by Mac sleep
    )
    # Schema-v2 debug episode meta + full message history (capture_llm=True only);
    # lets the chat endpoint write its own episode without rebuilding either.
    debug_session_meta: dict[str, Any] = {}
    debug_messages: list[Any] = []


class ToolDefinition(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any]


# ---------------------------------------------------------------------------
# ToolRegistry
# ---------------------------------------------------------------------------


class ToolRegistry:
    """Maintains tool definitions and produces Ollama-compatible schemas."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        self._tools[tool.name] = tool

    def get_ollama_tools(self) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in self._tools.values()
        ]

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def __contains__(self, name: str) -> bool:
        return name in self._tools


# ---------------------------------------------------------------------------
# Tool definitions — item 42
# ---------------------------------------------------------------------------

READ_CONFIG = ToolDefinition(
    name="read_config",
    description="Fetch a Home Assistant config file via SFTP.",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Remote path to the config file (e.g. /config/configuration.yaml)",
            }
        },
        "required": ["path"],
    },
)

READ_LOGS = ToolDefinition(
    name="read_logs",
    description=(
        "Tail N recent lines from an HA log source over SSH. "
        "log_source: 'ha_core' (default), 'ha_supervisor', 'ha_host' (HAOS journal; 'ha_os' is an alias), "
        "'ha_host_prev_boot' (the end of the previous boot's host journal, to see why "
        "the host went down), or 'ha_app'. "
        "When log_source='ha_app', also pass addon_slug (e.g. 'core_mosquitto'). "
        "Pass domain (e.g. 'tuya') to keep only that integration's records from the "
        "last 500 lines, so other integrations' tracebacks don't drown them out. "
        "Use list_log_sources to discover valid addon slugs."
    ),
    parameters={
        "type": "object",
        "properties": {
            "lines": {
                "type": "integer",
                "description": "Number of lines to tail (default 100, max 500)",
            },
            "log_source": {
                "type": "string",
                "enum": [
                    "ha_core",
                    "ha_supervisor",
                    "ha_os",
                    "ha_host",
                    "ha_host_prev_boot",
                    "ha_app",
                ],
                "description": "Which HA log source to read (default 'ha_core')",
            },
            "addon_slug": {
                "type": "string",
                "description": "Required when log_source='ha_app' (e.g. 'core_mosquitto')",
            },
            "domain": {
                "type": "string",
                "description": (
                    "Optional integration domain (e.g. 'tuya'): return only log "
                    "records mentioning it"
                ),
            },
        },
        "required": [],
    },
)

LIST_LOG_SOURCES = ToolDefinition(
    name="list_log_sources",
    description=(
        "List all available HA log sources. Returns always-available system sources "
        "(ha_core, ha_supervisor, ha_os, ha_host) plus per-app sources discovered via "
        "'ha apps list'. Use the returned slugs with search_log or read_logs."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
)

RUN_HA_COMMAND = ToolDefinition(
    name="run_ha_command",
    description=(
        "Run an allowlisted HA CLI subcommand and return stdout. "
        "Read-only commands (run directly): "
        "ha core check (config validation, takes 45-60s — use only when necessary), "
        "ha core info, ha core info --raw-json, "
        "ha core stats [--raw-json] (Core RAM/CPU), "
        "ha supervisor stats [--raw-json], ha dns stats [--raw-json], "
        "ha audio stats [--raw-json], ha multicast stats [--raw-json], "
        "ha observer stats [--raw-json], ha cli stats [--raw-json], "
        "ha host info [--raw-json] (disk/eMMC/boot info), "
        "ha resolution info [--raw-json] (Supervisor health issues), "
        "ha backups list, ha apps list, "
        "ha apps info <slug> (info for a specific installed app), "
        "ha apps stats <slug> [--raw-json] (RAM/CPU for a running app), "
        "ha os info, "
        "ha os boards rpi firmware [--raw-json] / ha os boards raspberrypi firmware [--raw-json] (RPi EEPROM firmware info), "
        "ha refresh-updates (clears Supervisor's stale version cache; use when latest_version lags a known release). "
        "State-changing commands (require approval at non-autonomous levels): "
        "ha core restart, ha core stop, "
        "ha supervisor repair (alias: ha su repair), "
        "ha resolution healthcheck (re-run Supervisor health checks, LOW risk), "
        "ha resolution suggestion apply <uuid> (apply a Supervisor suggestion, MEDIUM), "
        "ha resolution issue dismiss <uuid> (dismiss a known-benign Supervisor issue, LOW), "
        "ha apps restart <slug> (restart a specific app, MEDIUM). "
        "To create a backup use trigger_backup instead."
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The full ha CLI command to run",
            },
            "reason": {
                "type": "string",
                "description": "Brief justification (required for state-changing commands)",
            },
        },
        "required": ["command"],
    },
)

TRIGGER_BACKUP = ToolDefinition(
    name="trigger_backup",
    description=(
        "Create a full HA backup via the Pueo backup chain: "
        "triggers ha backup new with a timestamped name, records the slug in the "
        "local backup registry, SFTP-offloads the .tar to the local backups/ "
        "directory with SHA-256 verification, enforces HA retention, and purges "
        "old local archives. Use this instead of run_ha_command for backups."
    ),
    parameters={
        "type": "object",
        "properties": {},
        "required": [],
    },
)

READ_FILE = ToolDefinition(
    name="read_file",
    description=(
        "Read an arbitrary remote file. " "Allowed directories: /config/, /backup/."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Remote file path (must be under /config/ or /backup/)",
            }
        },
        "required": ["path"],
    },
)

QUERY_NETALERTX = ToolDefinition(
    name="query_netalertx",
    description="Fetch NetAlertX health, device, or event data via the API.",
    parameters={
        "type": "object",
        "properties": {
            "query_type": {
                "type": "string",
                "enum": ["health", "devices", "events"],
                "description": "What data to fetch from NetAlertX",
            }
        },
        "required": ["query_type"],
    },
)

APPLY_FIX = ToolDefinition(
    name="apply_fix",
    description=(
        "Write proposed YAML to the HA config sandbox, validate via 'ha core check', "
        "then atomically swap to production. Always triggers a backup first. "
        "May be called at most once per loop run. "
        "Requires approval unless autonomy level permits auto-execution."
    ),
    parameters={
        "type": "object",
        "properties": {
            "yaml_content": {
                "type": "string",
                "description": "The complete corrected YAML to write to production",
            },
            "description": {
                "type": "string",
                "description": "Brief description of what this fix changes",
            },
        },
        "required": ["yaml_content", "description"],
    },
)

VERIFY_FIX = ToolDefinition(
    name="verify_fix",
    description="Run 'ha core check' and return pass/fail status.",
    parameters={
        "type": "object",
        "properties": {},
        "required": [],
    },
)

FINISH_REPAIR = ToolDefinition(
    name="finish_repair",
    description=(
        "Signal that the repair session is complete. "
        "Call when you are done investigating and/or applying a fix. "
        "Set capability_gap=true and describe the gap when the needed tool or capability "
        "does not exist — this automatically triggers a code-proposal flow."
    ),
    parameters={
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "Summary of what was found and what action was taken",
            },
            "action_taken": {
                "type": "string",
                "enum": ["fixed", "no_fix_needed", "fix_failed", "needs_human"],
                "description": "Outcome of the repair attempt",
            },
            "capability_gap": {
                "type": "boolean",
                "description": (
                    "Set to true when the agent encountered a failure mode for which "
                    "no existing tool or capability exists. Triggers automatic code-proposal."
                ),
            },
            "gap_description": {
                "type": "string",
                "description": (
                    "Plain-English description of the missing capability: what tool or "
                    "action would be needed to resolve the issue."
                ),
            },
            "runbook_followed": {
                "type": "string",
                "description": (
                    "The strategy_id (shown as [id=…] on retrieved knowledge chunks) "
                    "of the runbook you actually followed during this session. "
                    "Pass 'none' if no runbook was relevant or found."
                ),
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
            "entries_applied": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "IDs of runbook entries you actually applied (from the entry_id: prefix "
                    "in the injected runbook). When present, failure blame goes only to "
                    "these entries instead of all shown entries."
                ),
            },
        },
        "required": ["summary", "action_taken"],
    },
)

QUERY_KNOWLEDGE = ToolDefinition(
    name="query_knowledge",
    description=(
        "Query the local RAG knowledge base for HA breaking changes, integration docs, "
        "runbooks, repair history, developer docs, and HA best practices. "
        "Use query_type to route to the most relevant collections: "
        "'diagnostic' for error/repair queries (repair history + release notes + integration docs + best practices); "
        "'procedural' for how-to/implementation queries (developer docs + concepts + integration docs + best practices); "
        "'generative' for automation/template authoring (concepts + integration docs + strategies + best practices); "
        "'version_check' for breaking-change queries about a specific HA version (release notes only). "
        "Omit query_type to search all collections. "
        "IMPORTANT: call query_knowledge with query_type='generative' before proposing any automation or "
        "config YAML change — ha_best_practices contains deprecated-API warnings (e.g. removed triggers, "
        "renamed keys) that prevent generating YAML using removed APIs. "
        "Pass ha_version (e.g. '2026.9.0') to boost results matching that HA version and penalise "
        "content older than 12 months; auto-detected from the running HA instance when omitted. "
        "Pass integration_filter to scope results to specific domains."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search query text",
            },
            "query_type": {
                "type": "string",
                "enum": ["diagnostic", "procedural", "generative", "version_check"],
                "description": (
                    "Route query to relevant collections: "
                    "'diagnostic' = repair_history + ha_release_notes + ha_integration_docs + ha_best_practices; "
                    "'procedural' = ha_developer_docs + ha_concepts + ha_integration_docs + ha_best_practices; "
                    "'generative' = ha_concepts + ha_integration_docs + strategies + ha_best_practices; "
                    "'version_check' = ha_release_notes only"
                ),
            },
            "ha_version": {
                "type": "string",
                "description": (
                    "Optional HA version string (e.g. '2026.9.0'). Boosts chunks whose version "
                    "range includes this version (1.2×) and penalises chunks older than 12 months "
                    "(0.5×). Auto-detected from the running instance when omitted."
                ),
            },
            "integration_filter": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Optional list of integration domains to filter results "
                    "(e.g. ['zha', 'mqtt'])"
                ),
            },
        },
        "required": ["query"],
    },
)

# ---------------------------------------------------------------------------
# Conversational agent tools (items 66–71)
# ---------------------------------------------------------------------------

REMEMBER = ToolDefinition(
    name="remember",
    description="Store a named piece of information in persistent agent memory.",
    parameters={
        "type": "object",
        "properties": {
            "key": {
                "type": "string",
                "description": "Short label for this memory entry",
            },
            "content": {
                "type": "string",
                "description": "The information to remember",
            },
        },
        "required": ["key", "content"],
    },
)

# remember() for automated investigations: the fact must be grounded in an output of
# evidence_tool from this session (#993).  Chat keeps REMEMBER.
REMEMBER_GROUNDED = ToolDefinition(
    name="remember",
    description=(
        "Store an instance fact that a tool output from this session shows, e.g. "
        "an entity_id, a version or an error the log printed. Use the output's exact "
        "names and values. Never store a cause you inferred; the fact is rejected "
        "unless evidence_tool's output contains it."
    ),
    parameters={
        "type": "object",
        "properties": {
            "key": {
                "type": "string",
                "description": "Short label, e.g. '<domain>_quirk'",
            },
            "content": {
                "type": "string",
                "description": "The fact, in the tool output's own terms",
            },
            "evidence_tool": {
                "type": "string",
                "description": (
                    "Name of the tool you already called this session whose output "
                    "shows the fact (e.g. 'read_logs')"
                ),
            },
        },
        "required": ["key", "content", "evidence_tool"],
    },
)

RECALL = ToolDefinition(
    name="recall",
    description=(
        "Search persistent agent memory by keyword. "
        "Returns matching entries ordered by most recent first."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keyword or phrase to search for in stored memories",
            }
        },
        "required": ["query"],
    },
)

GET_HA_PROFILE = ToolDefinition(
    name="get_ha_profile",
    description=(
        "Return HA environment info. With no arguments, returns a compact summary "
        "(version, OS, Supervisor, config key names, and counts of integrations/config entries). "
        "Pass field= to retrieve one large list in full."
    ),
    parameters={
        "type": "object",
        "properties": {
            "field": {
                "type": "string",
                "enum": [
                    "installed_integrations",
                    "hacs_integrations",
                    "config_entries",
                ],
                "description": (
                    "Optional. Which large list to retrieve in full. "
                    "Omit to get the compact summary."
                ),
            }
        },
        "required": [],
    },
)

SEARCH_INTEGRATIONS = ToolDefinition(
    name="search_integrations",
    description=(
        "Search installed integrations and HACS add-ons by name (partial, case-insensitive match). "
        "Use this instead of get_ha_profile when you need to check whether a specific "
        "integration is present."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Partial name to search for (case-insensitive).",
            }
        },
        "required": ["query"],
    },
)

GET_ENTITY_HISTORY = ToolDefinition(
    name="get_entity_history",
    description=(
        "Return the state history for one entity over the last N hours as compacted "
        "transitions (timestamp → state). Useful for spotting intermittent failures, "
        "unavailability windows, or unexpected state changes. "
        "Requires a HA REST API token."
    ),
    parameters={
        "type": "object",
        "properties": {
            "entity_id": {
                "type": "string",
                "description": "Entity ID (e.g. 'sensor.temperature')",
            },
            "hours": {
                "type": "number",
                "description": "How many hours of history to fetch (default 6, max 48)",
            },
        },
        "required": ["entity_id"],
    },
)

GET_LOGBOOK = ToolDefinition(
    name="get_logbook",
    description=(
        "Return HA logbook entries for one entity over the last N hours. "
        "Logbook entries describe what happened (automation triggered, service called, etc.) "
        "and are more human-readable than raw state history. "
        "Requires a HA REST API token."
    ),
    parameters={
        "type": "object",
        "properties": {
            "entity_id": {
                "type": "string",
                "description": "Entity ID to filter entries for",
            },
            "hours": {
                "type": "number",
                "description": "How many hours of logbook to fetch (default 6, max 48)",
            },
        },
        "required": ["entity_id"],
    },
)

RENDER_HA_TEMPLATE = ToolDefinition(
    name="render_ha_template",
    description=(
        "Render a Jinja2 template using the live HA template engine. "
        "Use to inspect entity states, attributes, or evaluate template expressions. "
        "Read-only — never use to call services or trigger actions. "
        "Template must be ≤ 2 KB. "
        "Requires a HA REST API token."
    ),
    parameters={
        "type": "object",
        "properties": {
            "template": {
                "type": "string",
                "description": "Jinja2 template string (e.g. '{{ states(\"sun.sun\") }}')",
            }
        },
        "required": ["template"],
    },
)

GET_SYSTEM_ERROR_LOG = ToolDefinition(
    name="get_system_error_log",
    description=(
        "Return structured HA system log entries grouped by logger. "
        "Shows count, first/last seen, and the latest message per logger. "
        "Use when diagnosing integration errors, startup failures, or unexplained HA restarts. "
        "Requires a HA WebSocket connection."
    ),
    parameters={
        "type": "object",
        "properties": {
            "level": {
                "type": "string",
                "description": (
                    "Minimum log level to include: DEBUG, INFO, WARNING, ERROR, or CRITICAL "
                    "(default ERROR)"
                ),
            },
            "limit": {
                "type": "integer",
                "description": "Max number of logger groups to return (default 20, max 100)",
            },
            "logger_filter": {
                "type": "string",
                "description": "Optional substring to filter logger names (e.g. 'zha', 'mqtt')",
            },
        },
        "required": [],
    },
)

GET_AREA_LAYOUT = ToolDefinition(
    name="get_area_layout",
    description=(
        "Return the HA area/floor/label layout. "
        "Without 'area': lists all floors with their areas and per-area device/entity counts. "
        "With 'area': returns the devices and entities assigned to that named area, "
        "with their labels resolved. "
        "Use when diagnosing entity placement, finding what's in a room, or "
        "understanding the physical layout of the home. "
        "Requires a HA WebSocket connection."
    ),
    parameters={
        "type": "object",
        "properties": {
            "area": {
                "type": "string",
                "description": (
                    "Area name (e.g. 'Kitchen'). Case-insensitive. "
                    "Omit to get the full layout overview."
                ),
            }
        },
        "required": [],
    },
)

GET_AUTOMATION_TRACES = ToolDefinition(
    name="get_automation_traces",
    description=(
        "Retrieve execution trace history for an automation or script. "
        "Pass only 'entity_id' to list the last 10 runs with start time, outcome state, "
        "script_execution result, and any error. "
        "Pass 'entity_id' and 'run_id' to see a condensed step-by-step trace: "
        "trigger, each condition with its result, each action step, and the error if any. "
        "Use as the FIRST tool when diagnosing 'automation didn't fire' or 'script failed' problems. "
        "Works for both automations (automation.*) and scripts (script.*). "
        "Requires a HA WebSocket connection."
    ),
    parameters={
        "type": "object",
        "properties": {
            "entity_id": {
                "type": "string",
                "description": (
                    "The full entity_id of the automation or script, "
                    "e.g. 'automation.turn_on_lights' or 'script.morning_routine'."
                ),
            },
            "run_id": {
                "type": "string",
                "description": (
                    "Specific run_id from a prior list call. "
                    "Omit to list recent runs."
                ),
            },
        },
        "required": ["entity_id"],
    },
)

GET_INTEGRATION_DIAGNOSTICS = ToolDefinition(
    name="get_integration_diagnostics",
    description=(
        "Fetch the HA diagnostics payload for a config entry (integration instance). "
        "Pass the domain name (e.g. 'hue') or a specific entry_id. "
        "Resolves the entry via the WS config-entry registry when only a domain is given, "
        "choosing the first active entry for that domain. "
        "Sensitive keys (token, password, api_key, secret) are automatically redacted. "
        "Use to inspect misconfigured integrations, debug auth failures, or understand "
        "what data an integration is currently reporting. "
        "Requires both REST and WS clients."
    ),
    parameters={
        "type": "object",
        "properties": {
            "domain_or_entry_id": {
                "type": "string",
                "description": (
                    "Integration domain name (e.g. 'hue', 'zwave_js') or a full "
                    "config entry ID (a UUID string). If a domain is given, the first "
                    "active config entry for that domain is used."
                ),
            },
        },
        "required": ["domain_or_entry_id"],
    },
)

RELOAD_INTEGRATION = ToolDefinition(
    name="reload_integration",
    description=(
        "Reload a HA config entry (integration instance), restarting it without a "
        "full HA Core restart. Queues an approval card (risk MEDIUM) before acting. "
        "Pass the domain name or entry_id and a brief reason. "
        "Use when an integration is stuck, showing unavailable entities, or after a "
        "config change that requires a reload. "
        "Requires both REST and WS clients."
    ),
    parameters={
        "type": "object",
        "properties": {
            "domain_or_entry_id": {
                "type": "string",
                "description": (
                    "Integration domain name (e.g. 'hue') or a full config entry ID."
                ),
            },
            "reason": {
                "type": "string",
                "description": "Brief explanation of why this reload is needed.",
            },
        },
        "required": ["domain_or_entry_id", "reason"],
    },
)

CALL_SERVICE = ToolDefinition(
    name="call_service",
    description=(
        "Call a Home Assistant service.  The service risk is classified before execution: "
        "LOW-risk services (lights, switches, fans, covers, notify) auto-execute at GUIDED+ "
        "autonomy; MEDIUM-risk (automations, scripts, scenes, homeassistant.reload_*) "
        "queue an approval card unless autonomy is AUTONOMOUS; HIGH-risk queues a card "
        "at all levels below AUTONOMOUS.  Some services are permanently blocked "
        "(homeassistant.restart/stop, hassio.*, backup.*, recorder.purge*, update.install, "
        "shell_command.*, python_script.*, pyscript.*) — use dedicated tools for those. "
        "Pass 'data' for service parameters and 'target' to restrict which entities "
        "the service acts on. Always provide a brief reason."
    ),
    parameters={
        "type": "object",
        "properties": {
            "domain": {
                "type": "string",
                "description": "Service domain (e.g. 'light', 'switch', 'automation').",
            },
            "service": {
                "type": "string",
                "description": "Service name within the domain (e.g. 'turn_on', 'trigger').",
            },
            "data": {
                "type": "object",
                "description": (
                    'Service-specific parameters (e.g. {"brightness_pct": 80}). '
                    "Omit or pass {} if none required."
                ),
            },
            "target": {
                "type": "object",
                "description": (
                    "Target entities, devices, or areas "
                    '(e.g. {"entity_id": "light.living_room"}). '
                    "Omit if the service acts globally."
                ),
            },
            "reason": {
                "type": "string",
                "description": "Brief explanation of why this service call is needed.",
            },
        },
        "required": ["domain", "service", "reason"],
    },
)

PROPOSE_AUTOMATION = ToolDefinition(
    name="propose_automation",
    description=(
        "Draft a new Home Assistant automation and send it for human approval. "
        "Validates triggers/conditions/actions via HA validate_config before raising the card. "
        "On approval, creates a backup, writes the automation to HA storage, and reloads. "
        "Always include alias, description, mode, trigger, and action. "
        "condition is optional."
    ),
    parameters={
        "type": "object",
        "properties": {
            "alias": {
                "type": "string",
                "description": "Human-readable automation name",
            },
            "description": {
                "type": "string",
                "description": "One-sentence purpose of this automation",
            },
            "mode": {
                "type": "string",
                "enum": ["single", "restart", "queued", "parallel"],
                "description": "Execution mode; 'single' is the safe default",
            },
            "trigger": {
                "type": "array",
                "description": "List of trigger objects",
            },
            "condition": {
                "type": "array",
                "description": "List of condition objects (optional)",
            },
            "action": {
                "type": "array",
                "description": "List of action objects",
            },
        },
        "required": ["alias", "description", "mode", "trigger", "action"],
    },
)

GET_RECENT_EVENTS = ToolDefinition(
    name="get_recent_events",
    description=(
        "Query the live HA event stream ring buffer for recent events. "
        "Useful for checking whether automations triggered, entities went unavailable, "
        "updates became available, or repairs were registered. "
        "Events are filtered to: state_changed (update.* entities and unavailable/unknown "
        "states only), repairs_issue_registry_updated, automation_triggered, and "
        "persistent_notification_event. "
        "Returns the most recent events, newest first. "
        "Returns an error if the event subscriber is not enabled (HA_EVENT_SUBSCRIBE=false "
        "or HA_API_TOKEN not set)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "event_type": {
                "type": "string",
                "description": (
                    "Filter to a specific event type: 'state_changed', "
                    "'repairs_issue_registry_updated', 'automation_triggered', "
                    "or 'persistent_notification_event'. Omit to return all types."
                ),
            },
            "entity_id": {
                "type": "string",
                "description": (
                    "Filter to events for a specific entity_id or notification_id. "
                    "Omit to return events for all entities."
                ),
            },
            "limit": {
                "type": "integer",
                "description": "Maximum number of events to return (default 20, max 100).",
            },
        },
        "required": [],
    },
)

GET_DASHBOARD_ENTITY_HEALTH = ToolDefinition(
    name="get_dashboard_entity_health",
    description=(
        "Check HA Lovelace dashboards for entity references that no longer exist or are "
        "disabled in the entity registry. Returns missing/disabled entities with "
        "dashboard/view/card location plus fuzzy candidate replacements from the same domain. "
        "Use when the user reports 'Entity not found' in a dashboard or Lovelace card. "
        "Pass 'dashboard' and 'view' to target the exact tab the user is looking at."
    ),
    parameters={
        "type": "object",
        "properties": {
            "dashboard": {
                "type": "string",
                "description": (
                    "Optional dashboard identifier — the display name (e.g. 'Dashy') "
                    "or URL path (e.g. 'lovelace'). Matched case-insensitively. "
                    "Omit to check all dashboards."
                ),
            },
            "view": {
                "type": "string",
                "description": (
                    "Optional view/tab title or URL path to limit the check to a single tab "
                    "(e.g. 'Main', 'Home', 'main'). Matched case-insensitively against both "
                    "the view title and its URL slug. Omit to check all views."
                ),
            },
        },
        "required": [],
    },
)

GET_DASHBOARD_CONFIG = ToolDefinition(
    name="get_dashboard_config",
    description=(
        "Return the raw Lovelace card config for a named dashboard (or one specific view). "
        "Use this before proposing a dashboard edit — it shows the current cards JSON so you "
        "can confirm which card holds a stale entity_id. "
        "Pass 'dashboard' and optionally 'view' to target exactly what the user is looking at. "
        "Returns the cards JSON trimmed to the token budget."
    ),
    parameters={
        "type": "object",
        "properties": {
            "dashboard": {
                "type": "string",
                "description": (
                    "Dashboard display name (e.g. 'Dashy') or URL path (e.g. 'dashboard-dashy'). "
                    "Matched case-insensitively. Returns an error listing known dashboards when "
                    "not found. Omit to fetch the default dashboard."
                ),
            },
            "view": {
                "type": "string",
                "description": (
                    "Optional view/tab title or URL path to limit output to one tab. "
                    "Matched case-insensitively. Returns an error listing available views when "
                    "not found."
                ),
            },
        },
        "required": [],
    },
)

PROPOSE_DASHBOARD_EDIT = ToolDefinition(
    name="propose_dashboard_edit",
    description=(
        "Propose replacing or removing a stale entity reference in a Lovelace dashboard. "
        "Validates that the dashboard exists, the old entity is present in it, and (for a "
        "replace) the new entity exists in the registry. Then queues a HITL Approve card "
        "so the user can confirm the change before Pueo writes anything. "
        "Dashboard edits are protected by a local JSON snapshot with a Restore action — "
        "no full HA backup is required. "
        "Call get_dashboard_config first to confirm the stale entity_id before proposing."
    ),
    parameters={
        "type": "object",
        "properties": {
            "dashboard": {
                "type": "string",
                "description": (
                    "Dashboard display name (e.g. 'Dashy') or URL path "
                    "(e.g. 'dashboard-dashy'). Matched case-insensitively. "
                    "Omit for the default dashboard."
                ),
            },
            "old_entity_id": {
                "type": "string",
                "description": "The stale entity_id to replace or remove.",
            },
            "new_entity_id": {
                "type": "string",
                "description": (
                    "The replacement entity_id. Omit (or pass null) to remove the "
                    "old entity reference without replacing it."
                ),
            },
            "reason": {
                "type": "string",
                "description": (
                    "One-sentence explanation for the user: why this entity is stale "
                    "and what the replacement is (e.g. 'old entity was a switch_as_x "
                    "helper; replaced by the new Matter switch'). ≤160 chars."
                ),
            },
            "was_switch_as_x": {
                "type": "boolean",
                "description": (
                    "Set to true when the old entity was a 'show switch as X' helper "
                    "(switch_as_x) and the replacement is a plain switch. The card will "
                    "note that the helper can be recreated in HA → Helpers."
                ),
            },
        },
        "required": ["old_entity_id", "reason"],
    },
)

EXECUTE_LOCAL_PYTHON = ToolDefinition(
    name="execute_local_python",
    description=(
        "Run a Python snippet locally in the Pueo virtualenv for diagnostic analysis. "
        "The script runs with all Pueo utilities available; import paths: "
        "utils.ha.lovelace_utils, utils.ha.ha_rest_client, etc. "
        "Config constants are accessed as module attributes: config.HA_HOST, "
        "config.HA_API_TOKEN (there is no config.load() function). "
        "Use this to cross-reference multiple HA data sources, test Pueo utilities against real "
        "HA data, or analyze raw .storage/ files fetched with read_file. "
        "HARD RULES — the script must not violate any of these:\n"
        "1. READ-ONLY: never write, delete, or move files outside the temp directory.\n"
        "2. NO HA STATE CHANGES: never run HA commands (ha core restart, ha config save, etc.) "
        "from within the script — use run_ha_command for any actions so they go through the "
        "safety gate. SSH connections in the script are for reading only.\n"
        "3. ANALYSIS ONLY: the script returns findings; it does not take action. "
        "Use the output to inform a subsequent tool call.\n"
        "Output (stdout + stderr) is returned, capped at 8000 characters. Timeout: 60s."
    ),
    parameters={
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": "Python source code to execute",
            },
            "description": {
                "type": "string",
                "description": "One-line description of what this script analyzes",
            },
        },
        "required": ["code", "description"],
    },
)

GET_DISK_USAGE = ToolDefinition(
    name="get_disk_usage",
    description=(
        "Fetch the current HA disk usage breakdown: total/free space and per-path "
        "sizes for backups, config & DB, addon data, and shared storage. "
        "Call this first when answering any question about disk space or storage."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
)

FINISH_CHAT = ToolDefinition(
    name="finish_chat",
    description=(
        "Deliver your response to the user. This is the ONLY way the user "
        "sees your answer — plain text responses are invisible to them. "
        "Always call this as your final action with a complete, helpful summary."
    ),
    parameters={
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "Plain-language summary of findings or actions taken",
            },
            "runbook_followed": {
                "type": "string",
                "description": (
                    "The strategy_id (shown as [id=…] on retrieved knowledge chunks) "
                    "of the runbook you actually followed. Pass 'none' if none applied."
                ),
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
        },
        "required": ["summary"],
    },
)

SWITCH_MODEL = ToolDefinition(
    name="switch_model",
    description=(
        "Switch the active Ollama model used for reasoning. "
        "Omit model_name to auto-select the best model for this hardware. "
        "Pass model_name to switch to a specific installed model. "
        "The change takes effect immediately and persists to config.yaml."
    ),
    parameters={
        "type": "object",
        "properties": {
            "model_name": {
                "type": "string",
                "description": (
                    "Exact Ollama model name (e.g. 'qwen2.5-coder:32b'). "
                    "Omit to auto-select based on hardware."
                ),
            }
        },
        "required": [],
    },
)

# Code sandbox tools — ToolDefinitions defined here; executor methods in items 70–71.

READ_SOURCE = ToolDefinition(
    name="read_source",
    description=(
        "Read a source file from the Pueo repository (not HA config files). "
        "Use read_file for files under /config on the HA host. "
        "Allowed extensions: .py, .yaml, .md, .toml, .txt. "
        "Returns up to 8000 characters."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Repo-relative path to read (e.g. utils/tool_registry.py)",
            }
        },
        "required": ["path"],
    },
)

PROPOSE_PATCH = ToolDefinition(
    name="propose_patch",
    description=(
        "Stage a proposed change to a Pueo source file. "
        "The patch is not applied to the live tree until sandbox_code passes "
        "and add_tool is called and approved."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Repo-relative path to modify",
            },
            "content": {
                "type": "string",
                "description": "Complete new content for the file",
            },
        },
        "required": ["path", "content"],
    },
)

SANDBOX_CODE = ToolDefinition(
    name="sandbox_code",
    description=(
        "Run the CI gate (black, flake8, mypy, pytest) against the pending patch "
        "in a temporary copy of the repo. Must be called before add_tool. "
        "Returns combined output and pass/fail status."
    ),
    parameters={
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": "Brief description of what the patch does",
            }
        },
        "required": ["description"],
    },
)

ADD_TOOL = ToolDefinition(
    name="add_tool",
    description=(
        "Register a new tool from the pending patch. "
        "Requires sandbox_code to have passed and CHAT_ALLOW_TOOL_REGISTRATION=true. "
        "Queues an approval card; the tool is available after the user approves."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Tool name (snake_case, unique)",
            },
            "description": {
                "type": "string",
                "description": "One-sentence description of what the tool does",
            },
            "parameters_schema": {
                "type": "string",
                "description": "JSON schema string for the tool's parameters",
            },
            "code": {
                "type": "string",
                "description": "Python source for the tool implementation",
            },
        },
        "required": ["name", "description", "parameters_schema", "code"],
    },
)

OPEN_PR = ToolDefinition(
    name="open_pr",
    description=(
        "Open a GitHub pull request for the pending patch after sandbox CI has passed. "
        "Requires sandbox_code to have passed first. "
        "Queues an approval card; the PR is opened after the user approves."
    ),
    parameters={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "PR title (one short sentence)",
            },
            "reason": {
                "type": "string",
                "description": "Why this change is needed (the 'why', not the 'what')",
            },
            "branch_name": {
                "type": "string",
                "description": (
                    "Git branch name to create (e.g. feat/add-foo-tool). "
                    "Auto-derived from title if omitted."
                ),
            },
        },
        "required": ["title", "reason"],
    },
)

FETCH_HA_DOCS = ToolDefinition(
    name="fetch_ha_docs",
    description=(
        "Fetch a Home Assistant component source file from the local cache "
        "(or live from GitHub in cloud/both mode). "
        "Allowed filenames: __init__.py, manifest.json, config_flow.py, const.py, "
        "strings.json, and any *.md file. "
        "Use this to look up a component's actual implementation when the knowledge "
        "base doesn't have enough detail (e.g. valid config key values in const.py)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "domain": {
                "type": "string",
                "description": "HA integration domain (e.g. 'zha', 'mqtt', 'hue')",
            },
            "filename": {
                "type": "string",
                "description": (
                    "File to fetch: __init__.py, manifest.json, config_flow.py, "
                    "const.py, strings.json, or a *.md filename"
                ),
            },
        },
        "required": ["domain", "filename"],
    },
)

FETCH_URL = ToolDefinition(
    name="fetch_url",
    description=(
        "Perform an HTTP GET to an external URL to verify a diagnosis or confirm that "
        "an external service has recovered. GET only. Blocked for private/loopback "
        "addresses. Response truncated at 8,000 characters. Requires "
        "ALLOW_DIAGNOSTIC_WAN=true (default)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "The URL to fetch (https:// or http://)",
            },
        },
        "required": ["url"],
    },
)

SEARCH_HA_DOCS = ToolDefinition(
    name="search_ha_docs",
    description=(
        "Search the Home Assistant documentation site for a question or topic. "
        "Call this after query_knowledge returns nothing relevant and fetch_ha_docs misses, "
        "as a last resort before concluding you don't know. "
        "Returns top 3–5 result titles, URLs, and short excerpts. "
        "Requires ALLOW_DIAGNOSTIC_WAN=true (default)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Natural-language question or topic to search for (e.g. 'Lovelace section card')",
            },
        },
        "required": ["query"],
    },
)

INVESTIGATE_DEVICE = ToolDefinition(
    name="investigate_device",
    description=(
        "Enrich a source IP address with all available device context: "
        "reverse DNS hostname, MAC address (from ARP table), OUI vendor name, "
        "randomized-MAC flag, NetAlertX device name, HA device registry name, "
        "and DHCP hostname from the gateway. "
        "Use this when a user asks about a device that attempted to log in or "
        "triggered a security notification."
    ),
    parameters={
        "type": "object",
        "properties": {
            "ip": {
                "type": "string",
                "description": "IPv4 or IPv6 address (e.g. '192.168.1.42')",
            },
        },
        "required": ["ip"],
    },
)

GET_NETWORK_PRESENCE = ToolDefinition(
    name="get_network_presence",
    description=(
        "Look up a device's current network presence in NetAlertX. "
        "Returns whether the device was seen on the last scan, its last-seen time, "
        "current IP, MAC, vendor, and whether its IP changed. "
        "Accepts a MAC address (aa:bb:cc:dd:ee:ff), IPv4 address, "
        "HA device ID (e.g. 'abc123'), or HA entity ID (e.g. 'sensor.foo'). "
        "Use this early in any device-offline investigation to determine whether "
        "the device is physically on the LAN (integration/cloud fault) or truly offline "
        "(power or Wi-Fi fault)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "identifier": {
                "type": "string",
                "description": (
                    "MAC address, IPv4 address, HA device ID, or HA entity ID "
                    "for the device to look up"
                ),
            },
        },
        "required": ["identifier"],
    },
)

# NetAlertX-specific tools used by the NetAlertX healer loop
RESTART_NETALERTX = ToolDefinition(
    name="restart_netalertx",
    description="Restart the NetAlertX Docker container and trigger a network rescan.",
    parameters={
        "type": "object",
        "properties": {},
        "required": [],
    },
)

READ_NETALERTX_CONF = ToolDefinition(
    name="read_netalertx_conf",
    description=(
        "Read the current NetAlertX app.conf from the HA host. "
        "Returns a redacted copy with API tokens, passwords and SMTP credentials masked. "
        "Use this to inspect conf values before calling rewrite_netalertx_conf."
    ),
    parameters={
        "type": "object",
        "properties": {},
        "required": [],
    },
)

REWRITE_NETALERTX_CONF = ToolDefinition(
    name="rewrite_netalertx_conf",
    description=(
        "Apply KEY=VALUE overrides to the NetAlertX app.conf file. "
        "Validates the result before writing."
    ),
    parameters={
        "type": "object",
        "properties": {
            "overrides": {
                "type": "object",
                "description": "Dict of KEY: value pairs to set in app.conf",
                "additionalProperties": {"type": "string"},
            }
        },
        "required": ["overrides"],
    },
)


SAVE_RUNBOOK = ToolDefinition(
    name="save_runbook",
    description=(
        "Record an investigation approach in the runbook library so future sessions can "
        "retrieve it via query_knowledge. Use type='candidate' when you used a novel approach "
        "that worked. Use type='gap' when query_knowledge returned nothing relevant OR when "
        "this session ends with outcome=failed — document what was tried and why you are stuck. "
        "Gap runbooks are MANDATORY on failure; they surface knowledge gaps to developers."
    ),
    parameters={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Short descriptive title (e.g. 'Diagnosing ZHA coordinator crash')",
            },
            "trigger_pattern": {
                "type": "string",
                "description": (
                    "Pattern or symptom that triggers this strategy "
                    "(e.g. 'ZHA integration unavailable after HA restart')"
                ),
            },
            "approach": {
                "type": "string",
                "description": (
                    "For candidate: step-by-step description of what worked and why. "
                    "For gap: what was tried, what was ruled out, and why further progress "
                    "was not possible."
                ),
            },
            "runbook_type": {
                "type": "string",
                "enum": ["candidate", "gap"],
                "description": (
                    "'candidate' — novel approach that succeeded, pending human review. "
                    "'gap' — failed session or empty KB result; documents what was tried."
                ),
            },
        },
        "required": ["title", "trigger_pattern", "approach"],
    },
)

READ_PUEO_LOG = ToolDefinition(
    name="read_pueo_log",
    description=(
        "Read recent lines from Pueo's own logs. "
        "Use for recent-tail reads or level filtering. "
        "For time-range analysis (e.g. 'what happened between 03:00 and 04:00'), "
        "use summarize_log_window instead — it filters by timestamp and aggregates by level. "
        "Default reads the structured JSON log (loop crashes, stream resets, etc.). "
        "Pass filename='pueo-stderr.log' to read raw uvicorn/FastAPI stderr output."
    ),
    parameters={
        "type": "object",
        "properties": {
            "lines": {
                "type": "integer",
                "description": "Number of recent lines to return (default 100, max 500)",
            },
            "level": {
                "type": "string",
                "enum": ["ERROR", "WARNING", "INFO"],
                "description": "Filter to only lines at this log level or above",
            },
            "filename": {
                "type": "string",
                "enum": ["pueo.log", "pueo-stderr.log"],
                "description": "Which Pueo log file to read (default 'pueo.log')",
            },
            "after": {
                "type": "string",
                "description": (
                    "ISO timestamp (YYYY-MM-DD HH:MM:SS or YYYY-MM-DDTHH:MM:SS): "
                    "return only lines at or after this time (pueo.log only)"
                ),
            },
            "before": {
                "type": "string",
                "description": (
                    "ISO timestamp (YYYY-MM-DD HH:MM:SS or YYYY-MM-DDTHH:MM:SS): "
                    "return only lines strictly before this time (pueo.log only)"
                ),
            },
        },
        "required": [],
    },
)

SEARCH_LOG = ToolDefinition(
    name="search_log",
    description=(
        "Search a log for lines matching a regex pattern. Returns matching lines with context. "
        "For time-range analysis use summarize_log_window instead. "
        "Sources: 'pueo' (Pueo JSON log), 'pueo_stderr' (Pueo uvicorn/ASGI stderr), "
        "'ha_core' (HA Core journal), 'ha_supervisor' (HA Supervisor daemon), "
        "'ha_host' (HAOS host journal: systemd, kernel, OS; 'ha_os' is an alias), "
        "'ha_app' (add-on log — also pass addon_slug, e.g. 'core_mosquitto')."
    ),
    parameters={
        "type": "object",
        "properties": {
            "log_name": {
                "type": "string",
                "enum": [
                    "pueo",
                    "pueo_stderr",
                    "ha_core",
                    "ha_supervisor",
                    "ha_os",
                    "ha_host",
                    "ha_app",
                ],
                "description": "Which log to search",
            },
            "pattern": {
                "type": "string",
                "description": "Regex pattern to match (case-insensitive)",
            },
            "addon_slug": {
                "type": "string",
                "description": "Add-on slug (required when log_name='ha_app', e.g. 'core_mosquitto')",
            },
            "context_lines": {
                "type": "integer",
                "description": "Number of surrounding lines to include with each match (default 2)",
            },
            "max_matches": {
                "type": "integer",
                "description": "Maximum number of matching lines to return (default 20)",
            },
        },
        "required": ["log_name", "pattern"],
    },
)

SUMMARIZE_LOG_WINDOW = ToolDefinition(
    name="summarize_log_window",
    description=(
        "Aggregate Pueo log lines for a specific time window. Returns counts by level, "
        "full text of ERROR and WARNING events, and a suppressed count for INFO lines. "
        "Output is bounded to ~400 tokens regardless of window size. "
        "This is the correct tool for time-range log analysis (e.g. 'what happened between "
        "03:00 and 04:00'). Use search_log for keyword/pattern search across the full log."
    ),
    parameters={
        "type": "object",
        "properties": {
            "log_name": {
                "type": "string",
                "enum": ["pueo", "pueo_stderr"],
                "description": "Which Pueo log file to summarize",
            },
            "after": {
                "type": "string",
                "description": (
                    "ISO timestamp (YYYY-MM-DD HH:MM:SS or YYYY-MM-DDTHH:MM:SS): "
                    "include lines at or after this time"
                ),
            },
            "before": {
                "type": "string",
                "description": (
                    "ISO timestamp (YYYY-MM-DD HH:MM:SS or YYYY-MM-DDTHH:MM:SS): "
                    "include lines strictly before this time"
                ),
            },
        },
        "required": ["log_name", "after", "before"],
    },
)

REQUEST_ESCALATION = ToolDefinition(
    name="request_escalation",
    description=(
        "Request escalation when you have exhausted all reasonable investigative paths "
        "and cannot make further progress. Routes per the escalation_preference config key: "
        "'hitl' creates an approval card for the user to continue; "
        "'cloud' triggers a cloud LLM escalation; "
        "'cloud_then_hitl' tries cloud first and falls back to HITL if billing is exceeded."
    ),
    parameters={
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": (
                    "One sentence explaining why further progress is not possible "
                    "(e.g. 'Evidence is contradictory and no runbook covers this combination')"
                ),
            },
            "current_hypothesis": {
                "type": "string",
                "description": "Best current hypothesis even if low-confidence (or empty string)",
            },
        },
        "required": ["reason"],
    },
)

INSPECT_CUSTOM_INTEGRATION = ToolDefinition(
    name="inspect_custom_integration",
    description=(
        "Read the local manifest.json, hacs.json, and translations "
        "(strings.json or translations/en.json) for a custom integration installed in "
        "/config/custom_components/<domain>/. Returns version, min HA version, "
        "config_flow flag, requirements, and all config-flow step labels. "
        "Use this before probe_config_flow to understand the flow steps."
    ),
    parameters={
        "type": "object",
        "properties": {
            "domain": {
                "type": "string",
                "description": "The custom integration domain (e.g. 'noaa_it_all', 'spook')",
            }
        },
        "required": ["domain"],
    },
)

PROBE_CONFIG_FLOW = ToolDefinition(
    name="probe_config_flow",
    description=(
        "Start a config flow for an integration and return a summary of the first step "
        "(menu options or form fields), then immediately abort — nothing is submitted. "
        "Never call this for integrations that do not support config_flow. "
        "Safe to call even when the first step is a menu: the probe never submits "
        "a choice, so no entry is created."
    ),
    parameters={
        "type": "object",
        "properties": {
            "domain": {
                "type": "string",
                "description": "The integration domain to probe (e.g. 'noaa_it_all')",
            }
        },
        "required": ["domain"],
    },
)

DISCARD_RESULT = ToolDefinition(
    name="discard_result",
    description=(
        "Remove the most recent tool result from the conversation history. "
        "Use when a tool returned something clearly not useful for this investigation "
        "(404 for wrong endpoint, version mismatch, wrong entity)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": "One-sentence explanation of why the result is not useful.",
            }
        },
        "required": ["reason"],
    },
)

FINISH_DIAGNOSIS = ToolDefinition(
    name="finish_diagnosis",
    description=(
        "Call when the configuration analysis is complete. "
        "Provide a structured assessment of the configuration validity and issues found."
    ),
    parameters={
        "type": "object",
        "properties": {
            "is_valid": {
                "type": "boolean",
                "description": "True if the config has no structural or deprecated flaws",
            },
            "severity": {
                "type": "string",
                "enum": ["NONE", "LOW", "MEDIUM", "CRITICAL"],
                "description": "Overall severity: NONE, LOW, MEDIUM, or CRITICAL",
            },
            "identified_issues": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of specific flaws, deprecated formats, or risks found",
            },
            "recommended_fix_yaml": {
                "type": "string",
                "description": "Corrected YAML snippet if applicable, or null",
            },
            "summary": {
                "type": "string",
                "description": "One-sentence conclusion summarising the diagnosis outcome.",
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
        },
        "required": ["is_valid", "severity", "identified_issues"],
    },
)

FINISH_IMPACT_ANALYSIS = ToolDefinition(
    name="finish_impact_analysis",
    description=(
        "Call when the breaking-change impact analysis is complete. "
        "Provide a structured assessment of which breaking changes affect this installation."
    ),
    parameters={
        "type": "object",
        "properties": {
            "affected_changes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "description": {"type": "string"},
                        "applies": {"type": "boolean"},
                        "reason": {"type": "string"},
                        "config_fix_yaml": {"type": "string"},
                        "fix_description": {"type": "string"},
                    },
                    "required": ["description", "applies", "reason"],
                },
                "description": "Breaking changes with their applicability assessment",
            },
            "instance_impact": {
                "type": "string",
                "enum": ["none", "low", "high"],
                "description": "'none', 'low', or 'high'",
            },
            "effective_safe_to_update": {
                "type": "boolean",
                "description": "True if the update can proceed safely given this config",
            },
            "summary": {
                "type": "string",
                "description": "One-paragraph summary of impact on this installation",
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
        },
        "required": [
            "affected_changes",
            "instance_impact",
            "effective_safe_to_update",
            "summary",
        ],
    },
)

FINISH_INSTALLER_DIAGNOSIS = ToolDefinition(
    name="finish_installer_diagnosis",
    description=(
        "Call this when the installer failure diagnosis is complete. "
        "Provide a structured analysis of the root cause and recommended action."
    ),
    parameters={
        "type": "object",
        "properties": {
            "primary_hypothesis": {
                "type": "string",
                "description": "Most likely cause in plain English",
            },
            "confidence": {
                "type": "number",
                "description": "Certainty 0.0–1.0. Below 0.6 means evidence is insufficient.",
            },
            "supporting_evidence": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Specific observations that support the hypothesis. Cite exact output.",
            },
            "alternative_hypotheses": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Other possible causes not ruled out by the evidence.",
            },
            "recommended_action": {
                "type": "string",
                "description": "Concrete, specific action to resolve the issue.",
            },
            "can_auto_fix": {
                "type": "boolean",
                "description": "True only if the fix is a single SSH command with no side effects.",
            },
            "auto_fix_command": {
                "type": "string",
                "description": "The exact SSH command to run if can_auto_fix is True.",
            },
            "verification_command": {
                "type": "string",
                "description": "SSH command to run after the fix to confirm it worked.",
            },
            "summary": {
                "type": "string",
                "description": "One-sentence summary of what was found.",
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
        },
        "required": [
            "primary_hypothesis",
            "confidence",
            "supporting_evidence",
            "alternative_hypotheses",
            "recommended_action",
            "can_auto_fix",
            "summary",
        ],
    },
)

FINISH_HEALTH_DIAGNOSIS = ToolDefinition(
    name="finish_health_diagnosis",
    description=(
        "Call this when the NetAlertX health diagnosis is complete. "
        "Provide a structured analysis of the identified problem."
    ),
    parameters={
        "type": "object",
        "properties": {
            "issue": {
                "type": "string",
                "description": "Short description of the identified problem.",
            },
            "severity": {
                "type": "string",
                "description": "LOW | MEDIUM | HIGH | CRITICAL",
            },
            "category": {
                "type": "string",
                "description": "networking | mqtt | database | version | ha_integration",
            },
            "recommended_fix": {
                "type": "string",
                "description": "Concrete remediation steps, including relevant commands or config changes.",
            },
            "affected_netalertx_version": {
                "type": "string",
                "description": "NetAlertX version from the health report, or 'unknown'.",
            },
            "summary": {
                "type": "string",
                "description": "One-sentence summary of the diagnosis.",
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
        },
        "required": [
            "issue",
            "severity",
            "category",
            "recommended_fix",
            "affected_netalertx_version",
            "summary",
        ],
    },
)


GET_OLLAMA_STATUS = ToolDefinition(
    name="get_ollama_status",
    description=(
        "Get the current Ollama status: which models are loaded in memory, their VRAM usage, "
        "and whether external processes are using Ollama alongside Pueo. "
        "Use this to understand resource constraints before deciding whether to run a heavy operation."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
)


CHECK_ENTITY_STATUS = ToolDefinition(
    name="check_entity_status",
    description=(
        "Check the status of a single entity: is it in the HA entity registry, does it have "
        "live state, and which config entries are related to its domain (including not-loaded "
        "entries and sub-platform relationships like sun.binary_sensor for binary_sensor.sun_rising). "
        "Use this to diagnose why an entity is not in the registry."
    ),
    parameters={
        "type": "object",
        "properties": {
            "entity_id": {
                "type": "string",
                "description": "The full entity_id to check (e.g. 'binary_sensor.sun_rising').",
            },
        },
        "required": ["entity_id"],
    },
)

GET_CONFIG_ENTRIES_ALL = ToolDefinition(
    name="get_config_entries_all",
    description=(
        "Fetch all HA config entries including those in not_loaded or failed state. "
        "Unlike get_ha_profile, this includes stale/failed integrations. "
        "Use this to find config entries that may explain why entities are unregistered."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
)

GET_HA_COMPONENTS = ToolDefinition(
    name="get_ha_components",
    description=(
        "Return the full list of loaded HA components (e.g. 'sun', 'sun.binary_sensor', "
        "'sensor', 'noaa_tides.sensor'). Sub-platform entries like 'sun.binary_sensor' indicate "
        "that the sun integration creates entities in the binary_sensor domain — those entities "
        "cannot have user-supplied unique_ids via YAML. Use this to detect sub-platform relationships."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
)

GET_STATISTICS = ToolDefinition(
    name="get_statistics",
    description=(
        "Return long-term recorder statistics for one or more entities over a time range. "
        "Useful for spotting stuck/drifting sensors, energy anomalies, and gaps in recorder data. "
        "Each period bucket contains the requested value types (mean, min, max, sum, state, change). "
        "Timestamps are milliseconds since the Unix epoch. "
        "Use period='hour' for recent diagnosis; 'day' or 'month' for trend analysis."
    ),
    parameters={
        "type": "object",
        "properties": {
            "statistic_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Entity or external statistic IDs to fetch "
                    "(e.g. ['sensor.energy_meter', 'sensor.water_usage'])"
                ),
            },
            "start_time": {
                "type": "string",
                "description": "Start of the period (ISO-8601 or 'YYYY-MM-DD HH:MM:SS')",
            },
            "end_time": {
                "type": "string",
                "description": "End of the period; omit to fetch from start_time to now",
            },
            "period": {
                "type": "string",
                "enum": ["5minute", "hour", "day", "week", "month"],
                "description": "Bucket size",
            },
            "types": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": [
                        "change",
                        "last_reset",
                        "max",
                        "mean",
                        "min",
                        "state",
                        "sum",
                    ],
                },
                "description": "Value types to include in each bucket",
            },
            "units": {
                "type": "object",
                "description": (
                    "Optional unit conversion map by device class "
                    '(e.g. {"energy": "kWh", "volume": "L"})'
                ),
            },
        },
        "required": ["statistic_ids", "start_time", "period", "types"],
    },
)

GET_SPOOK_ISSUES = ToolDefinition(
    name="get_spook_issues",
    description=(
        "Return repair issues and dead-entity analysis from the Spook custom integration "
        "(https://spook.boo). Spook surfaces richer HA health issues than the built-in repairs "
        "page: dead entity detection, entity registry problems, and automation health checks. "
        "Returns an informational message if Spook is not installed. "
        "Use this during any entity-registry or dead-entity investigation."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
)

GET_SENTINEL_ISSUES = ToolDefinition(
    name="get_sentinel_issues",
    description=(
        "Return integration and device health issues detected by HA Sentinel "
        "(https://github.com/GuiPoM/ha-sentinel, install via HACS). "
        "Sentinel monitors config entries, physical devices, and HA OS apps in real time, "
        "surfacing broken integrations as binary_sensor entities. "
        "Returns an informational message if Sentinel is not installed. "
        "Use during any investigation involving a broken integration or unavailable device."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
)

FINISH_LOVELACE_INVESTIGATION = ToolDefinition(
    name="finish_lovelace_investigation",
    description=(
        "Report investigation findings and create HITL cards for entity issues that need user attention. "
        "Call with an empty list if all suspicious entities are benign (no user action needed). "
        "Each finding groups one or more entities sharing the same root cause."
    ),
    parameters={
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "description": "List of finding objects; empty list if no issues found.",
                "items": {
                    "type": "object",
                    "properties": {
                        "entity_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Entity IDs sharing this root cause.",
                        },
                        "title": {
                            "type": "string",
                            "description": "Short title for the HITL card (≤80 chars).",
                        },
                        "description": {
                            "type": "string",
                            "description": "Plain-English explanation of the root cause.",
                        },
                        "suggested_actions": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Recommended actions for the user.",
                        },
                        "chat_needed": {
                            "type": "boolean",
                            "description": "True if human input is needed to resolve this issue.",
                        },
                        "initial_chat_message": {
                            "type": "string",
                            "description": (
                                "Pre-seeded message for the chat session if chat_needed=true. "
                                "Include the card_key so the chat agent can call resolve_hitl_card."
                            ),
                        },
                        "replacement_entity_id": {
                            "type": "string",
                            "description": (
                                "When the stale entity has an exact-name replacement "
                                "(shown as [exact] in the pre-injected context), pass "
                                "the replacement entity_id here. Pueo will queue a "
                                "dashboard_entity Approve card instead of an advisory. "
                                "Omit when no confident replacement is known."
                            ),
                        },
                    },
                    "required": [
                        "entity_ids",
                        "title",
                        "description",
                        "suggested_actions",
                        "chat_needed",
                        "initial_chat_message",
                    ],
                },
            },
            "summary": {
                "type": "string",
                "description": "One-sentence conclusion summarising the investigation outcome.",
            },
            "runbook_followed": {
                "type": "string",
                "description": (
                    "The strategy_id (shown as [id=…] on retrieved knowledge chunks) "
                    "of the runbook you actually followed. Pass 'none' if none applied."
                ),
            },
            "verification_question": {
                "type": "string",
                "description": (
                    "One yes/no question (≤120 chars) whose Yes confirms the root cause. "
                    "Ask only when you have a clear, testable conclusion the user can verify. "
                    "Example: 'Did the device come back online on its own after the Wi-Fi glitch?' "
                    "Omit for informational, already-resolved, or ambiguous outcomes."
                ),
            },
            "fact_if_yes": {
                "type": "string",
                "description": (
                    "Instance fact to store when the user answers Yes (≤200 chars). "
                    "A device- or integration-specific truth useful in future investigations. "
                    "Example: 'LIFX Clip-on goes offline during Wi-Fi band-steering; self-recovers.' "
                    "Omit if no reusable fact applies."
                ),
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
        },
        "required": ["findings"],
    },
)

FINISH_REPAIR_ISSUE = ToolDefinition(
    name="finish_repair_issue",
    description=(
        "Report investigation findings and optionally create a HITL card for the repair issue. "
        "Call once after fully investigating the issue. "
        "Set requires_hitl=false to suppress the card if the issue is benign or already resolved."
    ),
    parameters={
        "type": "object",
        "properties": {
            "human_explanation": {
                "type": "string",
                "description": "Plain-English explanation of what the repair issue means (2–3 sentences).",
            },
            "recommended_action": {
                "type": "string",
                "description": "What the user should do, with specific steps.",
            },
            "requires_hitl": {
                "type": "boolean",
                "description": "True if the user must take action. False to suppress the HITL card.",
            },
            "action": {
                "type": "string",
                "enum": ["reboot", "restart", "dismiss", "update"],
                "description": (
                    "The action the HITL card should offer. "
                    "Use 'update' for security alerts that require a newer version — "
                    "advise-only, never executes a restart."
                ),
            },
            "summary": {
                "type": "string",
                "description": "One-sentence conclusion summarising the investigation outcome.",
            },
            "runbook_followed": {
                "type": "string",
                "description": (
                    "The strategy_id (shown as [id=…] on retrieved knowledge chunks) "
                    "of the runbook you actually followed. Pass 'none' if none applied."
                ),
            },
            "verification_question": {
                "type": "string",
                "description": (
                    "One yes/no question (≤120 chars) whose Yes confirms the root cause. "
                    "Ask only when you have a clear, testable conclusion the user can verify. "
                    "Example: 'Did the device come back online on its own after the Wi-Fi glitch?' "
                    "Omit for informational, already-resolved, or ambiguous outcomes."
                ),
            },
            "fact_if_yes": {
                "type": "string",
                "description": (
                    "Instance fact to store when the user answers Yes (≤200 chars). "
                    "A device- or integration-specific truth useful in future investigations. "
                    "Example: 'LIFX Clip-on goes offline during Wi-Fi band-steering; self-recovers.' "
                    "Omit if no reusable fact applies."
                ),
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
            "entries_applied": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "IDs of runbook entries you actually applied (from the entry_id: prefix "
                    "in the injected runbook). When present, failure blame goes only to "
                    "these entries instead of all shown entries."
                ),
            },
        },
        "required": [
            "human_explanation",
            "recommended_action",
            "requires_hitl",
            "action",
        ],
    },
)

FINISH_NOTIFICATION_INVESTIGATION = ToolDefinition(
    name="finish_notification_investigation",
    description=(
        "Report investigation findings and optionally create a HITL card for the notification. "
        "Call once after fully investigating the notification. "
        "Set requires_hitl=false for benign notifications (e.g. login from a known device)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "human_explanation": {
                "type": "string",
                "description": "Plain-English explanation of what the notification means (2–4 sentences).",
            },
            "recommended_action": {
                "type": "string",
                "description": "Concrete steps the user should take.",
            },
            "requires_hitl": {
                "type": "boolean",
                "description": "True if user attention is needed. False to suppress the HITL card.",
            },
            "severity_override": {
                "type": "string",
                "description": (
                    "Escalated severity: 'CRITICAL' or 'HIGH'. "
                    "Omit or set null to keep the default severity."
                ),
            },
            "dismiss_now": {
                "type": "boolean",
                "description": "True to auto-dismiss the notification from HA immediately.",
            },
            "summary": {
                "type": "string",
                "description": "One-sentence conclusion summarising the investigation outcome.",
            },
            "runbook_followed": {
                "type": "string",
                "description": (
                    "The strategy_id (shown as [id=…] on retrieved knowledge chunks) "
                    "of the runbook you actually followed. Pass 'none' if none applied."
                ),
            },
            "verification_question": {
                "type": "string",
                "description": (
                    "One yes/no question (≤120 chars) whose Yes confirms the root cause. "
                    "Ask only when you have a clear, testable conclusion the user can verify. "
                    "Example: 'Did the device come back online on its own after the Wi-Fi glitch?' "
                    "Omit for informational, already-resolved, or ambiguous outcomes."
                ),
            },
            "fact_if_yes": {
                "type": "string",
                "description": (
                    "Instance fact to store when the user answers Yes (≤200 chars). "
                    "A device- or integration-specific truth useful in future investigations. "
                    "Example: 'LIFX Clip-on goes offline during Wi-Fi band-steering; self-recovers.' "
                    "Omit if no reusable fact applies."
                ),
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
        },
        "required": ["human_explanation", "recommended_action", "requires_hitl"],
    },
)

FINISH_LOG_INVESTIGATION = ToolDefinition(
    name="finish_log_investigation",
    description=(
        "Report findings for a recurring HA log error and close the session. "
        "Set requires_hitl=true only when the user must act (config/option change, "
        "integration update, upstream bug); false for transient or self-recovering errors."
    ),
    parameters={
        "type": "object",
        "properties": {
            "human_explanation": {
                "type": "string",
                "description": "What the error means and its root cause (2–4 sentences).",
            },
            "recommended_action": {
                "type": "string",
                "description": "Concrete steps the user should take, or 'none'.",
            },
            "requires_hitl": {
                "type": "boolean",
                "description": "True if the user must act. False sends no card.",
            },
            "summary": {
                "type": "string",
                "description": "One-sentence conclusion.",
            },
            "runbook_followed": {
                "type": "string",
                "description": "strategy_id ([id=…]) of the runbook you followed, or 'none'.",
            },
            "verification_question": {
                "type": "string",
                "description": "One yes/no question (≤120 chars) whose Yes confirms the root cause.",
            },
            "fact_if_yes": {
                "type": "string",
                "description": "Instance fact (≤200 chars) to store when the user answers Yes.",
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": "Set when you departed from the pre-injected runbook and it worked better.",
                "properties": {
                    "rule": {"type": "string"},
                    "why": {"type": "string"},
                },
                "required": ["rule", "why"],
            },
            "entries_applied": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "IDs of runbook entries you actually applied (from the entry_id: prefix "
                    "in the injected runbook). When present, failure blame goes only to "
                    "these entries instead of all shown entries."
                ),
            },
        },
        "required": ["human_explanation", "recommended_action", "requires_hitl"],
    },
)

FINISH_SENSOR_STATS = ToolDefinition(
    name="finish_sensor_stats",
    description=(
        "Report findings for a sensor statistics repair group and close the session. "
        "Always set requires_hitl=true — statistics issues are never benign. "
        "The card will show affected entities and an 'Ignore all in HA' action, plus "
        "an 'Update stored unit' button per metadata_fixes item."
    ),
    parameters={
        "type": "object",
        "properties": {
            "explanation": {
                "type": "string",
                "description": "Plain-English explanation of what caused these statistics issues (2–4 sentences). Include the root cause and date if known.",
            },
            "root_cause": {
                "type": "string",
                "description": "One-sentence root cause.",
            },
            "options": {
                "type": "array",
                "description": "Ordered list of options the user can take. Each option has a label and instructions.",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string"},
                        "instructions": {"type": "string"},
                    },
                    "required": ["label", "instructions"],
                },
            },
            "requires_hitl": {
                "type": "boolean",
                "description": "Must be true — sensor statistics issues always need user attention.",
            },
            "metadata_fixes": {
                "type": "array",
                "description": "Only for units_changed sensors whose diagnosis hint is metadata_stale: adds an 'Update stored unit' button.",
                "items": {
                    "type": "object",
                    "properties": {
                        "statistic_id": {"type": "string"},
                        "unit": {
                            "type": "string",
                            "description": "The issue's state_unit.",
                        },
                    },
                    "required": ["statistic_id", "unit"],
                },
            },
            "summary": {
                "type": "string",
                "description": "One-sentence conclusion.",
            },
            "runbook_followed": {
                "type": "string",
                "description": "strategy_id ([id=…]) of the runbook you followed, or 'none'.",
            },
            "entries_applied": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "IDs of runbook entries you actually applied (from the entry_id: prefix "
                    "in the injected runbook). When present, failure blame goes only to "
                    "these entries instead of all shown entries."
                ),
            },
        },
        "required": ["explanation", "root_cause", "options", "requires_hitl"],
    },
)

GET_DEVICE_INFO = ToolDefinition(
    name="get_device_info",
    description=(
        "Enrich a source IP with device context: reverse DNS hostname, ARP MAC address, "
        "MAC vendor (OUI), MAC randomization flag, NetAlertX device name, HA device registry name, "
        "and DHCP hostname from the router. Returns a JSON object. "
        "Call this for any http_login or ip-ban notification before the terminal tool."
    ),
    parameters={
        "type": "object",
        "properties": {
            "ip": {
                "type": "string",
                "description": "The IPv4 or IPv6 address to look up.",
            },
        },
        "required": ["ip"],
    },
)

DISMISS_NOTIFICATION = ToolDefinition(
    name="dismiss_notification",
    description=(
        "Dismiss a Home Assistant persistent notification by its notification_id. "
        "The notification will no longer appear in the HA notifications panel. "
        "Use for benign notifications after investigation; also set dismiss_now=true "
        "in finish_notification_investigation to dismiss via the terminal tool."
    ),
    parameters={
        "type": "object",
        "properties": {
            "notification_id": {
                "type": "string",
                "description": "The HA notification_id to dismiss (e.g. 'http-login').",
            },
        },
        "required": ["notification_id"],
    },
)

RESOLVE_HITL_CARD = ToolDefinition(
    name="resolve_hitl_card",
    description=(
        "Mark a HITL card as resolved. Call this after the issue has been handled "
        "(entity added to registry, config fixed, or user confirmed no action needed). "
        "The card_key comes from the HITL card payload or the initial_chat_message."
    ),
    parameters={
        "type": "object",
        "properties": {
            "card_key": {
                "type": "string",
                "description": "The suppression key of the card to resolve (e.g. 'ha_config_issue:sensor.foo').",
            },
        },
        "required": ["card_key"],
    },
)


GET_UPDATE_RELEASE_NOTES = ToolDefinition(
    name="get_update_release_notes",
    description=(
        "Fetch the release notes for a specific HA version from the local cache "
        "(or GitHub API if not yet cached). Returns the release notes text. "
        "Call this early in update analysis to identify breaking changes."
    ),
    parameters={
        "type": "object",
        "properties": {
            "target_version": {
                "type": "string",
                "description": "The HA version to fetch notes for (e.g. '2026.9.1').",
            },
        },
        "required": ["target_version"],
    },
)

GET_PUEO_COMMAND_CATALOG = ToolDefinition(
    name="get_pueo_command_catalog",
    description=(
        "Return the full Pueo HA dependency manifest: SSH commands, WebSocket commands "
        "(hacs/*, repairs/*, update/*, persistent_notification/*, config flow endpoints), "
        "REST paths, integrations Pueo relies on (hacs, spook), and repair-id patterns. "
        "Each entry shows the Pueo feature that depends on it. "
        "Call for any Core/Supervisor update that renames, removes, or replaces APIs or "
        "integrations — cross-reference against the release notes and report matches in "
        "pueo_command_risks with the affected Pueo feature."
    ),
    parameters={
        "type": "object",
        "properties": {},
        "required": [],
    },
)

CHECK_CONFIG_AGAINST_BREAKING_CHANGE = ToolDefinition(
    name="check_config_against_breaking_change",
    description=(
        "Check whether a specific config key mentioned in the release notes is present "
        "in the live HA configuration or packages/integrations subdirectories. "
        "Returns 'PRESENT' or 'NOT FOUND' with file:line context. "
        "Call once per breaking change that mentions a YAML config key."
    ),
    parameters={
        "type": "object",
        "properties": {
            "config_key": {
                "type": "string",
                "description": "The YAML key to look for (e.g. 'recorder', 'homeassistant').",
            },
            "breaking_change_desc": {
                "type": "string",
                "description": "The breaking change description (for context in the result).",
            },
        },
        "required": ["config_key", "breaking_change_desc"],
    },
)

CHECK_AUTOMATION_REFERENCES = ToolDefinition(
    name="check_automation_references",
    description=(
        "Search automation YAML files for deprecated service calls or entity platforms "
        "mentioned in release notes. Targets automations, scripts, scenes, and "
        "packages YAML. Returns matched lines with file:line context. "
        "Call for breaking changes that affect service calls or entity platforms."
    ),
    parameters={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": (
                    "Extended regex for the service call or entity platform "
                    "(e.g. 'light\\.turn_on', 'notify\\.|homeassistant\\.scene')."
                ),
            },
            "breaking_change_desc": {
                "type": "string",
                "description": "The breaking change description (for context in the result).",
            },
        },
        "required": ["pattern"],
    },
)

FINISH_UPDATE_ANALYSIS = ToolDefinition(
    name="finish_update_analysis",
    description=(
        "Call when the update analysis is complete. Provide a structured assessment "
        "of whether the update is safe for this specific installation. "
        "Setting create_hitl_card=true sends an approval card to the user."
    ),
    parameters={
        "type": "object",
        "properties": {
            "safe_to_update": {
                "type": "boolean",
                "description": "Advisory: true if safe to proceed, false if review required.",
            },
            "breaking_changes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Breaking changes found in the release notes (empty if none).",
            },
            "affected_config_keys": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Config keys in this installation that are affected by breaking changes.",
            },
            "pueo_command_risks": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Pueo SSH commands that appear in breaking/migration notes.",
            },
            "recommendation": {
                "type": "string",
                "description": "One-sentence plain-English recommendation for the user.",
            },
            "instance_impact": {
                "type": "string",
                "enum": ["none", "low", "high"],
                "description": "'none' if no breaking changes affect this install, 'low' for minor changes, 'high' for critical changes.",
            },
            "proposed_config_fixes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "description": {"type": "string"},
                        "fix_description": {"type": "string"},
                        "config_fix_yaml": {"type": "string"},
                    },
                    "required": ["description", "config_fix_yaml"],
                },
                "description": "YAML config fixes the user should apply before updating.",
            },
            "create_hitl_card": {
                "type": "boolean",
                "description": "True to send an approval card to the user. Usually true for core/os updates.",
            },
            "prerequisites": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Steps that must be done BEFORE applying this update (e.g. 'Update Supervisor first', 'Free at least 2 GB disk'). Empty if none.",
            },
            "deprecations": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Settings or APIs deprecated (but not yet removed) in this release. Empty if none.",
            },
            "new_features": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Noteworthy new capabilities in this release that are relevant to this installation. Empty if none.",
            },
            "risk_score": {
                "type": "string",
                "enum": ["low", "medium", "high"],
                "description": "Overall risk score for this update: low / medium / high.",
            },
            "summary": {
                "type": "string",
                "description": "One-sentence conclusion summarising the update analysis outcome.",
            },
            "confidence": {
                "type": "number",
                "description": "Your confidence in the safety assessment, 0.0–1.0. Provide honestly — this is used at autonomy level 4 to decide whether to auto-apply without asking.",
            },
            "runbook_followed": {
                "type": "string",
                "description": (
                    "The strategy_id (shown as [id=…] on retrieved knowledge chunks) "
                    "of the runbook you actually followed. Pass 'none' if none applied."
                ),
            },
            "highlights": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Up to 5 feature changes from this release that are relevant to "
                    "installed integrations — each item is one sentence. Leave empty "
                    "if no highlights stand out for this installation."
                ),
            },
            "bc_verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "bc": {
                            "type": "string",
                            "description": "The BC name, exactly as it appears in the digest.",
                        },
                        "affects": {
                            "type": "string",
                            "enum": ["yes", "no", "unknown"],
                            "description": (
                                "'yes' if this BC affects this installation, "
                                "'no' if confirmed not affected, "
                                "'unknown' if the evidence was insufficient to decide."
                            ),
                        },
                        "reason": {
                            "type": "string",
                            "description": "One sentence explaining the verdict.",
                        },
                    },
                    "required": ["bc", "affects", "reason"],
                },
                "description": (
                    "One entry per BC in the digest (bc_installed + bc_general). "
                    "Cover every BC — missing ones will be filled as 'unknown'."
                ),
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
        },
        "required": [
            "safe_to_update",
            "breaking_changes",
            "affected_config_keys",
            "pueo_command_risks",
            "recommendation",
            "instance_impact",
            "proposed_config_fixes",
            "create_hitl_card",
        ],
    },
)


# Fields code derives from the pre-run BC and pueo_impact verdicts on the slim
# path.  They are not offered to the model: asking for them made it write its
# own versions in a long call that arrived with a corrupted key (#1223).
_SLIM_CODE_DERIVED_FIELDS = frozenset(
    {
        "bc_verdicts",
        "safe_to_update",
        "breaking_changes",
        "affected_config_keys",
        "recommendation",
        "instance_impact",
        "proposed_config_fixes",
        "pueo_command_risks",
    }
)

FINISH_UPDATE_ANALYSIS_SLIM = ToolDefinition(
    name="finish_update_analysis",
    description=(
        "Call when the update analysis is complete. BC and Pueo-impact verdicts have "
        "been pre-computed and are injected in the initial context — do not re-derive "
        "them. Safety, impact and breaking changes on the card come from those verdicts; "
        "provide summary and highlights. "
        "Setting create_hitl_card=true sends an approval card to the user."
    ),
    parameters={
        "type": "object",
        "properties": {
            k: v
            for k, v in FINISH_UPDATE_ANALYSIS.parameters["properties"].items()
            if k not in _SLIM_CODE_DERIVED_FIELDS
        },
        "required": [
            k
            for k in FINISH_UPDATE_ANALYSIS.parameters["required"]
            if k not in _SLIM_CODE_DERIVED_FIELDS
        ],
    },
)


FINISH_BC_ASSESSMENT = ToolDefinition(
    name="finish_bc_assessment",
    description=(
        "Report the verdict for a single breaking-change assessment and close the session. "
        "Call exactly once after reviewing the BC evidence block."
    ),
    parameters={
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": "Write this first. One sentence naming the evidence line that decides "
                "the verdict; the verdict must follow from it.",
            },
            "verdict": {
                "type": "string",
                "enum": ["action_needed", "no_action", "user_check", "heads_up"],
                "description": (
                    "'action_needed' when a concrete change is required (config edit, "
                    "preparation step, or post-update task) — set 'when' and 'action'. "
                    "'no_action' when confirmed not affected and nothing needs doing. "
                    "'user_check' when only the user can verify (browser, remote access, "
                    "device firmware, cloud account) — set 'user_question'. "
                    "'heads_up' when no action is required but the BC causes a visible "
                    "change the user will notice (dashboard labels change, automatic "
                    "migration runs). Use instead of no_action when the user WILL see "
                    "a difference after the update."
                ),
            },
            "action": {
                "type": "string",
                "description": (
                    "Required when verdict='action_needed'. "
                    "One sentence describing exactly what must be done."
                ),
            },
            "when": {
                "type": "string",
                "enum": ["before_update", "after_update"],
                "description": (
                    "Required when verdict='action_needed'. "
                    "'before_update' if the action must happen before applying the update; "
                    "'after_update' if it can be done after."
                ),
            },
            "user_question": {
                "type": "string",
                "description": (
                    "Required when verdict='user_check'. "
                    "One concrete yes/no question the user can answer (≤120 chars)."
                ),
            },
            "config_fix": {
                "type": "object",
                "description": (
                    "Only when verdict='action_needed' and a concrete YAML fix is needed. "
                    "The old value must be text found verbatim in a tool output this session."
                ),
                "properties": {
                    "description": {"type": "string"},
                    "fix_description": {"type": "string"},
                    "config_fix_yaml": {"type": "string"},
                    "old": {
                        "type": "string",
                        "description": "Existing YAML text that must change.",
                    },
                },
                "required": ["description", "config_fix_yaml", "old"],
            },
        },
        "required": ["reason", "verdict"],
    },
)


FINISH_PUEO_IMPACT = ToolDefinition(
    name="finish_pueo_impact",
    description=(
        "Report the verdict for a single Pueo-dependency impact assessment and close the "
        "session.  Call exactly once after reviewing the dependency entries and release-note "
        "snippets."
    ),
    parameters={
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": (
                    "Write this first.  One sentence explaining the verdict; "
                    "if 'breaks_pueo', the reason must name the specific Pueo feature "
                    "affected and quote the exact snippet text that shows the break."
                ),
            },
            "verdict": {
                "type": "string",
                "enum": ["breaks_pueo", "no_impact", "dev_check"],
                "description": (
                    "'breaks_pueo': a snippet confirms this HA change removes or renames "
                    "something Pueo actively uses, with no replacement already in the "
                    "manifest.  Set 'quote' to text found verbatim in a snippet. "
                    "'no_impact': the change does not affect any listed Pueo feature, or "
                    "the manifest already lists the replacement surface. "
                    "'dev_check': the change might affect Pueo but cannot be confirmed "
                    "from the snippets alone."
                ),
            },
            "quote": {
                "type": "string",
                "description": (
                    "Required when verdict='breaks_pueo'.  "
                    "A short phrase copied verbatim from one of the provided snippets that "
                    "shows the break.  Must appear in one of the snippets exactly as written."
                ),
            },
        },
        "required": ["reason", "verdict"],
    },
)


FINISH_CHANGE_SCREENING = ToolDefinition(
    name="finish_change_screening",
    description=(
        "Report the screening results for this batch of release changes and close the "
        "screening session.  Call exactly once after reviewing all changes in the batch. "
        "List every change that warrants attention in flagged[], and any features "
        "relevant to installed integrations in highlights[]."
    ),
    parameters={
        "type": "object",
        "properties": {
            "flagged": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "domain": {
                            "type": "string",
                            "description": "The integration domain this change affects.",
                        },
                        "change": {
                            "type": "string",
                            "description": "Brief description of the change (≤120 chars).",
                        },
                        "concern": {
                            "type": "string",
                            "description": "Why this warrants user attention (≤120 chars).",
                        },
                        "severity": {
                            "type": "string",
                            "enum": ["low", "medium", "high"],
                            "description": "'high' for breaking / data-loss risk; 'medium' for config changes; 'low' for deprecations.",
                        },
                        "audience": {
                            "type": "string",
                            "enum": ["user", "developer"],
                            "description": "'user' for config/automation/entity changes visible to end users; 'developer' for Python API removals/renames (hass argument, entity methods, constants) that only matter if custom integrations call that API.",
                        },
                        "symbol": {
                            "type": "string",
                            "description": "For developer flags: the exact Python identifier/constant being removed/renamed (e.g. 'async_forward_entry_setups'). For low-severity user flags that deprecate a YAML option key: the deprecated key name (e.g. 'availability_template', 'attributes'). Omit when the change does not name a specific key or identifier.",
                        },
                    },
                    "required": ["domain", "change", "concern", "severity", "audience"],
                },
                "description": "Changes that need user attention.  Empty if none.",
            },
            "highlights": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "domain": {
                            "type": "string",
                            "description": "The integration domain this feature belongs to.",
                        },
                        "feature": {
                            "type": "string",
                            "description": "One-sentence description of the new capability (≤120 chars).",
                        },
                    },
                    "required": ["domain", "feature"],
                },
                "description": "New features or improvements relevant to this installation.  Empty if none.",
            },
            "batch_complete": {
                "type": "boolean",
                "description": "True when every entry in this batch was reviewed.  False if the batch was too large to finish.",
            },
        },
        "required": ["flagged", "highlights", "batch_complete"],
    },
)


# Shared by the finish tools whose condition a poll keeps watching (ADR 050).
_PREDICTION_PROPERTIES: dict = {
    "kind": {
        "type": "string",
        "enum": ["recovers_without_action", "recovers_after_reload", "stays_offline"],
    },
    "within_minutes": {"type": "integer", "minimum": 1},
}


FINISH_HOST_HEALTH = ToolDefinition(
    name="finish_host_health",
    description=(
        "Report findings and close the host-health investigation. "
        "Call exactly once after completing all evidence gathering. "
        "The result is sent as a notification card for the user."
    ),
    parameters={
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "Plain-English summary of what was found and what (if anything) was done (2–4 sentences).",
            },
            "root_cause": {
                "type": "string",
                "description": "One-sentence root cause or explanation of the condition.",
            },
            "outcome": {
                "type": "string",
                "enum": ["resolved", "monitoring", "needs_action", "escalated"],
                "description": "resolved: auto-fixed; monitoring: benign, watch; needs_action: user must act; escalated: sent to human.",
            },
            "recommended_actions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Concrete steps the user should take (empty if resolved or monitoring).",
            },
            "runbook_followed": {
                "type": "string",
                "description": (
                    "The strategy_id (shown as [id=…] on retrieved knowledge chunks) "
                    "of the runbook you actually followed. Pass 'none' if none applied."
                ),
            },
            "verification_question": {
                "type": "string",
                "description": (
                    "One yes/no question (≤120 chars) whose Yes confirms the root cause. "
                    "Ask only when you have a clear, testable conclusion the user can verify. "
                    "Example: 'Did the device come back online on its own after the Wi-Fi glitch?' "
                    "Omit for informational, already-resolved, or ambiguous outcomes."
                ),
            },
            "fact_if_yes": {
                "type": "string",
                "description": (
                    "Instance fact to store when the user answers Yes (≤200 chars). "
                    "A device- or integration-specific truth useful in future investigations. "
                    "Example: 'LIFX Clip-on goes offline during Wi-Fi band-steering; self-recovers.' "
                    "Omit if no reusable fact applies."
                ),
            },
            "prediction": {
                "type": "object",
                "description": (
                    "Optional falsifiable prediction that Pueo checks itself; a match "
                    "verifies this session without asking the user. Give one only when "
                    "the evidence supports it. recovers_without_action: the condition "
                    "clears with no action within N minutes; stays_offline: it is still "
                    "present after N minutes. Pueo does not check predictions for "
                    "unexpected_reboot, which always clears on its own."
                ),
                "properties": _PREDICTION_PROPERTIES,
                "required": ["kind", "within_minutes"],
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
            "entries_applied": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "IDs of runbook entries you actually applied (from the entry_id: prefix "
                    "in the injected runbook). When present, failure blame goes only to "
                    "these entries instead of all shown entries."
                ),
            },
        },
        "required": ["summary", "root_cause", "outcome", "recommended_actions"],
    },
)


FINISH_DEVICE_AVAILABILITY = ToolDefinition(
    name="finish_device_availability",
    description=(
        "Report findings and close the device-availability investigation. "
        "Call exactly once after completing all evidence gathering. "
        "The result is sent as a notification card for the user."
    ),
    parameters={
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "Plain-English summary of what was found and what (if anything) was done (2–4 sentences).",
            },
            "root_cause": {
                "type": "string",
                "description": "One-sentence root cause or explanation of why the device went offline.",
            },
            "outcome": {
                "type": "string",
                "enum": ["resolved", "monitoring", "needs_action", "escalated"],
                "description": "resolved: reloaded or self-recovered; monitoring: vendor outage, watch; needs_action: user must act; escalated: sent to human.",
            },
            "recommended_actions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Concrete steps the user should take (empty if resolved or monitoring).",
            },
            "runbook_followed": {
                "type": "string",
                "description": (
                    "The strategy_id (shown as [id=…] on retrieved knowledge chunks) "
                    "of the runbook you actually followed. Pass 'none' if none applied."
                ),
            },
            "verification_question": {
                "type": "string",
                "description": (
                    "One yes/no question (≤120 chars) whose Yes confirms the root cause. "
                    "Ask only when you have a clear, testable conclusion the user can verify. "
                    "Example: 'Did the device come back online on its own after the Wi-Fi glitch?' "
                    "Omit for informational, already-resolved, or ambiguous outcomes."
                ),
            },
            "fact_if_yes": {
                "type": "string",
                "description": (
                    "Instance fact to store when the user answers Yes (≤200 chars). "
                    "A device- or integration-specific truth useful in future investigations. "
                    "Example: 'LIFX Clip-on goes offline during Wi-Fi band-steering; self-recovers.' "
                    "Omit if no reusable fact applies."
                ),
            },
            "prediction": {
                "type": "object",
                "description": (
                    "Optional falsifiable prediction that Pueo checks itself; a match "
                    "verifies this session without asking the user. Give one only when "
                    "the evidence supports it. recovers_without_action: the devices come "
                    "back with no reload or user action within N minutes; "
                    "recovers_after_reload: they come back after an integration reload; "
                    "stays_offline: they are still offline after N minutes (e.g. powered "
                    "off or unplugged)."
                ),
                "properties": _PREDICTION_PROPERTIES,
                "required": ["kind", "within_minutes"],
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result. Triggers learning for "
                    "this symptom type. Provide the specific rule you departed from and why."
                ),
                "properties": {
                    "rule": {
                        "type": "string",
                        "description": "The specific runbook rule you departed from.",
                    },
                    "why": {
                        "type": "string",
                        "description": "Why your approach worked better.",
                    },
                },
                "required": ["rule", "why"],
            },
            "entries_applied": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "IDs of runbook entries you actually applied (from the entry_id: prefix "
                    "in the injected runbook). When present, failure blame goes only to "
                    "these entries instead of all shown entries."
                ),
            },
        },
        "required": ["summary", "root_cause", "outcome", "recommended_actions"],
    },
)


def build_host_health_tool_registry() -> ToolRegistry:
    """Narrow registry for host-health LLM investigations.

    Read-only tools + run_ha_command + call_service (already gated by
    service_policy) + request_escalation.  No write_config or patch tools —
    all state-changing fixes go through the gated command/service path.
    """
    reg = ToolRegistry()
    for tool in (
        GET_DISK_USAGE,
        READ_LOGS,
        READ_PUEO_LOG,
        SEARCH_LOG,
        RUN_HA_COMMAND,
        QUERY_KNOWLEDGE,
        REMEMBER_GROUNDED,
        RECALL,
        GET_HA_PROFILE,
        CALL_SERVICE,
        REQUEST_ESCALATION,
        DISCARD_RESULT,
        READ_SOURCE,
        FINISH_HOST_HEALTH,
    ):
        reg.register(tool)
    return reg


def build_update_analysis_registry() -> ToolRegistry:
    """Registry for HA update breaking-change analysis.

    The agent fetches release notes, cross-references breaking changes
    against this installation's config, checks Pueo's command catalog,
    and calls finish_update_analysis with a structured recommendation.
    GET_SPOOK_ISSUES is included so the agent can check for post-upgrade
    broken references surfaced by Spook repairs.
    """
    reg = ToolRegistry()
    for tool in (
        GET_UPDATE_RELEASE_NOTES,
        GET_PUEO_COMMAND_CATALOG,
        CHECK_CONFIG_AGAINST_BREAKING_CHANGE,
        CHECK_AUTOMATION_REFERENCES,
        READ_FILE,
        RUN_HA_COMMAND,
        FETCH_HA_DOCS,
        FETCH_URL,
        QUERY_KNOWLEDGE,
        REQUEST_ESCALATION,
        GET_SPOOK_ISSUES,
        GET_SENTINEL_ISSUES,
        FINISH_UPDATE_ANALYSIS,
    ):
        reg.register(tool)
    return reg


def build_update_analysis_slim_registry() -> ToolRegistry:
    """Registry for the main update-analysis loop when BC assessments have been run.

    Differs from build_update_analysis_registry in three ways:
    - FINISH_UPDATE_ANALYSIS_SLIM replaces FINISH_UPDATE_ANALYSIS (bc_verdicts removed).
    - GET_UPDATE_RELEASE_NOTES is excluded: the digest is pre-injected into the initial
      context, so the model must use it directly rather than re-fetching (#1215).
    - GET_PUEO_COMMAND_CATALOG is excluded: Pueo-impact verdicts are pre-computed
      and injected by code; the model must not re-derive them (#1237).
    """
    reg = ToolRegistry()
    for tool in (
        CHECK_CONFIG_AGAINST_BREAKING_CHANGE,
        CHECK_AUTOMATION_REFERENCES,
        READ_FILE,
        RUN_HA_COMMAND,
        FETCH_HA_DOCS,
        FETCH_URL,
        QUERY_KNOWLEDGE,
        REQUEST_ESCALATION,
        GET_SPOOK_ISSUES,
        GET_SENTINEL_ISSUES,
        FINISH_UPDATE_ANALYSIS_SLIM,
    ):
        reg.register(tool)
    return reg


def build_change_screening_registry() -> ToolRegistry:
    """Registry for a Core release-change screening session.

    Text-only: the agent judges each PR title from the text alone.
    No config access and no knowledge retrieval — keeping read_config and
    query_knowledge here caused the model to call them on every entry (~17
    calls per batch) and to infer instance facts it cannot verify.
    """
    reg = ToolRegistry()
    reg.register(FINISH_CHANGE_SCREENING)
    return reg


def build_pueo_impact_registry() -> ToolRegistry:
    """Registry for a per-dependency Pueo-impact assessment session.

    Text-only: the snippets are in the initial context.  No tool calls
    are needed or allowed before the terminal tool.
    """
    reg = ToolRegistry()
    reg.register(FINISH_PUEO_IMPACT)
    return reg


def build_bc_assessment_registry() -> ToolRegistry:
    """Registry for a per-BC breaking-change assessment session.

    Evidence-only: the evidence block pre-assembled by _evidence_lines contains
    everything needed to judge the BC.  No tool calls are needed or allowed
    before the terminal tool.
    """
    reg = ToolRegistry()
    reg.register(FINISH_BC_ASSESSMENT)
    return reg


def build_ha_tool_registry() -> ToolRegistry:
    """HA repair registry.

    QUERY_NETALERTX is intentionally excluded: the sandbox engine executor
    is not constructed with a NetAlertX API client, so the tool would always
    return an error. The chat and NetAlertX registries include it where the
    client is guaranteed to be present.
    """
    reg = ToolRegistry()
    for tool in (
        READ_CONFIG,
        READ_LOGS,
        RUN_HA_COMMAND,
        READ_FILE,
        TRIGGER_BACKUP,
        APPLY_FIX,
        VERIFY_FIX,
        FINISH_REPAIR,
        FINISH_REPAIR_ISSUE,
        FINISH_SENSOR_STATS,
        FINISH_LOG_INVESTIGATION,
        QUERY_KNOWLEDGE,
        READ_SOURCE,
        FETCH_HA_DOCS,
        FETCH_URL,
        SEARCH_HA_DOCS,
        INVESTIGATE_DEVICE,
        GET_NETWORK_PRESENCE,
        READ_PUEO_LOG,
        SEARCH_LOG,
        SUMMARIZE_LOG_WINDOW,
        REQUEST_ESCALATION,
        LIST_LOG_SOURCES,
        GET_HA_PROFILE,
        SEARCH_INTEGRATIONS,
        GET_ENTITY_HISTORY,
        GET_LOGBOOK,
        RENDER_HA_TEMPLATE,
        GET_SYSTEM_ERROR_LOG,
        GET_AREA_LAYOUT,
        GET_AUTOMATION_TRACES,
        GET_INTEGRATION_DIAGNOSTICS,
        RELOAD_INTEGRATION,
        CALL_SERVICE,
        GET_RECENT_EVENTS,
        GET_OLLAMA_STATUS,
        GET_SPOOK_ISSUES,
        GET_SENTINEL_ISSUES,
        GET_STATISTICS,
        INSPECT_CUSTOM_INTEGRATION,
        PROBE_CONFIG_FLOW,
        DISCARD_RESULT,
    ):
        reg.register(tool)
    return reg


def build_code_proposal_registry() -> ToolRegistry:
    """Registry for the autonomous code-proposal loop (item 84).

    Used when a repair loop finishes with capability_gap=True.  The loop
    reads relevant source, proposes a patch, validates it in the sandbox,
    and queues an open_pr approval card for human review.
    """
    reg = ToolRegistry()
    for tool in (
        READ_SOURCE,
        PROPOSE_PATCH,
        SANDBOX_CODE,
        OPEN_PR,
        SEARCH_INTEGRATIONS,
        SEARCH_HA_DOCS,
        FINISH_REPAIR,
        GET_OLLAMA_STATUS,
        DISCARD_RESULT,
    ):
        reg.register(tool)
    return reg


def build_netalertx_tool_registry() -> ToolRegistry:
    """NetAlertX healer registry: investigation + NetAlertX-specific fix tools."""
    reg = ToolRegistry()
    for tool in (
        READ_LOGS,
        QUERY_NETALERTX,
        APPLY_FIX,
        RESTART_NETALERTX,
        READ_NETALERTX_CONF,
        REWRITE_NETALERTX_CONF,
        FINISH_REPAIR,
        QUERY_KNOWLEDGE,
        READ_SOURCE,
        FETCH_URL,
        SEARCH_HA_DOCS,
        INVESTIGATE_DEVICE,
        READ_PUEO_LOG,
        SEARCH_LOG,
        SUMMARIZE_LOG_WINDOW,
        REQUEST_ESCALATION,
        LIST_LOG_SOURCES,
        SEARCH_INTEGRATIONS,
        GET_OLLAMA_STATUS,
        DISCARD_RESULT,
    ):
        reg.register(tool)
    return reg


def build_chat_tool_registry() -> ToolRegistry:
    """Conversational agent registry.

    Excludes apply_fix and verify_fix (chat sessions do not write to HA config).
    Includes memory, code-sandbox, and dynamic-tool-registration tools.
    """
    reg = ToolRegistry()
    for tool in (
        READ_CONFIG,
        READ_LOGS,
        RUN_HA_COMMAND,
        READ_FILE,
        TRIGGER_BACKUP,
        QUERY_KNOWLEDGE,
        QUERY_NETALERTX,
        REMEMBER,
        RECALL,
        GET_HA_PROFILE,
        GET_DISK_USAGE,
        READ_SOURCE,
        FETCH_HA_DOCS,
        PROPOSE_PATCH,
        SANDBOX_CODE,
        ADD_TOOL,
        OPEN_PR,
        SWITCH_MODEL,
        FETCH_URL,
        SEARCH_HA_DOCS,
        INVESTIGATE_DEVICE,
        GET_NETWORK_PRESENCE,
        RESTART_NETALERTX,
        READ_NETALERTX_CONF,
        REWRITE_NETALERTX_CONF,
        READ_PUEO_LOG,
        SEARCH_LOG,
        SUMMARIZE_LOG_WINDOW,
        REQUEST_ESCALATION,
        LIST_LOG_SOURCES,
        SEARCH_INTEGRATIONS,
        GET_ENTITY_HISTORY,
        GET_LOGBOOK,
        RENDER_HA_TEMPLATE,
        GET_SYSTEM_ERROR_LOG,
        GET_AREA_LAYOUT,
        GET_AUTOMATION_TRACES,
        GET_INTEGRATION_DIAGNOSTICS,
        RELOAD_INTEGRATION,
        CALL_SERVICE,
        PROPOSE_AUTOMATION,
        GET_RECENT_EVENTS,
        GET_DASHBOARD_ENTITY_HEALTH,
        GET_DASHBOARD_CONFIG,
        PROPOSE_DASHBOARD_EDIT,
        CHECK_ENTITY_STATUS,
        EXECUTE_LOCAL_PYTHON,
        FINISH_CHAT,
        GET_OLLAMA_STATUS,
        GET_SPOOK_ISSUES,
        GET_SENTINEL_ISSUES,
        GET_STATISTICS,
        RESOLVE_HITL_CARD,
        INSPECT_CUSTOM_INTEGRATION,
        PROBE_CONFIG_FLOW,
        DISCARD_RESULT,
    ):
        reg.register(tool)
    return reg


def build_installer_diagnosis_registry() -> ToolRegistry:
    """Focused registry for NetAlertX installer failure diagnosis.

    Contains only knowledge retrieval, log reading, strategy saving, and the
    terminal tool. SSH evidence is gathered by the caller before the loop starts
    and passed as initial context; the loop uses these tools to reason adaptively.
    """
    reg = ToolRegistry()
    for tool in (
        QUERY_KNOWLEDGE,
        READ_LOGS,
        SEARCH_LOG,
        READ_PUEO_LOG,
        SUMMARIZE_LOG_WINDOW,
        REQUEST_ESCALATION,
        LIST_LOG_SOURCES,
        FINISH_INSTALLER_DIAGNOSIS,
    ):
        reg.register(tool)
    return reg


def build_health_diagnosis_registry() -> ToolRegistry:
    """Focused registry for NetAlertX health diagnosis.

    The caller passes pre-assembled HealthReport context; the loop can search
    logs for additional evidence before calling finish_health_diagnosis.
    """
    reg = ToolRegistry()
    for tool in (
        QUERY_KNOWLEDGE,
        READ_LOGS,
        SEARCH_LOG,
        READ_PUEO_LOG,
        SUMMARIZE_LOG_WINDOW,
        REQUEST_ESCALATION,
        LIST_LOG_SOURCES,
        READ_NETALERTX_CONF,
        FINISH_HEALTH_DIAGNOSIS,
    ):
        reg.register(tool)
    return reg


def build_config_analysis_registry() -> ToolRegistry:
    """Focused registry for HA configuration analysis.

    The caller passes the main config YAML as initial context; the loop can
    follow !include directives with read_file, validate with ha core check,
    and query the knowledge base before calling finish_diagnosis.
    """
    reg = ToolRegistry()
    for tool in (
        READ_FILE,
        RUN_HA_COMMAND,
        QUERY_KNOWLEDGE,
        FINISH_DIAGNOSIS,
    ):
        reg.register(tool)
    return reg


def build_impact_analysis_registry() -> ToolRegistry:
    """Focused registry for HA breaking-change impact analysis.

    The caller passes breaking changes, installed integrations, and a config
    snippet as initial context; the loop can read config files, query HA docs,
    verify installed apps, and search the knowledge base before calling
    finish_impact_analysis.
    """
    reg = ToolRegistry()
    for tool in (
        READ_FILE,
        RUN_HA_COMMAND,
        FETCH_HA_DOCS,
        QUERY_KNOWLEDGE,
        FINISH_IMPACT_ANALYSIS,
    ):
        reg.register(tool)
    return reg


def build_lovelace_investigation_registry() -> ToolRegistry:
    """Focused registry for Lovelace entity investigation.

    The caller passes the list of suspicious entities as initial context.
    The agent uses WS-based tools to diagnose root causes, then calls
    finish_lovelace_investigation with findings (or an empty list).
    GET_SPOOK_ISSUES is included because Spook surfaces lovelace-specific
    repairs (unknown_entity_references, missing_resources) that often
    explain why an entity appears broken on the dashboard.
    """
    reg = ToolRegistry()
    for tool in (
        QUERY_KNOWLEDGE,
        READ_LOGS,
        READ_PUEO_LOG,
        SEARCH_LOG,
        CHECK_ENTITY_STATUS,
        GET_CONFIG_ENTRIES_ALL,
        GET_HA_COMPONENTS,
        GET_ENTITY_HISTORY,
        GET_LOGBOOK,
        GET_AREA_LAYOUT,
        GET_SPOOK_ISSUES,
        GET_SENTINEL_ISSUES,
        REQUEST_ESCALATION,
        GET_DASHBOARD_CONFIG,
        RESOLVE_HITL_CARD,
        PROPOSE_DASHBOARD_EDIT,
        FINISH_LOVELACE_INVESTIGATION,
    ):
        reg.register(tool)
    return reg


def build_notification_investigation_registry() -> ToolRegistry:
    """Registry for investigating HA persistent notifications.

    Includes device enrichment (get_device_info), notification dismissal,
    log reading, and knowledge querying. The agent calls
    finish_notification_investigation as the terminal tool.
    """
    reg = ToolRegistry()
    for tool in (
        QUERY_KNOWLEDGE,
        READ_LOGS,
        READ_CONFIG,
        READ_PUEO_LOG,
        SEARCH_LOG,
        FETCH_URL,
        GET_DEVICE_INFO,
        GET_SYSTEM_ERROR_LOG,
        DISMISS_NOTIFICATION,
        REQUEST_ESCALATION,
        FINISH_NOTIFICATION_INVESTIGATION,
    ):
        reg.register(tool)
    return reg


def build_device_availability_tool_registry() -> ToolRegistry:
    """Registry for investigating offline devices.

    Read-only tools + reload_integration (gated by service_policy) +
    request_escalation.  No write_config or patch tools.
    """
    reg = ToolRegistry()
    for tool in (
        QUERY_KNOWLEDGE,
        READ_LOGS,
        GET_ENTITY_HISTORY,
        GET_LOGBOOK,
        SEARCH_INTEGRATIONS,
        GET_INTEGRATION_DIAGNOSTICS,
        FETCH_URL,
        FETCH_HA_DOCS,
        RELOAD_INTEGRATION,
        GET_NETWORK_PRESENCE,
        RECALL,
        REMEMBER_GROUNDED,
        REQUEST_ESCALATION,
        READ_SOURCE,
        DISCARD_RESULT,
        FINISH_DEVICE_AVAILABILITY,
    ):
        reg.register(tool)
    return reg


FINISH_SETUP_PLAN = ToolDefinition(
    name="finish_setup_plan",
    description=(
        "Report the integration setup plan and close the setup session. "
        "Call once the plan is complete. Set create_hitl_card=true to send the plan "
        "to the user for review before Pueo touches HA."
    ),
    parameters={
        "type": "object",
        "properties": {
            "domain": {
                "type": "string",
                "description": "Integration domain being set up (e.g. 'noaa_it_all').",
            },
            "prerequisites_met": {
                "type": "boolean",
                "description": "True if HA version, pending updates, and entry state all allow proceeding.",
            },
            "prerequisites_blocked_reason": {
                "type": "string",
                "description": "Why prerequisites are not met. Required when prerequisites_met=false.",
            },
            "steps": {
                "type": "array",
                "description": "Ordered config-flow steps with planned answers and evidence.",
                "items": {
                    "type": "object",
                    "properties": {
                        "step_id": {
                            "type": "string",
                            "description": "Flow step id (e.g. 'user', 'location', 'office').",
                        },
                        "answers": {
                            "type": "object",
                            "description": "Field → planned value for this step.",
                        },
                        "rationale": {
                            "type": "string",
                            "description": "One sentence explaining why these answers were chosen.",
                        },
                        "evidence_step": {
                            "type": "string",
                            "description": "Name of the tool call whose output supports these answers.",
                        },
                    },
                    "required": ["step_id", "answers", "rationale"],
                },
            },
            "needs_user_input": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Field names that require a secret the user must supply. When non-empty, set outcome='advise_only'.",
            },
            "additional_entries": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Extra entries the flow will auto-create (e.g. 'NOAA Hurricane').",
            },
            "options": {
                "type": "object",
                "description": "Post-setup options to review (key: field name, value: recommended setting).",
            },
            "post_setup": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Follow-up actions for the user after the entry is created (areas, recorder, dashboards).",
            },
            "outcome": {
                "type": "string",
                "enum": ["plan_ready", "advise_only", "blocked"],
                "description": (
                    "plan_ready: complete plan, ready for approval; "
                    "advise_only: needs_user_input is non-empty, manual setup link provided; "
                    "blocked: prerequisites not met."
                ),
            },
            "summary": {
                "type": "string",
                "description": "2–4 sentence plain-English summary of the plan and next steps.",
            },
            "create_hitl_card": {
                "type": "boolean",
                "description": "True to send the plan as a card the user can review. Almost always true.",
            },
            "runbook_followed": {
                "type": "string",
                "description": (
                    "The strategy_id (shown as [id=…] on retrieved knowledge chunks) "
                    "of the runbook you actually followed. Pass 'none' if none applied."
                ),
            },
            "entry_action": {
                "type": "string",
                "enum": ["add", "enable", "re_add"],
                "description": (
                    "add: run a new config flow (no existing entry); "
                    "enable: re-enable an existing disabled entry (requires entry_id); "
                    "re_add: delete the existing entry then run a new config flow (requires entry_id). "
                    "Default is 'add'."
                ),
            },
            "entry_id": {
                "type": "string",
                "description": "Required when entry_action is 'enable' or 're_add'. The entry_id of the existing config entry.",
            },
            "verification_question": {
                "type": "string",
                "description": (
                    "One yes/no question (≤120 chars) whose Yes confirms the plan worked. "
                    "Example: 'Did noaa_it_all load successfully with real temperature data?' "
                    "Omit when outcome is blocked or advise_only."
                ),
            },
            "deviated_from_runbook": {
                "type": "object",
                "description": (
                    "Set when your investigation departed from the pre-injected runbook "
                    "and the departure produced a better result."
                ),
                "properties": {
                    "rule": {"type": "string"},
                    "why": {"type": "string"},
                },
                "required": ["rule", "why"],
            },
        },
        "required": [
            "domain",
            "prerequisites_met",
            "steps",
            "outcome",
            "summary",
            "create_hitl_card",
        ],
    },
)


def build_setup_tool_registry() -> ToolRegistry:
    """Registry for integration setup planning sessions.

    Read-only SSH + REST tools to inspect the integration, probe the flow,
    and retrieve knowledge. No write tools — the plan is sent for user
    approval; execution is handled by S4's card executor.
    """
    reg = ToolRegistry()
    for tool in (
        READ_CONFIG,
        QUERY_KNOWLEDGE,
        GET_HA_PROFILE,
        GET_CONFIG_ENTRIES_ALL,
        GET_AREA_LAYOUT,
        INSPECT_CUSTOM_INTEGRATION,
        PROBE_CONFIG_FLOW,
        FETCH_URL,
        FETCH_HA_DOCS,
        READ_SOURCE,
        RECALL,
        REMEMBER_GROUNDED,
        REQUEST_ESCALATION,
        DISCARD_RESULT,
        FINISH_SETUP_PLAN,
    ):
        reg.register(tool)
    return reg


# ---------------------------------------------------------------------------
# Tool export (A5 — feeds pueo-kb B2 lint)
# ---------------------------------------------------------------------------

_ALL_REGISTRY_BUILDERS = {
    "ha": build_ha_tool_registry,
    "chat": build_chat_tool_registry,
    "netalertx": build_netalertx_tool_registry,
    "device_availability": build_device_availability_tool_registry,
    "host_health": build_host_health_tool_registry,
    "code_proposal": build_code_proposal_registry,
    "setup": build_setup_tool_registry,
    "update_analysis": build_update_analysis_registry,
    "change_screening": build_change_screening_registry,
    "pueo_impact": build_pueo_impact_registry,
    "bc_assessment": build_bc_assessment_registry,
    "installer_diagnosis": build_installer_diagnosis_registry,
    "health_diagnosis": build_health_diagnosis_registry,
    "config_analysis": build_config_analysis_registry,
    "impact_analysis": build_impact_analysis_registry,
    "lovelace_investigation": build_lovelace_investigation_registry,
    "notification_investigation": build_notification_investigation_registry,
}


def export_registered_tools(output_path: str) -> None:
    """Write a JSON snapshot of all registered tool names to *output_path*.

    Consumed by pueo-kb B2 CI lint to validate that seed front matter only
    references tools that actually exist in Pueo's registries.

    JSON schema::

        {
          "registries": {"ha": [...], "chat": [...], ...},
          "all_tools": [...]   // sorted union across all registries
        }
    """
    import json

    registries: dict[str, list[str]] = {
        name: sorted(builder().names())
        for name, builder in _ALL_REGISTRY_BUILDERS.items()
    }
    all_tools = sorted({t for names in registries.values() for t in names})
    payload = {"registries": registries, "all_tools": all_tools}
    with open(output_path, "w") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
