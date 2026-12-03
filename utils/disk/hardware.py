"""Hardware detection and Ollama model recommendation.

Detects local CPU/RAM/architecture, lists installed Ollama models with
their capabilities, and recommends the best-fit model for the hardware tier.
"""

from __future__ import annotations

import platform
import re
import subprocess  # nosec B404 — only sysctl, system_profiler, ollama CLI; no user input
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional, Union

import ollama

import config
from utils.core.logging import get_logger

log = get_logger("hardware")

# Union type for the think parameter accepted by Ollama.
# False = disable thinking; str = budget level; None = omit the parameter.
ThinkValue = Union[bool, str, None]

# Fraction of total RAM the model size must fit within.
# Leaves headroom for the OS and other processes.
MEMORY_BUDGET_FRAC: float = 0.65

# Module-level TTL caches — avoids re-running expensive subprocesses on every Settings tab load.
_hw_cache: Optional[HardwareProfile] = None
_hw_cache_at: float = 0.0
_HW_CACHE_TTL = 3600.0  # hardware changes at most on reboot

_models_cache: list["OllamaModelInfo"] = []
_models_cache_at: float = 0.0
_MODELS_CACHE_TTL = 60.0  # models can be pulled/deleted but rarely

# In-process cache of the resolved think-off value per model name.
# Populated by run_think_probe(); read by get_think_off_resolved().
_think_off_resolved: dict[str, ThinkValue] = {}

# Ordered set of thinking levels from lowest to highest budget.
_THINK_LEVEL_ORDER = ["minimal", "none", "low", "medium", "high"]
_THINK_LEVELS_KNOWN = set(_THINK_LEVEL_ORDER)


@dataclass
class HardwareProfile:
    chip: str
    arch: str
    ram_gb: float
    cpu_cores: int
    detected_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


@dataclass
class OllamaModelInfo:
    name: str
    size_gb: float
    has_tools: bool
    context_length: int
    has_thinking: bool = False
    recommended_temperature: Optional[float] = None
    last_seen_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    model_id: str = ""
    think_levels: list = field(
        default_factory=list
    )  # e.g. ["minimal", "low", "medium", "high"]


def detect_local_hardware() -> HardwareProfile:
    """Return a HardwareProfile for the machine running Pueo.

    Never raises — returns zero/unknown values on detection failure.
    Result is cached for _HW_CACHE_TTL seconds (hardware rarely changes at runtime).
    """
    global _hw_cache, _hw_cache_at
    if _hw_cache is not None and _time.monotonic() - _hw_cache_at < _HW_CACHE_TTL:
        return _hw_cache

    arch = platform.machine()  # "arm64" on Apple Silicon, "x86_64" on Intel
    cores = 0
    ram_gb = 0.0
    chip = "Unknown"

    system = platform.system()
    try:
        if system == "Darwin":
            raw = subprocess.check_output(  # nosec B603 B607
                ["sysctl", "-n", "hw.memsize"], text=True
            ).strip()
            ram_gb = int(raw) / (1024**3)
            cores_raw = subprocess.check_output(  # nosec B603 B607
                ["sysctl", "-n", "hw.physicalcpu"], text=True
            ).strip()
            cores = int(cores_raw)
            profiler = subprocess.check_output(  # nosec B603 B607
                ["system_profiler", "SPHardwareDataType"],
                text=True,
                stderr=subprocess.DEVNULL,
            )
            for line in profiler.splitlines():
                if "Chip:" in line:
                    chip = line.split("Chip:", 1)[1].strip()
                    break
                if "Processor Name:" in line:
                    chip = line.split("Processor Name:", 1)[1].strip()
        elif system == "Linux":
            with open("/proc/meminfo") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        kb = int(line.split()[1])
                        ram_gb = kb / (1024**2)
                        break
            with open("/proc/cpuinfo") as fh:
                cpu_lines = [ln for ln in fh if ln.startswith("model name")]
                if cpu_lines:
                    chip = cpu_lines[0].split(":", 1)[1].strip()
                cores = len(cpu_lines) or 1
    except Exception as exc:  # nosec B110
        log.warning("hardware_detect_error", error=str(exc))

    result = HardwareProfile(
        chip=chip, arch=arch, ram_gb=round(ram_gb, 1), cpu_cores=cores
    )
    _hw_cache = result
    _hw_cache_at = _time.monotonic()
    return result


def list_ollama_models() -> list[OllamaModelInfo]:
    """Query the local Ollama instance for installed models and their capabilities.

    Returns an empty list if Ollama is not running rather than raising.
    Skips embedding-only models (name contains 'embed').
    Result is cached for _MODELS_CACHE_TTL seconds.
    """
    global _models_cache, _models_cache_at
    if _models_cache and _time.monotonic() - _models_cache_at < _MODELS_CACHE_TTL:
        return list(_models_cache)

    try:
        raw = subprocess.check_output(  # nosec B603 B607
            ["ollama", "list"], text=True, stderr=subprocess.DEVNULL
        )
    except Exception:  # nosec B110
        log.info("ollama_not_running_or_not_found")
        return []

    models: list[OllamaModelInfo] = []
    now = datetime.now(timezone.utc).isoformat()
    for line in raw.splitlines()[1:]:  # skip header row
        parts = line.split()
        if not parts:
            continue
        name = parts[0]
        if "embed" in name.lower():
            continue
        # Second column of `ollama list` is the short model ID (content hash).
        model_id = parts[1] if len(parts) > 1 else ""
        size_gb = _parse_size_from_parts(parts)
        has_tools, ctx_len, has_thinking, rec_temp, think_levels = _check_model_caps(
            name
        )
        models.append(
            OllamaModelInfo(
                name=name,
                size_gb=size_gb,
                has_tools=has_tools,
                context_length=ctx_len,
                has_thinking=has_thinking,
                recommended_temperature=rec_temp,
                last_seen_at=now,
                model_id=model_id,
                think_levels=think_levels,
            )
        )

    _models_cache = models
    _models_cache_at = _time.monotonic()
    return models


def _parse_size_from_parts(parts: list[str]) -> float:
    """Extract model size in GB from an `ollama list` output row."""
    # Row format: NAME    ID    SIZE    MODIFIED
    # SIZE field: "4.7 GB", "986 MB", "23 GB"
    for i, p in enumerate(parts):
        try:
            val = float(p)
        except ValueError:
            continue
        unit = parts[i + 1].upper() if i + 1 < len(parts) else ""
        if unit == "GB":
            return val
        if unit == "MB":
            return val / 1024.0
        if unit == "KB":
            return val / (1024.0**2)
    return 0.0


def _parse_think_levels(text: str) -> list:
    """Extract thinking budget levels from `ollama show` output.

    Looks for a line containing "level" and returns any recognised level names
    found on that line, in the order they appear.  Returns [] when none found.
    """
    for line in text.splitlines():
        if "level" in line.lower():
            tokens = [
                t.lower() for t in line.split() if t.lower() in _THINK_LEVELS_KNOWN
            ]
            if tokens:
                return tokens
    return []


def _check_model_caps(
    model_name: str,
) -> tuple[bool, int, bool, Optional[float], list]:
    """Return (has_tools, ctx, has_thinking, rec_temp, think_levels) via `ollama show`."""
    try:
        raw = subprocess.check_output(  # nosec B603 B607
            ["ollama", "show", model_name], text=True, stderr=subprocess.DEVNULL
        )
        raw_lower = raw.lower()
        has_tools = "tools" in raw_lower
        has_thinking = "thinking" in raw_lower
        ctx = 0
        rec_temp: Optional[float] = None
        for line in raw.splitlines():
            line_lower = line.lower()
            if "context length" in line_lower:
                m = re.search(r"(\d+)", line)
                if m:
                    ctx = int(m.group(1))
            if re.match(r"\s+temperature\s+", line, re.IGNORECASE):
                m = re.search(r"([\d.]+)", line)
                if m:
                    rec_temp = float(m.group(1))
        think_levels = _parse_think_levels(raw) if has_thinking else []
        return has_tools, ctx, has_thinking, rec_temp, think_levels
    except Exception:  # nosec B110
        return False, 0, False, None, []


def _extract_param_count_b(model_name: str) -> Optional[float]:
    """Parse parameter count in billions from model name, e.g. 'qwen3.8:27b-mlx' → 27.0."""
    m = re.search(r"(\d+(?:\.\d+)?)b", model_name, re.IGNORECASE)
    return float(m.group(1)) if m else None


def _score_model(info: OllamaModelInfo) -> float:
    """Higher score = better model for Pueo agent use.

    Primary: parameter count in billions (from model name).
    Bonus: +2.0 for thinking capability.
    Fallback: size_gb * 0.5 when parameter count cannot be parsed.
    """
    param_b = _extract_param_count_b(info.name)
    base = param_b if param_b is not None else info.size_gb * 0.5
    return base + (2.0 if info.has_thinking else 0.0)


def recommend_model(
    profile: HardwareProfile, available: list[OllamaModelInfo]
) -> Optional[str]:
    """Pick the highest-scoring installed model that fits in RAM and supports tools.

    Selection rules:
    1. Model must support the Ollama tools API (required for AgentLoop)
    2. Model size must fit within MEMORY_BUDGET_FRAC × total RAM
    3. Among fitting models, return the one with the highest _score_model() value
       (parameter count + thinking bonus — no static allowlist)
    4. Return None if nothing fits or no tools-capable model is installed
    """
    budget_gb = profile.ram_gb * MEMORY_BUDGET_FRAC
    fitting = [m for m in available if m.has_tools and m.size_gb <= budget_gb]
    if not fitting:
        log.info(
            "recommend_model_no_candidates",
            budget_gb=round(budget_gb, 1),
            tools_capable=sum(1 for m in available if m.has_tools),
        )
        return None

    best = max(fitting, key=_score_model)
    log.info(
        "recommend_model_selected",
        model=best.name,
        score=round(_score_model(best), 1),
        size_gb=best.size_gb,
        has_thinking=best.has_thinking,
    )
    return best.name


def select_best_model() -> str:
    """Detect hardware, list installed models, recommend the best fit.

    Returns the current config.OLLAMA_MODEL unchanged if recommendation fails.
    """
    profile = detect_local_hardware()
    available = list_ollama_models()
    candidate = recommend_model(profile, available)
    if candidate is None:
        return config.OLLAMA_MODEL
    return candidate


def apply_model_selection(model_name: str) -> None:
    """Switch the active model in-process and persist to config.yaml."""
    import yaml

    config.OLLAMA_MODEL = model_name  # type: ignore[attr-defined]

    cfg_path = config._config_path  # type: ignore[attr-defined]
    cfg: dict = {}
    if cfg_path.exists():
        cfg = yaml.safe_load(cfg_path.read_text()) or {}
    if "ollama" not in cfg or not isinstance(cfg["ollama"], dict):
        cfg["ollama"] = {}
    cfg["ollama"]["model"] = model_name
    cfg_path.write_text(yaml.dump(cfg, default_flow_style=False, allow_unicode=True))
    log.info("model_applied", model=model_name)


# ---------------------------------------------------------------------------
# Think-off probe — detects whether a model honours think=False
# ---------------------------------------------------------------------------

# Probe messages and tool are minimal so the probe finishes in <2 s.
_PROBE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "ping",
            "description": "Call this tool to respond.",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]
_PROBE_MSGS = [{"role": "user", "content": "Call ping."}]


def get_think_off_resolved(model: str) -> ThinkValue:
    """Return the cached resolved think-off value for *model*.

    Returns ``False`` when the probe has not run yet (safe default: assume the
    model honours think=False until proved otherwise).
    """
    return _think_off_resolved.get(model, False)


async def probe_think_off(
    model: str,
    think_levels: list,
    endpoint: str,
) -> ThinkValue:
    """Probe whether *model* honours ``think=False``.

    Sends a minimal chat_with_tools request with ``think=False`` and
    ``num_predict=256``.  If the response is truncated with no content
    (hidden thinking ate the budget), tries the lowest listed level
    (e.g. ``"minimal"``).  Returns the first level that produces a tool call,
    or ``False`` when thinking is honoured or the model has no thinking.
    """
    client = ollama.AsyncClient(host=endpoint)
    opts_probe: dict = {"temperature": 0.0, "num_predict": 256}

    try:
        resp = await client.chat(
            model=model,
            messages=_PROBE_MSGS,
            tools=_PROBE_TOOLS,
            options=opts_probe,
            think=False,
        )
    except Exception as exc:  # nosec B110
        log.warning("think_probe_call_failed", model=model, error=str(exc))
        return False

    done_reason = getattr(resp, "done_reason", None)
    tool_calls = getattr(resp.message, "tool_calls", None)
    content = str(getattr(resp.message, "content", "") or "").strip()
    eval_count = int(getattr(resp, "eval_count", 0) or 0)

    # Hidden thinking: num_predict exhausted with no tool call and no content.
    # Also treat near-full eval_count as a signal when content is absent.
    thinking_hidden = (
        (done_reason == "length" or eval_count >= 240)
        and not tool_calls
        and not content
    )

    if not thinking_hidden:
        return False  # model honours think=False (or has no thinking)

    # Try levels in ascending budget order.
    candidates = [lv for lv in _THINK_LEVEL_ORDER if lv in (think_levels or [])]
    if not candidates:
        # No parsed levels: fall back to the universal ordering.
        candidates = [lv for lv in _THINK_LEVEL_ORDER if lv != "none"]

    opts_lvl: dict = {"temperature": 0.0, "num_predict": 512}
    for level in candidates:
        try:
            resp2 = await client.chat(
                model=model,
                messages=_PROBE_MSGS,
                tools=_PROBE_TOOLS,
                options=opts_lvl,
                think=level,
            )
            if getattr(resp2.message, "tool_calls", None):
                return level  # type: ignore[return-value]
        except Exception:  # nosec B110 B112
            continue

    # No level produced a tool call; return the lowest candidate as best-effort.
    return candidates[0]  # type: ignore[return-value]


async def run_think_probe(model: str, db_path: str) -> None:
    """Load the think-off result from cache or run the probe, then update the cache.

    Skips the probe when:
    - openai_compat provider (think param has no effect)
    - result is already in the in-process cache
    - result was persisted in user_prefs from a previous session (same model_id)
    """
    import sqlite3 as _sqlite3

    if config.LLM_PROVIDER == "openai_compat":
        return

    # Find model info (for model_id and think_levels).
    models = list_ollama_models()
    info = next((m for m in models if m.name == model), None)
    model_id = info.model_id if info else ""
    think_levels = info.think_levels if info else []

    # In-process cache hit.
    if model in _think_off_resolved:
        return

    # Persistent cache (user_prefs) keyed by model name + content hash.
    cache_key = f"model_think_off:{model}:{model_id}"
    cached_val: ThinkValue = None
    _found_in_db = False
    try:
        with _sqlite3.connect(db_path) as _conn:
            row = _conn.execute(
                "SELECT value FROM user_prefs WHERE key = ?", (cache_key,)
            ).fetchone()
            if row is not None:
                raw = row[0]
                # Stored as "false", "minimal", "low", etc.
                cached_val = False if raw == "false" else raw
                _found_in_db = True
    except Exception:  # nosec B110
        pass

    if _found_in_db and cached_val is not None:
        _think_off_resolved[model] = cached_val
        log.info("model_think_probe_cached", model=model, resolved=cached_val)
        return
    if _found_in_db and cached_val is False:
        _think_off_resolved[model] = False
        log.info("model_think_probe_cached", model=model, resolved=False)
        return

    # Run the probe.
    result = await probe_think_off(model, think_levels, config.OLLAMA_ENDPOINT)
    _think_off_resolved[model] = result

    # Persist to user_prefs.
    persisted = "false" if result is False else str(result)
    try:
        with _sqlite3.connect(db_path) as _conn:
            _conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (cache_key, persisted),
            )
            _conn.commit()
    except Exception as _e:  # nosec B110
        log.warning("think_probe_persist_failed", model=model, error=str(_e))

    log.info(
        "model_think_probe",
        model=model,
        resolved=result,
        think_levels=think_levels,
        model_id=model_id,
    )

    # Timeline row so the user can see the probe result.
    try:
        from utils.core.timeline import write_timeline_event

        label = (
            f"minimal"
            if result == "minimal"
            else str(result) if result else "honours think=False"
        )
        write_timeline_event(
            "INFO",
            "model",
            f"Think-off probe: {model} → {label}",
            {"model": model, "resolved": result, "model_id": model_id},
        )
    except Exception:  # nosec B110
        pass
