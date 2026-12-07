#!/usr/bin/env python3
"""Tests for utils/hardware.py — hardware detection and model recommendation logic."""

from __future__ import annotations

import importlib
import sys
from datetime import datetime, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from utils.disk.hardware import (
    HardwareProfile,
    OllamaModelInfo,
    _check_model_caps,
    _extract_param_count_b,
    _parse_size_from_parts,
    _parse_think_levels,
    _score_model,
    _think_off_resolved,
    apply_model_selection,
    detect_local_hardware,
    get_think_off_resolved,
    list_ollama_models,
    probe_think_off,
    recommend_model,
    run_think_probe,
    select_best_model,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _profile(
    ram_gb: float = 64.0, chip: str = "Apple M1 Max", cores: int = 10
) -> HardwareProfile:
    return HardwareProfile(
        chip=chip, arch="arm64", ram_gb=ram_gb, cpu_cores=cores, detected_at=_now()
    )


def _model(
    name: str,
    size_gb: float,
    has_tools: bool = True,
    ctx: int = 32768,
    has_thinking: bool = False,
    recommended_temperature: float | None = None,
) -> OllamaModelInfo:
    return OllamaModelInfo(
        name=name,
        size_gb=size_gb,
        has_tools=has_tools,
        context_length=ctx,
        has_thinking=has_thinking,
        recommended_temperature=recommended_temperature,
        last_seen_at=_now(),
    )


# ---------------------------------------------------------------------------
# detect_local_hardware
# ---------------------------------------------------------------------------


class TestDetectLocalHardware:
    @pytest.fixture(autouse=True)
    def reset_hw_cache(self):
        import utils.disk.hardware as hw

        hw._hw_cache = None
        hw._hw_cache_at = 0.0
        yield
        hw._hw_cache = None
        hw._hw_cache_at = 0.0

    def test_macos_happy_path(self):
        sysctl_results = {
            ("sysctl", "-n", "hw.memsize"): "68719476736\n",
            ("sysctl", "-n", "hw.physicalcpu"): "10\n",
        }
        profiler_out = "      Chip: Apple M1 Max\n      Memory: 64 GB\n"

        def fake_check_output(cmd, **kwargs):
            key = tuple(cmd)
            if key in sysctl_results:
                return sysctl_results[key]
            if "system_profiler" in cmd:
                return profiler_out
            raise ValueError(f"unexpected: {cmd}")

        with patch(
            "utils.disk.hardware.subprocess.check_output", side_effect=fake_check_output
        ):
            with patch("utils.disk.hardware.platform.system", return_value="Darwin"):
                with patch(
                    "utils.disk.hardware.platform.machine", return_value="arm64"
                ):
                    p = detect_local_hardware()

        assert p.chip == "Apple M1 Max"
        assert p.arch == "arm64"
        assert abs(p.ram_gb - 64.0) < 0.5
        assert p.cpu_cores == 10

    def test_linux_happy_path(self, tmp_path):
        import io

        meminfo_text = "MemTotal:       67108864 kB\nMemFree:       1000 kB\n"
        cpuinfo_text = (
            "model name\t: AMD Ryzen 9 5900X\nmodel name\t: AMD Ryzen 9 5900X\n"
        )

        def fake_open(path, *args, **kwargs):
            text = meminfo_text if "meminfo" in str(path) else cpuinfo_text
            return io.StringIO(text)

        with patch("utils.disk.hardware.platform.system", return_value="Linux"):
            with patch("utils.disk.hardware.platform.machine", return_value="x86_64"):
                with patch("utils.disk.hardware.open", fake_open, create=True):
                    p = detect_local_hardware()

        assert "AMD" in p.chip
        assert p.arch == "x86_64"
        assert abs(p.ram_gb - 64.0) < 0.5
        assert p.cpu_cores == 2

    def test_fallback_on_error(self):
        with patch(
            "utils.disk.hardware.subprocess.check_output",
            side_effect=RuntimeError("no sysctl"),
        ):
            with patch("utils.disk.hardware.platform.system", return_value="Darwin"):
                p = detect_local_hardware()

        assert p.chip == "Unknown"
        assert p.ram_gb == 0.0
        assert p.cpu_cores == 0


# ---------------------------------------------------------------------------
# _parse_size_from_parts
# ---------------------------------------------------------------------------


class TestParseSizeFromParts:
    def test_gb(self):
        assert _parse_size_from_parts(
            ["qwen2.5-coder:7b", "abc123", "4.7", "GB", "4", "hours", "ago"]
        ) == pytest.approx(4.7)

    def test_mb(self):
        assert _parse_size_from_parts(
            ["nomic-embed-text", "abc", "986", "MB", "now"]
        ) == pytest.approx(986 / 1024.0)

    def test_no_size(self):
        assert _parse_size_from_parts(["broken-line"]) == 0.0


# ---------------------------------------------------------------------------
# _check_model_caps
# ---------------------------------------------------------------------------


class TestCheckModelCaps:
    def test_tools_detected(self):
        show_out = (
            "  Capabilities:\n    completion  tools  insert\n  context length: 32768\n"
        )
        with patch(
            "utils.disk.hardware.subprocess.check_output", return_value=show_out
        ):
            has_tools, ctx, has_thinking, rec_temp, _ = _check_model_caps(
                "qwen2.5-coder:7b"
            )
        assert has_tools is True
        assert ctx == 32768

    def test_no_tools(self):
        show_out = "  Capabilities:\n    completion\n  context length: 8192\n"
        with patch(
            "utils.disk.hardware.subprocess.check_output", return_value=show_out
        ):
            has_tools, ctx, has_thinking, rec_temp, _ = _check_model_caps(
                "some-model:latest"
            )
        assert has_tools is False
        assert ctx == 8192

    def test_subprocess_failure_returns_false(self):
        with patch(
            "utils.disk.hardware.subprocess.check_output", side_effect=FileNotFoundError
        ):
            has_tools, ctx, has_thinking, rec_temp, _ = _check_model_caps(
                "missing:model"
            )
        assert has_tools is False
        assert ctx == 0
        assert has_thinking is False
        assert rec_temp is None

    def test_thinking_detected(self):
        show_out = (
            "  Capabilities:\n    completion  tools  thinking\n"
            "  context length: 131072\n"
            "  Parameters:\n    temperature  0.6\n"
        )
        with patch(
            "utils.disk.hardware.subprocess.check_output", return_value=show_out
        ):
            has_tools, ctx, has_thinking, rec_temp, _ = _check_model_caps("qwen3:32b")
        assert has_thinking is True
        assert rec_temp == pytest.approx(0.6)

    def test_thinking_absent(self):
        show_out = "  Capabilities:\n    completion  tools\n  context length: 32768\n"
        with patch(
            "utils.disk.hardware.subprocess.check_output", return_value=show_out
        ):
            has_tools, ctx, has_thinking, rec_temp, _ = _check_model_caps(
                "qwen2.5-coder:7b"
            )
        assert has_thinking is False
        assert rec_temp is None

    def test_recommended_temperature_captured(self):
        show_out = (
            "  Capabilities:\n    tools  thinking\n"
            "  context length: 32768\n"
            "  Parameters:\n    stop           <|im_end|>\n    temperature    0.6\n"
        )
        with patch(
            "utils.disk.hardware.subprocess.check_output", return_value=show_out
        ):
            _, _, _, rec_temp, _ = _check_model_caps("qwen3:32b")
        assert rec_temp == pytest.approx(0.6)

    def test_recommended_temperature_absent(self):
        show_out = "  Capabilities:\n    tools\n  context length: 32768\n"
        with patch(
            "utils.disk.hardware.subprocess.check_output", return_value=show_out
        ):
            _, _, _, rec_temp, _ = _check_model_caps("qwen2.5-coder:7b")
        assert rec_temp is None


# ---------------------------------------------------------------------------
# list_ollama_models
# ---------------------------------------------------------------------------


class TestListOllamaModels:
    @pytest.fixture(autouse=True)
    def reset_models_cache(self):
        import utils.disk.hardware as hw

        hw._models_cache = []
        hw._models_cache_at = 0.0
        yield
        hw._models_cache = []
        hw._models_cache_at = 0.0

    def test_parses_output(self):
        ollama_list = (
            "NAME                         ID            SIZE      MODIFIED\n"
            "qwen2.5-coder:7b             abc123        4.7 GB    4 hours ago\n"
            "nomic-embed-text:latest      def456        274 MB    1 day ago\n"
            "mistral:latest               ghi789        4.4 GB    3 months ago\n"
        )
        show_tools = "  Capabilities:\n    completion  tools\n  context length: 32768\n"

        def fake_check_output(cmd, **kwargs):
            if cmd == ["ollama", "list"]:
                return ollama_list
            return show_tools  # for ollama show <name>

        with patch(
            "utils.disk.hardware.subprocess.check_output", side_effect=fake_check_output
        ):
            models = list_ollama_models()

        names = [m.name for m in models]
        assert "qwen2.5-coder:7b" in names
        assert "mistral:latest" in names
        # embed model is skipped
        assert "nomic-embed-text:latest" not in names
        qwen = next(m for m in models if m.name == "qwen2.5-coder:7b")
        assert qwen.size_gb == pytest.approx(4.7)
        assert qwen.has_tools is True
        assert qwen.has_thinking is False  # show output above has no "thinking"

    def test_thinking_model_populated(self):
        ollama_list = "NAME        ID      SIZE      MODIFIED\nqwen3:32b   abc123  20.0 GB   1 hour ago\n"
        show_out = (
            "  Capabilities:\n    completion  tools  thinking\n"
            "  context length: 131072\n"
            "  Parameters:\n    temperature  0.6\n"
        )

        def fake_check_output(cmd, **kwargs):
            if cmd == ["ollama", "list"]:
                return ollama_list
            return show_out

        with patch(
            "utils.disk.hardware.subprocess.check_output", side_effect=fake_check_output
        ):
            models = list_ollama_models()

        assert len(models) == 1
        m = models[0]
        assert m.has_thinking is True
        assert m.recommended_temperature == pytest.approx(0.6)

    def test_returns_empty_when_ollama_not_running(self):
        with patch(
            "utils.disk.hardware.subprocess.check_output", side_effect=FileNotFoundError
        ):
            models = list_ollama_models()
        assert models == []


# ---------------------------------------------------------------------------
# recommend_model
# ---------------------------------------------------------------------------


class TestRecommendModel:
    def test_picks_highest_scoring_model(self):
        # Dynamic scoring: 32b > 7b by parameter count
        profile = _profile(ram_gb=64.0)
        available = [
            _model("qwen2.5-coder:32b", size_gb=19.0),
            _model("qwen2.5-coder:7b", size_gb=4.7),
        ]
        result = recommend_model(profile, available)
        assert result == "qwen2.5-coder:32b"

    def test_skips_oversized_model(self):
        # 16 GB RAM: budget = 10.4 GB → 32b (19 GB) doesn't fit; 7b (4.7 GB) does
        profile = _profile(ram_gb=16.0)
        available = [
            _model("qwen2.5-coder:32b", size_gb=19.0),
            _model("qwen2.5-coder:7b", size_gb=4.7),
        ]
        result = recommend_model(profile, available)
        assert result == "qwen2.5-coder:7b"

    def test_tools_required_skips_non_tools_model(self):
        profile = _profile(ram_gb=64.0)
        available = [
            _model("some-big-model:latest", size_gb=20.0, has_tools=False),
            _model("qwen2.5-coder:7b", size_gb=4.7, has_tools=True),
        ]
        result = recommend_model(profile, available)
        assert result == "qwen2.5-coder:7b"

    def test_returns_none_when_nothing_fits(self):
        # Only 2 GB RAM; no model fits (smallest is 4.7 GB)
        profile = _profile(ram_gb=2.0)
        available = [_model("qwen2.5-coder:7b", size_gb=4.7)]
        result = recommend_model(profile, available)
        assert result is None

    def test_returns_none_when_no_tools_models(self):
        profile = _profile(ram_gb=64.0)
        available = [_model("text-only:latest", size_gb=4.0, has_tools=False)]
        result = recommend_model(profile, available)
        assert result is None

    def test_returns_none_when_empty_list(self):
        profile = _profile(ram_gb=64.0)
        result = recommend_model(profile, [])
        assert result is None

    def test_fallback_for_unknown_model_names(self):
        # No "b" in model names → fallback to size_gb * 0.5; larger wins
        profile = _profile(ram_gb=32.0)
        available = [
            _model("custom-llm:latest", size_gb=12.0, has_tools=True),
            _model("another-llm:v2", size_gb=8.0, has_tools=True),
        ]
        result = recommend_model(profile, available)
        assert result == "custom-llm:latest"  # size_gb=12.0 → score 6.0 > 4.0

    def test_variant_tag_with_param_count(self):
        # qwen2.5-coder:32b-q4_K_M → "32b" extracted → score 32.0
        profile = _profile(ram_gb=64.0)
        available = [_model("qwen2.5-coder:32b-q4_K_M", size_gb=19.0, has_tools=True)]
        result = recommend_model(profile, available)
        assert result == "qwen2.5-coder:32b-q4_K_M"

    def test_larger_param_count_wins(self):
        # 32b > 7b by score regardless of family
        profile = _profile(ram_gb=64.0)
        available = [
            _model("qwen3:32b", size_gb=20.0),
            _model("qwen2.5-coder:7b", size_gb=4.7),
        ]
        result = recommend_model(profile, available)
        assert result == "qwen3:32b"

    def test_thinking_bonus_breaks_tie(self):
        # Two 32b models: one has thinking (+2.0 bonus) → thinking model wins
        profile = _profile(ram_gb=64.0)
        available = [
            _model("qwen3:32b", size_gb=20.0, has_thinking=True),
            _model("qwen2.5-coder:32b", size_gb=19.0, has_thinking=False),
        ]
        result = recommend_model(profile, available)
        assert result == "qwen3:32b"

    def test_larger_model_beats_smaller_thinking_model(self):
        # Dynamic scoring: 32b (score 32) beats 14b+thinking (score 16)
        profile = _profile(ram_gb=64.0)
        available = [
            _model("qwen2.5-coder:32b", size_gb=19.0, has_thinking=False),
            _model("qwen3:14b", size_gb=9.0, has_thinking=True),
        ]
        result = recommend_model(profile, available)
        assert result == "qwen2.5-coder:32b"  # 32 > 16

    def test_qwen3_8b_beats_qwen25_7b(self):
        # 8b (score 8) beats 7b (score 7)
        profile = _profile(ram_gb=16.0)
        available = [
            _model("qwen3:8b", size_gb=5.2),
            _model("qwen2.5-coder:7b", size_gb=4.7),
        ]
        result = recommend_model(profile, available)
        assert result == "qwen3:8b"

    def test_no_candidate_models_constant(self):
        # CANDIDATE_MODELS was removed; this import must not exist
        import utils.disk.hardware as hw

        assert not hasattr(hw, "CANDIDATE_MODELS")


# ---------------------------------------------------------------------------
# _extract_param_count_b and _score_model
# ---------------------------------------------------------------------------


class TestExtractParamCountAndScore:
    def test_simple_param_count(self):
        assert _extract_param_count_b("qwen3:32b") == pytest.approx(32.0)

    def test_decimal_param_count(self):
        assert _extract_param_count_b("qwen3.8:27b-mlx") == pytest.approx(27.0)

    def test_no_param_count(self):
        assert _extract_param_count_b("custom-llm:latest") is None

    def test_moe_model(self):
        assert _extract_param_count_b("qwen3:30b-a3b") == pytest.approx(30.0)

    def test_score_no_thinking(self):
        m = _model("qwen3:32b", size_gb=20.0, has_thinking=False)
        assert _score_model(m) == pytest.approx(32.0)

    def test_score_thinking_bonus(self):
        m = _model("qwen3:32b", size_gb=20.0, has_thinking=True)
        assert _score_model(m) == pytest.approx(34.0)  # 32 + 2

    def test_score_fallback_no_param_count(self):
        m = _model("custom-llm:latest", size_gb=12.0, has_thinking=False)
        assert _score_model(m) == pytest.approx(6.0)  # 12.0 * 0.5

    def test_has_thinking_defaults_false(self):
        m = OllamaModelInfo(
            name="test:7b", size_gb=4.0, has_tools=True, context_length=32768
        )
        assert m.has_thinking is False
        assert m.recommended_temperature is None


# ---------------------------------------------------------------------------
# select_best_model
# ---------------------------------------------------------------------------


class TestSelectBestModel:
    def test_returns_current_model_when_recommendation_fails(self, isolated_config):
        import importlib
        import config

        importlib.reload(sys.modules["config"])
        import config

        with patch(
            "utils.disk.hardware.detect_local_hardware",
            return_value=_profile(ram_gb=1.0),
        ):
            with patch("utils.disk.hardware.list_ollama_models", return_value=[]):
                result = select_best_model()

        assert result == config.OLLAMA_MODEL

    def test_returns_recommended_model(self):
        with patch(
            "utils.disk.hardware.detect_local_hardware",
            return_value=_profile(ram_gb=64.0),
        ):
            with patch(
                "utils.disk.hardware.list_ollama_models",
                return_value=[_model("qwen2.5-coder:32b", 19.0)],
            ):
                result = select_best_model()

        assert result == "qwen2.5-coder:32b"


# ---------------------------------------------------------------------------
# apply_model_selection
# ---------------------------------------------------------------------------


class TestApplyModelSelection:
    def test_updates_config_and_writes_yaml(self, tmp_path, isolated_config):
        import importlib
        import yaml

        isolated_config.write_text(yaml.dump({"ollama": {"model": "qwen2.5-coder:7b"}}))
        importlib.reload(sys.modules["config"])
        import config

        apply_model_selection("qwen2.5-coder:32b")

        assert config.OLLAMA_MODEL == "qwen2.5-coder:32b"
        written = yaml.safe_load(isolated_config.read_text())
        assert written["ollama"]["model"] == "qwen2.5-coder:32b"


# ---------------------------------------------------------------------------
# _parse_think_levels
# ---------------------------------------------------------------------------


class TestParseThinkLevels:
    def test_levels_line_parsed(self):
        raw = (
            "  Capabilities\n    completion\n    tools\n    thinking\n"
            "  Thinking\n    Levels    minimal    low    medium    high\n"
        )
        assert _parse_think_levels(raw) == ["minimal", "low", "medium", "high"]

    def test_levels_line_filtered_to_known(self):
        # 'default' is not a recognised level
        raw = "  Thinking levels: minimal default low medium high\n"
        assert _parse_think_levels(raw) == ["minimal", "low", "medium", "high"]

    def test_no_levels_line(self):
        raw = "  Capabilities\n    completion\n    tools\n"
        assert _parse_think_levels(raw) == []

    def test_levels_in_thinking_section(self):
        raw = "  thinking\n  Level minimal\n"
        assert _parse_think_levels(raw) == ["minimal"]

    def test_check_model_caps_parses_think_levels(self):
        show_out = (
            "  Capabilities:\n    completion  tools  thinking\n"
            "  Thinking\n    Levels    minimal    low    medium    high\n"
            "  context length: 32768\n"
        )
        with patch(
            "utils.disk.hardware.subprocess.check_output", return_value=show_out
        ):
            _, _, has_thinking, _, think_levels = _check_model_caps(
                "inkling-2-mini:latest"
            )
        assert has_thinking is True
        assert think_levels == ["minimal", "low", "medium", "high"]

    def test_check_model_caps_no_levels_for_non_thinking(self):
        show_out = "  Capabilities:\n    completion  tools\n  context length: 32768\n"
        with patch(
            "utils.disk.hardware.subprocess.check_output", return_value=show_out
        ):
            _, _, _, _, think_levels = _check_model_caps("qwen2.5-coder:7b")
        assert think_levels == []


# ---------------------------------------------------------------------------
# get_think_off_resolved / probe_think_off
# ---------------------------------------------------------------------------


class TestThinkOffProbe:
    @pytest.fixture(autouse=True)
    def clear_cache(self):
        import utils.disk.hardware as hw

        hw._think_off_resolved.clear()
        yield
        hw._think_off_resolved.clear()

    def test_get_returns_false_before_probe(self):
        assert get_think_off_resolved("unknown-model") is False

    def test_get_returns_cached_value(self):
        import utils.disk.hardware as hw

        hw._think_off_resolved["my-model"] = "minimal"
        assert get_think_off_resolved("my-model") == "minimal"

    def test_probe_honours_think_false(self):
        """When think=False produces a tool call, probe returns False."""
        import asyncio
        import types

        fake_msg = types.SimpleNamespace(
            tool_calls=[types.SimpleNamespace()],
            content="",
        )
        fake_resp = types.SimpleNamespace(
            message=fake_msg,
            done_reason="stop",
            eval_count=5,
        )

        class FakeAsyncClient:
            async def chat(self, **kwargs):
                return fake_resp

        with patch("utils.disk.hardware.ollama") as mock_ollama:
            mock_ollama.AsyncClient.return_value = FakeAsyncClient()
            result = asyncio.run(
                probe_think_off("qwen3:32b", [], "http://localhost:11434")
            )

        assert result is False

    def test_probe_detects_hidden_thinking_and_falls_back(self):
        """When think=False is ignored (length done_reason, no output), probe tries minimal."""
        import asyncio
        import types

        truncated_msg = types.SimpleNamespace(tool_calls=None, content="")
        truncated_resp = types.SimpleNamespace(
            message=truncated_msg,
            done_reason="length",
            eval_count=256,
        )
        minimal_msg = types.SimpleNamespace(
            tool_calls=[types.SimpleNamespace()],
            content="",
        )
        minimal_resp = types.SimpleNamespace(
            message=minimal_msg,
            done_reason="stop",
            eval_count=50,
        )

        class FakeAsyncClient:
            async def chat(self, **kwargs):
                if kwargs.get("think") is False:
                    return truncated_resp
                return minimal_resp

        with patch("utils.disk.hardware.ollama") as mock_ollama:
            mock_ollama.AsyncClient.return_value = FakeAsyncClient()
            result = asyncio.run(
                probe_think_off(
                    "inkling-2-mini:26b",
                    ["minimal", "low", "medium", "high"],
                    "http://localhost:11434",
                )
            )

        assert result == "minimal"

    def test_probe_connection_error_returns_false(self):
        """A connection failure returns False (safe default)."""
        import asyncio

        class FakeAsyncClient:
            async def chat(self, **kwargs):
                raise ConnectionError("connection refused")

        with patch("utils.disk.hardware.ollama") as mock_ollama:
            mock_ollama.AsyncClient.return_value = FakeAsyncClient()
            result = asyncio.run(
                probe_think_off("missing:model", [], "http://localhost:11434")
            )

        assert result is False

    def test_run_think_probe_stores_result(self, tmp_path, pueo_dirs):
        """run_think_probe writes result to in-process cache and user_prefs."""
        import asyncio
        import sqlite3
        import types
        import utils.disk.hardware as hw

        db_path = str(tmp_path / "state.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT)")
            conn.commit()

        truncated_msg = types.SimpleNamespace(tool_calls=None, content="")
        truncated_resp = types.SimpleNamespace(
            message=truncated_msg, done_reason="length", eval_count=256
        )
        minimal_msg = types.SimpleNamespace(
            tool_calls=[types.SimpleNamespace()], content=""
        )
        minimal_resp = types.SimpleNamespace(
            message=minimal_msg, done_reason="stop", eval_count=50
        )

        class FakeAsyncClient:
            async def chat(self, **kwargs):
                if kwargs.get("think") is False:
                    return truncated_resp
                return minimal_resp

        show_out = (
            "  Capabilities:\n    completion  tools  thinking\n"
            "  Thinking\n    Levels    minimal    low    medium    high\n"
            "  context length: 32768\n"
        )

        def fake_check_output(cmd, **kwargs):
            if cmd == ["ollama", "list"]:
                return "NAME                     ID         SIZE    MODIFIED\ninkling:latest           abc123     16 GB   1 day ago\n"
            return show_out

        with patch(
            "utils.disk.hardware.subprocess.check_output", side_effect=fake_check_output
        ):
            hw._models_cache = []
            hw._models_cache_at = 0.0

            with patch("utils.disk.hardware.ollama") as mock_ollama:
                mock_ollama.AsyncClient.return_value = FakeAsyncClient()
                with patch("utils.disk.hardware.config") as mock_cfg:
                    mock_cfg.LLM_PROVIDER = "ollama"
                    mock_cfg.OLLAMA_ENDPOINT = "http://localhost:11434"
                    asyncio.run(run_think_probe("inkling:latest", db_path))

        assert hw._think_off_resolved.get("inkling:latest") == "minimal"

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key LIKE 'model_think_off:inkling:latest:%'"
            ).fetchone()
        assert row is not None
        assert row[0] == "minimal"

    def test_run_think_probe_skips_openai_compat(self, tmp_path):
        """run_think_probe does nothing for openai_compat provider."""
        import asyncio
        import utils.disk.hardware as hw

        with patch("utils.disk.hardware.config") as mock_cfg:
            mock_cfg.LLM_PROVIDER = "openai_compat"
            asyncio.run(run_think_probe("any-model", str(tmp_path / "state.db")))

        assert "any-model" not in hw._think_off_resolved

    def test_run_think_probe_uses_db_cache(self, tmp_path, pueo_dirs):
        """run_think_probe loads a cached result from user_prefs without re-probing."""
        import asyncio
        import sqlite3
        import utils.disk.hardware as hw

        db_path = str(tmp_path / "state.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?, ?)",
                ("model_think_off:my-model:", "minimal"),
            )
            conn.commit()

        probe_called = [False]

        async def fake_probe(*args, **kwargs):
            probe_called[0] = True
            return False

        with patch("utils.disk.hardware.config") as mock_cfg:
            mock_cfg.LLM_PROVIDER = "ollama"
            mock_cfg.OLLAMA_ENDPOINT = "http://localhost:11434"
            with patch("utils.disk.hardware.list_ollama_models", return_value=[]):
                with patch("utils.disk.hardware.probe_think_off", fake_probe):
                    asyncio.run(run_think_probe("my-model", db_path))

        assert hw._think_off_resolved.get("my-model") == "minimal"
        assert not probe_called[0]


# ---------------------------------------------------------------------------
# _scale_num_predict / _resolve_think (via ollama_client helpers)
# ---------------------------------------------------------------------------


class TestOllamaClientThinkSubstitution:
    def test_resolve_think_false_no_substitution(self):
        """When probe result is False, _resolve_think returns False unchanged."""
        import utils.disk.hardware as hw
        from utils.llm.ollama_client import _resolve_think, _scale_num_predict

        hw._think_off_resolved["m"] = False
        assert _resolve_think("m", False) is False

    def test_resolve_think_false_substitutes_level(self):
        """When probe result is 'minimal', _resolve_think substitutes it."""
        import utils.disk.hardware as hw
        from utils.llm.ollama_client import _resolve_think

        hw._think_off_resolved["m"] = "minimal"
        assert _resolve_think("m", False) == "minimal"

    def test_resolve_think_non_false_passthrough(self):
        """Non-False think values pass through unchanged."""
        from utils.llm.ollama_client import _resolve_think

        assert _resolve_think("m", "low") == "low"
        assert _resolve_think("m", None) is None
        assert _resolve_think("m", True) is True

    def test_scale_num_predict_doubles_on_substitution(self):
        """When think=False was substituted to a level, num_predict is doubled."""
        from utils.llm.ollama_client import _scale_num_predict

        opts = {"temperature": 0.0, "num_predict": 1000}
        result = _scale_num_predict(opts, False, "minimal")
        assert result["num_predict"] == 2000

    def test_scale_num_predict_no_change_when_honoured(self):
        """When think=False is honoured, num_predict is not changed."""
        from utils.llm.ollama_client import _scale_num_predict

        opts = {"temperature": 0.0, "num_predict": 1000}
        result = _scale_num_predict(opts, False, False)
        assert result["num_predict"] == 1000

    def test_scale_num_predict_no_change_when_no_num_predict(self):
        """When options has no num_predict, it stays absent after substitution."""
        from utils.llm.ollama_client import _scale_num_predict

        opts = {"temperature": 0.0}
        result = _scale_num_predict(opts, False, "minimal")
        assert "num_predict" not in result

    def test_scale_num_predict_no_change_when_requested_not_false(self):
        """When caller did not request think=False, options are unchanged."""
        from utils.llm.ollama_client import _scale_num_predict

        opts = {"temperature": 0.0, "num_predict": 500}
        result = _scale_num_predict(opts, "low", "low")
        assert result["num_predict"] == 500

    def test_chat_with_tools_applies_think_substitution(self):
        """When probe resolved to a level string, chat_with_tools passes that level to Ollama."""
        import asyncio
        from unittest.mock import MagicMock, patch
        import utils.disk.hardware as hw
        from utils.llm.ollama_client import OllamaClient

        hw._think_off_resolved["stub-model"] = "minimal"
        try:
            resp = MagicMock()
            resp.message.content = ""
            resp.message.tool_calls = None
            resp.message.thinking = None
            resp.eval_duration = None
            resp.load_duration = None
            resp.prompt_eval_count = None
            resp.eval_count = None
            resp.done_reason = None

            client = OllamaClient()
            captured: list[dict] = []

            async def _fake_chat(**kwargs):
                captured.append(dict(kwargs))
                return resp

            with patch.object(client._client, "chat", side_effect=_fake_chat):
                asyncio.run(
                    client.chat_with_tools(
                        model="stub-model",
                        messages=[{"role": "user", "content": "hi"}],
                        tools=[],
                        think=False,
                    )
                )

            assert len(captured) == 1, "chat should have been called once"
            assert (
                captured[0].get("think") == "minimal"
            ), "think=False must be substituted with the probe-resolved level"
        finally:
            hw._think_off_resolved.pop("stub-model", None)
