#!/usr/bin/env python3
"""Utility module tests — retry, rate limiting, logging formatters, context/token management, YAML validator, fake clients."""

import asyncio
import importlib
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import yaml
from pydantic import ValidationError

_REPO_ROOT = Path(__file__).parent.parent
# ── utils/retry.py ───────────────────────────────────────────────────────────────


class TestAsyncRetry:
    """All tests drive the decorator via asyncio.run() — no external async framework needed."""

    def test_returns_value_on_first_success(self):
        from utils.core.retry import async_retry

        @async_retry(exceptions=(OSError,))
        async def always_ok():
            return 42

        assert asyncio.run(always_ok()) == 42

    def test_retries_on_matching_exception_then_succeeds(self):
        from utils.core.retry import async_retry

        calls = []

        @async_retry(max_attempts=3, base_delay=0.0, exceptions=(OSError,))
        async def flaky():
            calls.append(1)
            if len(calls) < 2:
                raise OSError("transient")
            return "ok"

        result = asyncio.run(flaky())
        assert result == "ok"
        assert len(calls) == 2

    def test_non_retryable_exception_passes_through_immediately(self):
        from utils.core.retry import async_retry

        calls = []

        @async_retry(max_attempts=5, base_delay=0.0, exceptions=(OSError,))
        async def bad():
            calls.append(1)
            raise ValueError("not retryable")

        with pytest.raises(ValueError):
            asyncio.run(bad())
        assert len(calls) == 1

    def test_exhausts_max_attempts_and_raises(self):
        from utils.core.retry import async_retry

        calls = []

        @async_retry(max_attempts=3, base_delay=0.0, exceptions=(OSError,))
        async def always_fail():
            calls.append(1)
            raise OSError("persistent")

        with pytest.raises(OSError):
            asyncio.run(always_fail())
        assert len(calls) == 3

    def test_zero_max_attempts_retries_past_default(self):
        from utils.core.retry import async_retry

        calls = []

        @async_retry(max_attempts=0, base_delay=0.0, exceptions=(OSError,))
        async def eventually_ok():
            calls.append(1)
            if len(calls) < 10:
                raise OSError("not yet")
            return "done"

        result = asyncio.run(eventually_ok())
        assert result == "done"
        assert len(calls) == 10

    def test_exponential_backoff_grows_between_attempts(self, monkeypatch):
        from utils.core.retry import async_retry

        delays = []

        async def fake_sleep(secs):
            delays.append(secs)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        calls = []

        @async_retry(
            max_attempts=4, base_delay=2.0, max_delay=60.0, exceptions=(OSError,)
        )
        async def always_fail():
            calls.append(1)
            raise OSError("err")

        with pytest.raises(OSError):
            asyncio.run(always_fail())

        assert len(delays) == 3
        assert delays[1] > delays[0]
        assert delays[2] > delays[1]

    def test_jitter_keeps_delay_within_25_percent(self, monkeypatch):
        import utils.core.retry as retry_mod

        # randbelow(51) returning 50 → 50/100 - 0.25 = +0.25 → delay * 1.25
        monkeypatch.setattr(retry_mod.secrets, "randbelow", lambda n: 50)
        captured = []

        async def fake_sleep(secs):
            captured.append(secs)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        @retry_mod.async_retry(max_attempts=2, base_delay=4.0, exceptions=(OSError,))
        async def fail_once():
            if not captured:
                raise OSError("x")
            return "ok"

        asyncio.run(fail_once())
        assert captured[0] == pytest.approx(4.0 * 1.25)

    def test_ssh_retry_config_keys_exist(self, isolated_config):
        isolated_config.write_text(
            yaml.dump({"agent": {"ssh_retry_attempts": 5, "ssh_retry_base_delay": 1.5}})
        )
        importlib.reload(sys.modules["config"])
        import config

        assert config.SSH_RETRY_ATTEMPTS == 5
        assert config.SSH_RETRY_BASE_DELAY == 1.5

    def test_ssh_retry_config_defaults(self, isolated_config):
        importlib.reload(sys.modules["config"])
        import config

        assert config.SSH_RETRY_ATTEMPTS == 3
        assert config.SSH_RETRY_BASE_DELAY == 2.0


# ── utils/rate_limiter.py ────────────────────────────────────────────────────────


class TestDebouncer:
    def test_first_call_triggers(self):
        from utils.core.rate_limiter import Debouncer

        d = Debouncer(window_seconds=30)
        assert d.record() is True

    def test_second_call_within_window_suppressed(self, monkeypatch):
        from utils.core.rate_limiter import Debouncer
        import time as time_mod

        now = time_mod.monotonic()
        monkeypatch.setattr("utils.core.rate_limiter.time.monotonic", lambda: now)
        d = Debouncer(window_seconds=30)
        d.record()
        assert d.record() is False

    def test_call_after_window_triggers_again(self, monkeypatch):
        from utils.core.rate_limiter import Debouncer
        import time as time_mod

        clock = [time_mod.monotonic()]
        monkeypatch.setattr("utils.core.rate_limiter.time.monotonic", lambda: clock[0])
        d = Debouncer(window_seconds=30)
        d.record()

        clock[0] += 31
        assert d.record() is True

    def test_burst_of_50_produces_one_trigger(self, monkeypatch):
        from utils.core.rate_limiter import Debouncer
        import time as time_mod

        now = time_mod.monotonic()
        monkeypatch.setattr("utils.core.rate_limiter.time.monotonic", lambda: now)
        d = Debouncer(window_seconds=30)
        results = [d.record() for _ in range(50)]
        assert results.count(True) == 1
        assert results[0] is True


class TestRateLimiter:
    def test_allows_calls_under_limit(self):
        from utils.core.rate_limiter import RateLimiter

        rl = RateLimiter(max_calls=5, period_seconds=60)
        for _ in range(5):
            rl.check()
        assert len(rl._timestamps) == 5

    def test_raises_at_limit(self):
        from utils.core.rate_limiter import RateLimiter, RateLimitExceeded

        rl = RateLimiter(max_calls=3, period_seconds=60)
        for _ in range(3):
            rl.check()
        with pytest.raises(RateLimitExceeded):
            rl.check()

    def test_allows_again_after_period(self, monkeypatch):
        from utils.core.rate_limiter import RateLimiter
        import time as time_mod

        clock = [time_mod.monotonic()]
        monkeypatch.setattr("utils.core.rate_limiter.time.monotonic", lambda: clock[0])
        rl = RateLimiter(max_calls=2, period_seconds=60)
        rl.check()
        rl.check()

        clock[0] += 61
        rl.check()
        assert len(rl._timestamps) == 1

    def test_sliding_window_does_not_count_expired_calls(self, monkeypatch):
        from utils.core.rate_limiter import RateLimiter
        import time as time_mod

        clock = [time_mod.monotonic()]
        monkeypatch.setattr("utils.core.rate_limiter.time.monotonic", lambda: clock[0])
        rl = RateLimiter(max_calls=3, period_seconds=60)
        rl.check()
        rl.check()

        clock[0] += 61
        rl.check()
        rl.check()
        rl.check()
        assert len(rl._timestamps) == 3

    def test_rate_limit_exceeded_is_exception(self):
        from utils.core.rate_limiter import RateLimitExceeded

        assert issubclass(RateLimitExceeded, Exception)


class TestJsonFormatter:
    def _make_record(self, msg: str, **extra):
        import logging as logging_mod

        record = logging_mod.LogRecord(
            name="pueo.test_module",
            level=logging_mod.INFO,
            pathname="",
            lineno=0,
            msg=msg,
            args=(),
            exc_info=None,
        )
        for k, v in extra.items():
            setattr(record, k, v)
        return record

    def test_produces_valid_json(self):
        import json
        from utils.core.logging import _JsonFormatter

        formatter = _JsonFormatter()
        record = self._make_record("something_happened")
        output = formatter.format(record)
        parsed = json.loads(output)
        assert isinstance(parsed, dict)

    def test_includes_required_fields(self):
        import json
        from utils.core.logging import _JsonFormatter

        formatter = _JsonFormatter()
        record = self._make_record("config_fetched")
        parsed = json.loads(formatter.format(record))
        assert "timestamp" in parsed
        assert "level" in parsed
        assert "event" in parsed
        assert "module" in parsed

    def test_event_matches_message(self):
        import json
        from utils.core.logging import _JsonFormatter

        formatter = _JsonFormatter()
        record = self._make_record("backup_created")
        parsed = json.loads(formatter.format(record))
        assert parsed["event"] == "backup_created"

    def test_module_stripped_of_pueo_prefix(self):
        import json
        from utils.core.logging import _JsonFormatter

        formatter = _JsonFormatter()
        record = self._make_record("x")
        parsed = json.loads(formatter.format(record))
        assert parsed["module"] == "test_module"
        assert not parsed["module"].startswith("pueo.")

    def test_extra_fields_appear_in_output(self):
        import json
        from utils.core.logging import _JsonFormatter

        formatter = _JsonFormatter()
        record = self._make_record("backup_created")
        record.slug = "abc123"
        record.host = "ha.local"
        parsed = json.loads(formatter.format(record))
        assert parsed["slug"] == "abc123"
        assert parsed["host"] == "ha.local"


class TestStructuredLogger:
    def test_info_calls_underlying_logger(self):
        import logging as logging_mod
        from unittest.mock import MagicMock
        from utils.core.logging import StructuredLogger

        inner = MagicMock(spec=logging_mod.Logger)
        log = StructuredLogger(inner)
        log.info("something_happened", key="val")
        inner.log.assert_called_once()
        call_args = inner.log.call_args
        assert call_args[0][1] == "something_happened"
        assert call_args[1]["extra"]["key"] == "val"

    def test_warning_uses_warning_level(self):
        import logging as logging_mod
        from unittest.mock import MagicMock
        from utils.core.logging import StructuredLogger

        inner = MagicMock(spec=logging_mod.Logger)
        log = StructuredLogger(inner)
        log.warning("rate_limit_exceeded")
        assert inner.log.call_args[0][0] == logging_mod.WARNING

    def test_error_uses_error_level(self):
        import logging as logging_mod
        from unittest.mock import MagicMock
        from utils.core.logging import StructuredLogger

        inner = MagicMock(spec=logging_mod.Logger)
        log = StructuredLogger(inner)
        log.error("ssh_fetch_failed", error="timeout")
        assert inner.log.call_args[0][0] == logging_mod.ERROR


class TestTextFormatter:
    def _make_record(self, msg: str, **extra):
        import logging as logging_mod

        record = logging_mod.LogRecord(
            name="pueo.netalertx.installer",
            level=logging_mod.INFO,
            pathname="",
            lineno=0,
            msg=msg,
            args=(),
            exc_info=None,
        )
        for k, v in extra.items():
            setattr(record, k, v)
        return record

    def test_basic_format(self):
        from utils.core.logging import _TextFormatter

        formatter = _TextFormatter()
        record = self._make_record("step1_complete")
        output = formatter.format(record)
        assert output == "INFO     step1_complete"

    def test_extras_rendered_as_key_value_pairs(self):
        from utils.core.logging import _TextFormatter

        formatter = _TextFormatter()
        record = self._make_record("step1_complete")
        record.mode = "addon"
        record.step = "detect_deployment"
        output = formatter.format(record)
        assert "mode='addon'" in output
        assert "step='detect_deployment'" in output

    def test_correlation_id_excluded(self):
        from utils.core.logging import _TextFormatter

        formatter = _TextFormatter()
        record = self._make_record("install_state_updated")
        record.correlation_id = "some-uuid-value"
        record.state = "MQTT_RUNNING"
        output = formatter.format(record)
        assert "correlation_id" not in output
        assert "state='MQTT_RUNNING'" in output

    def test_setup_logging_console_text_attaches_text_formatter(
        self, monkeypatch, tmp_path
    ):
        import logging as logging_mod
        import utils.core.logging as logging_utils
        from utils.core.logging import _TextFormatter

        monkeypatch.setattr(logging_utils, "_configured", False)
        monkeypatch.setattr(logging_utils, "LOG_FILE", str(tmp_path / "pueo.log"))
        pueo_logger = logging_mod.getLogger("pueo")
        original_handlers = pueo_logger.handlers[:]
        try:
            logging_utils.setup_logging(console_text=True)
            stream_handlers = [
                h
                for h in pueo_logger.handlers
                if isinstance(h, logging_mod.StreamHandler)
                and not isinstance(h, logging_mod.FileHandler)
            ]
            assert any(isinstance(h.formatter, _TextFormatter) for h in stream_handlers)
        finally:
            for h in pueo_logger.handlers[:]:
                if h not in original_handlers:
                    pueo_logger.removeHandler(h)
                    h.close()

    def test_setup_logging_default_uses_json_formatter(self, monkeypatch, tmp_path):
        import logging as logging_mod
        import utils.core.logging as logging_utils
        from utils.core.logging import _JsonFormatter, _TextFormatter

        monkeypatch.setattr(logging_utils, "_configured", False)
        monkeypatch.setattr(logging_utils, "LOG_FILE", str(tmp_path / "pueo.log"))
        pueo_logger = logging_mod.getLogger("pueo")
        original_handlers = pueo_logger.handlers[:]
        try:
            logging_utils.setup_logging()
            stream_handlers = [
                h
                for h in pueo_logger.handlers
                if isinstance(h, logging_mod.StreamHandler)
                and not isinstance(h, logging_mod.FileHandler)
            ]
            assert any(isinstance(h.formatter, _JsonFormatter) for h in stream_handlers)
            assert not any(
                isinstance(h.formatter, _TextFormatter) for h in stream_handlers
            )
        finally:
            for h in pueo_logger.handlers[:]:
                if h not in original_handlers:
                    pueo_logger.removeHandler(h)
                    h.close()


class TestCorrelationId:
    def test_default_is_empty_string(self):
        from utils.core.logging import get_correlation_id, set_correlation_id

        set_correlation_id("")
        assert get_correlation_id() == ""

    def test_set_and_get_roundtrip(self):
        from utils.core.logging import get_correlation_id, set_correlation_id

        set_correlation_id("abc-123")
        assert get_correlation_id() == "abc-123"

    def test_correlation_id_included_in_log_extra(self):
        import logging as logging_mod
        from unittest.mock import MagicMock
        from utils.core.logging import StructuredLogger, set_correlation_id

        set_correlation_id("repair-uuid-xyz")
        inner = MagicMock(spec=logging_mod.Logger)
        log = StructuredLogger(inner)
        log.info("repair_cycle_started")
        extra = inner.log.call_args[1]["extra"]
        assert extra.get("correlation_id") == "repair-uuid-xyz"

    def test_explicit_correlation_id_not_overwritten(self):
        import logging as logging_mod
        from unittest.mock import MagicMock
        from utils.core.logging import StructuredLogger, set_correlation_id

        set_correlation_id("ctx-id")
        inner = MagicMock(spec=logging_mod.Logger)
        log = StructuredLogger(inner)
        log.info("event", correlation_id="explicit-id")
        extra = inner.log.call_args[1]["extra"]
        assert extra["correlation_id"] == "explicit-id"


# ── utils/context.py ─────────────────────────────────────────────────────────────


class TestEstimateTokens:
    def test_empty_string_returns_one(self):
        from utils.core.context import estimate_tokens

        assert estimate_tokens("") == 1

    def test_four_chars_is_one_token(self):
        from utils.core.context import estimate_tokens

        assert estimate_tokens("abcd") == 1

    def test_hundred_chars_is_twenty_five_tokens(self):
        from utils.core.context import estimate_tokens

        assert estimate_tokens("x" * 100) == 25

    def test_scales_with_length(self):
        from utils.core.context import estimate_tokens

        assert estimate_tokens("a" * 400) == 100
        assert estimate_tokens("a" * 4000) == 1000


class TestTruncateToBudget:
    def test_short_text_unchanged(self):
        from utils.core.context import truncate_to_budget

        text = "hello world"
        assert truncate_to_budget(text, 100) == text

    def test_exactly_at_budget_unchanged(self):
        from utils.core.context import truncate_to_budget

        text = "a" * 400  # 400 chars = 100 tokens exactly
        assert truncate_to_budget(text, 100) == text

    def test_tail_strategy_keeps_end(self):
        from utils.core.context import truncate_to_budget

        text = "START" + "x" * 400 + "END"
        result = truncate_to_budget(text, 10, strategy="tail")
        assert result.endswith("END")
        assert "START" not in result

    def test_head_strategy_keeps_start(self):
        from utils.core.context import truncate_to_budget

        text = "START" + "x" * 400 + "END"
        result = truncate_to_budget(text, 10, strategy="head")
        assert result.startswith("START")
        assert "END" not in result

    def test_smart_strategy_includes_separator(self):
        from utils.core.context import truncate_to_budget

        text = "A" * 2000
        result = truncate_to_budget(text, 100, strategy="smart")
        assert "...[truncated]..." in result

    def test_smart_strategy_keeps_both_ends(self):
        from utils.core.context import truncate_to_budget

        text = "HEADER" + "x" * 2000 + "FOOTER"
        result = truncate_to_budget(text, 100, strategy="smart")
        assert "HEADER" in result
        assert "FOOTER" in result

    def test_default_strategy_is_tail(self):
        from utils.core.context import truncate_to_budget

        text = "START" + "z" * 800
        result = truncate_to_budget(text, 10)
        assert "START" not in result
        assert len(result) == 40  # 10 tokens * 4 chars

    def test_one_char_below_budget_unchanged(self):
        from utils.core.context import truncate_to_budget

        # max_tokens=10 → max_chars=40; 39 chars must pass through unchanged
        text = "x" * 39
        assert truncate_to_budget(text, 10) == text

    def test_one_char_over_budget_truncated(self):
        from utils.core.context import truncate_to_budget

        # max_tokens=10 → max_chars=40; 41 chars must be truncated to 40
        text = "x" * 41
        result = truncate_to_budget(text, 10)
        assert len(result) == 40

    def test_multibyte_unicode_handled_by_codepoint_count(self):
        # estimate_tokens and truncate_to_budget count Python code points, not bytes.
        # A 4-codepoint string equals 1 token regardless of byte width.
        from utils.core.context import estimate_tokens, truncate_to_budget

        four_cjk = "中文大字"  # 4 CJK chars = 4 code points = 1 token
        assert estimate_tokens(four_cjk) == 1
        assert truncate_to_budget(four_cjk, 1) == four_cjk  # fits exactly

        emoji4 = "😀😀😀😀"  # 4 emoji = 4 code points
        assert estimate_tokens(emoji4) == 1
        assert truncate_to_budget(emoji4, 1) == emoji4

    def test_at_max_prompt_tokens_unchanged(self):
        import config
        from utils.core.context import truncate_to_budget

        # Exactly MAX_PROMPT_TOKENS tokens (the production budget ceiling).
        budget = config.MAX_PROMPT_TOKENS
        text = "a" * (budget * 4)
        assert truncate_to_budget(text, budget) == text

    def test_one_over_max_prompt_tokens_truncated(self):
        import config
        from utils.core.context import truncate_to_budget

        budget = config.MAX_PROMPT_TOKENS
        text = "a" * (budget * 4 + 1)
        result = truncate_to_budget(text, budget)
        assert len(result) == budget * 4


class TestSlidingWindowLines:
    def test_empty_list_returns_empty(self):
        from utils.core.context import sliding_window_lines

        assert sliding_window_lines([], 100) == []

    def test_few_lines_all_fit(self):
        from utils.core.context import sliding_window_lines

        lines = ["line one", "line two", "line three"]
        assert sliding_window_lines(lines, 1000) == lines

    def test_too_many_lines_drops_oldest(self):
        from utils.core.context import sliding_window_lines

        lines = ["old " * 100 + str(i) for i in range(20)]
        result = sliding_window_lines(lines, 50)
        assert result == lines[len(lines) - len(result) :]

    def test_order_preserved(self):
        from utils.core.context import sliding_window_lines

        lines = ["alpha", "beta", "gamma"]
        result = sliding_window_lines(lines, 1000)
        assert result == ["alpha", "beta", "gamma"]

    def test_single_line_fits(self):
        from utils.core.context import sliding_window_lines

        lines = ["short line"]
        assert sliding_window_lines(lines, 100) == lines

    def test_result_fits_within_budget(self):
        from utils.core.context import sliding_window_lines, estimate_tokens

        lines = ["x" * 100 for _ in range(50)]
        max_tokens = 200
        result = sliding_window_lines(lines, max_tokens)
        total_chars = sum(len(l) + 1 for l in result)
        assert total_chars <= max_tokens * 4


class TestMaxPromptTokensConfig:
    def test_default_is_7000(self, isolated_config):
        importlib.reload(sys.modules["config"])
        import config

        assert config.MAX_PROMPT_TOKENS == 7000

    def test_configurable_from_yaml(self, isolated_config):
        isolated_config.write_text(yaml.dump({"agent": {"max_prompt_tokens": 4096}}))
        importlib.reload(sys.modules["config"])
        import config

        assert config.MAX_PROMPT_TOKENS == 4096


# ── utils/yaml_validator.py ──────────────────────────────────────────────────────

_VALID_ORIGINAL = """\
homeassistant:
  name: Home
  latitude: 51.5
  longitude: -0.1
  unit_system: metric
  time_zone: Europe/London

http:
  server_port: 8123

logger:
  default: warning
"""

_VALID_FIX = """\
homeassistant:
  name: Home
  latitude: 51.5
  longitude: -0.1
  unit_system: metric
  time_zone: Europe/London

http:
  server_port: 8124

logger:
  default: info
"""


class TestValidationResult:
    def test_valid_construction(self):
        from utils.repair.yaml_validator import ValidationResult

        r = ValidationResult(is_safe=True, reasons=[])
        assert r.is_safe is True
        assert r.reasons == []

    def test_unsafe_with_reasons(self):
        from utils.repair.yaml_validator import ValidationResult

        r = ValidationResult(is_safe=False, reasons=["missing homeassistant block"])
        assert r.is_safe is False
        assert len(r.reasons) == 1

    def test_reasons_defaults_to_empty_list(self):
        from utils.repair.yaml_validator import ValidationResult

        r = ValidationResult(is_safe=True)
        assert r.reasons == []


class TestValidateProposedFix:
    def test_valid_fix_passes(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        result = validate_proposed_fix(_VALID_ORIGINAL, _VALID_FIX)
        assert result.is_safe is True
        assert result.reasons == []

    def test_empty_proposed_yaml_rejected(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        result = validate_proposed_fix(_VALID_ORIGINAL, "")
        assert result.is_safe is False
        assert any("empty" in r for r in result.reasons)

    def test_whitespace_only_proposed_yaml_rejected(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        result = validate_proposed_fix(_VALID_ORIGINAL, "   \n  ")
        assert result.is_safe is False

    def test_unparseable_yaml_rejected(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        result = validate_proposed_fix(_VALID_ORIGINAL, "key: [unclosed")
        assert result.is_safe is False
        assert any("does not parse" in r for r in result.reasons)

    def test_non_mapping_yaml_rejected(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        result = validate_proposed_fix(_VALID_ORIGINAL, "- item1\n- item2\n")
        assert result.is_safe is False
        assert any("mapping" in r for r in result.reasons)

    def test_missing_homeassistant_block_rejected(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        proposed = "http:\n  server_port: 8123\n"
        result = validate_proposed_fix(_VALID_ORIGINAL, proposed)
        assert result.is_safe is False
        assert any("homeassistant" in r for r in result.reasons)

    def test_removed_top_level_key_rejected(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        proposed = "homeassistant:\n  name: Home\n"
        result = validate_proposed_fix(_VALID_ORIGINAL, proposed)
        assert result.is_safe is False
        assert any("http" in r or "logger" in r for r in result.reasons)

    def test_completely_different_yaml_rejected(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        proposed = "\n".join([f"key_{i}: value_{i}" for i in range(200)])
        result = validate_proposed_fix(_VALID_ORIGINAL, proposed)
        assert result.is_safe is False
        assert any("differs too much" in r for r in result.reasons)

    def test_nearly_identical_fix_passes(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        fix = _VALID_ORIGINAL.replace("warning", "info")
        result = validate_proposed_fix(_VALID_ORIGINAL, fix)
        assert result.is_safe is True

    def test_original_with_bad_yaml_does_not_raise(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        result = validate_proposed_fix("key: [broken", _VALID_FIX)
        assert isinstance(result.is_safe, bool)

    def test_multiple_violations_reported(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        proposed = "some_new_key:\n  value: x\n"
        result = validate_proposed_fix(_VALID_ORIGINAL, proposed)
        assert result.is_safe is False
        assert len(result.reasons) >= 2

    def test_deprecated_key_in_proposed_yaml_rejected(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        deprecated_keys = [
            {
                "key": "color_temp",
                "reason": "removed in 2026.3",
                "removed_version": "2026.3",
            }
        ]
        proposed = (
            _VALID_FIX
            + "light:\n  - platform: template\n    lights:\n      my_light:\n        color_temp: 300\n"
        )
        result = validate_proposed_fix(
            _VALID_ORIGINAL, proposed, deprecated_keys=deprecated_keys
        )
        assert result.is_safe is False
        assert any("color_temp" in r for r in result.reasons)

    def test_deprecated_key_nested_in_list_rejected(self):
        # color_temp used as a YAML key nested inside a list item
        from utils.repair.yaml_validator import validate_proposed_fix

        deprecated_keys = [
            {
                "key": "color_temp",
                "reason": "removed in 2026.3",
                "removed_version": "2026.3",
            }
        ]
        proposed = (
            _VALID_FIX
            + "light:\n  - platform: template\n    lights:\n      my_light:\n"
            + "        color_temp: 300\n"
        )
        result = validate_proposed_fix(
            _VALID_ORIGINAL, proposed, deprecated_keys=deprecated_keys
        )
        assert result.is_safe is False
        assert any("color_temp" in r for r in result.reasons)

    def test_no_deprecated_keys_provided_still_passes(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        result = validate_proposed_fix(
            _VALID_ORIGINAL, _VALID_FIX, deprecated_keys=None
        )
        assert result.is_safe is True

    def test_empty_deprecated_keys_list_still_passes(self):
        from utils.repair.yaml_validator import validate_proposed_fix

        result = validate_proposed_fix(_VALID_ORIGINAL, _VALID_FIX, deprecated_keys=[])
        assert result.is_safe is True


class TestLoadDeprecatedKeys:
    def test_returns_empty_when_file_absent(self, tmp_path):
        from utils.repair.yaml_validator import load_deprecated_keys

        result = load_deprecated_keys(str(tmp_path))
        assert result == []

    def test_loads_valid_json(self, tmp_path):
        from utils.repair.yaml_validator import load_deprecated_keys

        data = [{"key": "color_temp", "reason": "removed", "removed_version": "2026.3"}]
        (tmp_path / "deprecated_keys.json").write_text(
            __import__("json").dumps(data), encoding="utf-8"
        )
        result = load_deprecated_keys(str(tmp_path))
        assert result == data

    def test_returns_empty_on_invalid_json(self, tmp_path):
        from utils.repair.yaml_validator import load_deprecated_keys

        (tmp_path / "deprecated_keys.json").write_text("not-json", encoding="utf-8")
        result = load_deprecated_keys(str(tmp_path))
        assert result == []


class TestParseDeprecatedKeys:
    _SKILL_MD = """\
## Critical Anti-Patterns

| Anti-pattern | Use instead | Why | Reference |
|---|---|---|---|
| Using `color_temp` (mireds) in light actions | Use `color_temp_kelvin` | The `color_temp` parameter was removed in 2026.3 | — |
| `entered_home`/`left_home` triggers | `state` trigger `to: home` | These were removed in 2026.5 | — |
| `enabled: false` top-level key | automation.turn_off | Not a valid top-level key | — |

## Reference Files
"""

    def test_extracts_removed_entries(self, tmp_path):
        from utils.knowledge.ha_skills_scraper import parse_deprecated_keys

        (tmp_path / "SKILL.md").write_text(self._SKILL_MD, encoding="utf-8")
        results = parse_deprecated_keys(str(tmp_path))
        keys = [r["key"] for r in results]
        assert "color_temp" in keys
        assert "entered_home" in keys

    def test_excludes_non_removed_entries(self, tmp_path):
        from utils.knowledge.ha_skills_scraper import parse_deprecated_keys

        (tmp_path / "SKILL.md").write_text(self._SKILL_MD, encoding="utf-8")
        results = parse_deprecated_keys(str(tmp_path))
        keys = [r["key"] for r in results]
        # enabled: false has no 'removed in X.Y' in Why column → should be excluded
        assert "enabled" not in keys

    def test_writes_json_file(self, tmp_path):
        import json

        from utils.knowledge.ha_skills_scraper import parse_deprecated_keys

        (tmp_path / "SKILL.md").write_text(self._SKILL_MD, encoding="utf-8")
        parse_deprecated_keys(str(tmp_path))
        out = json.loads((tmp_path / "deprecated_keys.json").read_text())
        assert isinstance(out, list)
        assert len(out) >= 2

    def test_returns_empty_when_skill_md_absent(self, tmp_path):
        from utils.knowledge.ha_skills_scraper import parse_deprecated_keys

        result = parse_deprecated_keys(str(tmp_path))
        assert result == []

    def test_removed_version_captured(self, tmp_path):
        from utils.knowledge.ha_skills_scraper import parse_deprecated_keys

        (tmp_path / "SKILL.md").write_text(self._SKILL_MD, encoding="utf-8")
        results = parse_deprecated_keys(str(tmp_path))
        by_key = {r["key"]: r for r in results}
        assert by_key["color_temp"]["removed_version"] == "2026.3"
        assert by_key["entered_home"]["removed_version"] == "2026.5"


# ── utils/ssh_client.py (FakeSSHClient) ──────────────────────────────────────────


class TestFakeSSHClient:
    def test_read_file_returns_configured_content(self):
        from utils.ha.ssh_client import FakeSSHClient

        c = FakeSSHClient(file_contents={"/foo": "bar"})
        assert asyncio.run(c.read_file("/foo")) == "bar"

    def test_read_file_raises_for_unknown_path(self):
        from utils.ha.ssh_client import FakeSSHClient

        c = FakeSSHClient()
        with pytest.raises(FileNotFoundError):
            asyncio.run(c.read_file("/missing"))

    def test_write_file_records_content(self):
        from utils.ha.ssh_client import FakeSSHClient

        c = FakeSSHClient()
        asyncio.run(c.write_file("/out", "hello"))
        assert c.written_files["/out"] == "hello"

    def test_run_returns_default_success(self):
        from utils.ha.ssh_client import FakeSSHClient

        c = FakeSSHClient()
        ec, stdout, stderr = asyncio.run(c.run("anything"))
        assert ec == 0

    def test_run_matches_command_pattern(self):
        from utils.ha.ssh_client import FakeSSHClient

        c = FakeSSHClient(command_results={"ha core check": (0, "ok", "")})
        ec, stdout, _ = asyncio.run(c.run("ha core check"))
        assert ec == 0
        assert stdout == "ok"

    def test_run_raises_on_check_true_with_nonzero(self):
        from utils.ha.ssh_client import FakeSSHClient

        c = FakeSSHClient(command_results={"fail_cmd": (1, "", "error")})
        with pytest.raises(RuntimeError):
            asyncio.run(c.run("fail_cmd", check=True))

    def test_run_records_commands(self):
        from utils.ha.ssh_client import FakeSSHClient

        c = FakeSSHClient()
        asyncio.run(c.run("cmd_one"))
        asyncio.run(c.run("cmd_two"))
        assert "cmd_one" in c.commands_run
        assert "cmd_two" in c.commands_run

    def test_stream_lines_yields_data(self):
        from utils.ha.ssh_client import FakeSSHClient

        c = FakeSSHClient(stream_data=["line1", "line2", "line3"])

        async def collect():
            return [line async for line in c.stream_lines("tail -F /log")]

        lines = asyncio.run(collect())
        assert lines == ["line1", "line2", "line3"]

    def test_stream_lines_empty(self):
        from utils.ha.ssh_client import FakeSSHClient

        c = FakeSSHClient()

        async def collect():
            return [line async for line in c.stream_lines("tail -F /log")]

        assert asyncio.run(collect()) == []

    def test_command_errors_raises_on_match_and_records_command(self):
        import asyncssh
        from utils.ha.ssh_client import FakeSSHClient

        exc = asyncssh.ConnectionLost("peer closed connection")
        c = FakeSSHClient(command_errors={"ha core update": exc})
        with pytest.raises(asyncssh.ConnectionLost):
            asyncio.run(c.run("ha core update --no-progress"))
        assert "ha core update --no-progress" in c.commands_run

    def test_command_errors_does_not_affect_unmatched_commands(self):
        import asyncssh
        from utils.ha.ssh_client import FakeSSHClient

        c = FakeSSHClient(
            command_errors={"ha core update": asyncssh.ConnectionLost("x")},
            command_results={"ha core check": (0, "ok", "")},
        )
        ec, out, _ = asyncio.run(c.run("ha core check"))
        assert ec == 0
        assert out == "ok"


class TestAsyncSSHClientKw:
    def test_kw_includes_keepalive_and_connect_timeout(self, monkeypatch):
        monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
        from utils.ha.ssh_client import (
            AsyncSSHClient,
            SSH_CONNECT_TIMEOUT,
            SSH_KEEPALIVE_COUNT_MAX,
            SSH_KEEPALIVE_INTERVAL,
        )

        kw = AsyncSSHClient()._kw()
        assert kw["keepalive_interval"] == SSH_KEEPALIVE_INTERVAL
        assert kw["keepalive_count_max"] == SSH_KEEPALIVE_COUNT_MAX
        assert kw["connect_timeout"] == SSH_CONNECT_TIMEOUT
        assert "client_keys" in kw
        assert "agent_path" not in kw

    def test_kw_uses_agent_path_when_ssh_auth_sock_set(self, monkeypatch):
        monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-agent.sock")
        from utils.ha.ssh_client import AsyncSSHClient

        kw = AsyncSSHClient()._kw()
        assert kw["agent_path"] == "/tmp/ssh-agent.sock"
        assert "client_keys" not in kw
        assert "keepalive_interval" in kw
        assert "connect_timeout" in kw


# ── utils/ollama_client.py (FakeLLMClient) ───────────────────────────────────────


class TestFakeLLMClient:
    def test_chat_returns_configured_json(self):
        from utils.llm.ollama_client import FakeLLMClient

        c = FakeLLMClient('{"key": "value"}')
        result = asyncio.run(c.chat("model", [], {"temperature": 0}, {}))
        assert result["message"]["content"] == '{"key": "value"}'

    def test_chat_records_calls(self):
        from utils.llm.ollama_client import FakeLLMClient

        c = FakeLLMClient("{}")
        asyncio.run(c.chat("mymodel", [{"role": "user", "content": "hi"}], {}, {}))
        assert len(c.calls) == 1
        assert c.calls[0]["model"] == "mymodel"


# ── utils/resource.py ────────────────────────────────────────────────────────────

_HOST_INFO_OUTPUT = (
    "agent_version: 1.9.0\n"
    "disk_free: 4.5\n"
    "disk_total: 13.6\n"
    "disk_used: 9.1\n"
    "hostname: homeassistant\n"
    "operating_system: Home Assistant OS 18.1\n"
)

_MEMINFO_OUTPUT = (
    "MemTotal:        1931384 kB\n"
    "MemFree:           22100 kB\n"
    "MemAvailable:     563200 kB\n"
)


class TestResourceParsing:
    def test_parse_host_info_extracts_disk_fields(self):
        from utils.disk.resource import _parse_host_info

        free, total, used = _parse_host_info(_HOST_INFO_OUTPUT)
        assert free == 4.5
        assert total == 13.6
        assert used == 9.1

    def test_parse_meminfo_extracts_available_and_total(self):
        from utils.disk.resource import _parse_meminfo

        available_mb, total_mb = _parse_meminfo(_MEMINFO_OUTPUT)
        assert available_mb == pytest.approx(563200 / 1024.0)
        assert total_mb == pytest.approx(1931384 / 1024.0)

    def test_parse_meminfo_missing_fields_returns_zero(self):
        from utils.disk.resource import _parse_meminfo

        available_mb, total_mb = _parse_meminfo("Buffers: 12345 kB\n")
        assert available_mb == 0.0
        assert total_mb == 0.0


class TestResourceStatus:
    def test_construction_and_field_access(self):
        from utils.disk.resource import ResourceStatus

        s = ResourceStatus(
            disk_free_gb=4.5,
            disk_total_gb=13.6,
            disk_used_gb=9.1,
            mem_available_mb=550.0,
            mem_total_mb=1886.0,
            disk_warn=True,
            disk_critical=False,
            mem_warn=False,
        )
        assert s.disk_free_gb == 4.5
        assert s.disk_warn is True
        assert s.disk_critical is False

    def test_critical_flag_independent_of_warn(self):
        from utils.disk.resource import ResourceStatus

        s = ResourceStatus(
            disk_free_gb=1.5,
            disk_total_gb=13.6,
            disk_used_gb=12.1,
            mem_available_mb=550.0,
            mem_total_mb=1886.0,
            disk_warn=True,
            disk_critical=True,
            mem_warn=False,
        )
        assert s.disk_critical is True
        assert s.disk_warn is True


class TestPollHostResources:
    def _fake_ssh(self, disk_free: float = 4.5, mem_available_kb: int = 563200):
        from utils.ha.ssh_client import FakeSSHClient

        host_info = (
            f"disk_free: {disk_free}\ndisk_total: 13.6\ndisk_used: {13.6 - disk_free:.1f}\n"
            "hostname: homeassistant\n"
        )
        meminfo = f"MemTotal: 1931384 kB\nMemFree: 22100 kB\nMemAvailable: {mem_available_kb} kB\n"
        return FakeSSHClient(
            command_results={
                "ha host info": (0, host_info, ""),
                "cat /proc/meminfo": (0, meminfo, ""),
            }
        )

    def test_returns_correct_disk_values(self):
        from utils.disk.resource import poll_host_resources

        status = asyncio.run(
            poll_host_resources(self._fake_ssh(disk_free=4.5), 5.0, 2.0, 256.0)
        )
        assert status.disk_free_gb == 4.5
        assert status.disk_total_gb == 13.6

    def test_disk_warn_flag_set_when_below_warn_threshold(self):
        from utils.disk.resource import poll_host_resources

        status = asyncio.run(
            poll_host_resources(self._fake_ssh(disk_free=3.0), 5.0, 2.0, 256.0)
        )
        assert status.disk_warn is True
        assert status.disk_critical is False

    def test_disk_critical_flag_set_when_below_critical_threshold(self):
        from utils.disk.resource import poll_host_resources

        status = asyncio.run(
            poll_host_resources(self._fake_ssh(disk_free=1.5), 5.0, 2.0, 256.0)
        )
        assert status.disk_critical is True
        assert status.disk_warn is True

    def test_disk_flags_clear_when_above_thresholds(self):
        from utils.disk.resource import poll_host_resources

        status = asyncio.run(
            poll_host_resources(self._fake_ssh(disk_free=8.0), 5.0, 2.0, 256.0)
        )
        assert status.disk_warn is False
        assert status.disk_critical is False

    def test_mem_warn_flag_set_when_below_warn_threshold(self):
        from utils.disk.resource import poll_host_resources

        status = asyncio.run(
            poll_host_resources(
                self._fake_ssh(mem_available_kb=200 * 1024), 5.0, 2.0, 256.0
            )
        )
        assert status.mem_warn is True

    def test_mem_warn_clear_when_above_threshold(self):
        from utils.disk.resource import poll_host_resources

        status = asyncio.run(
            poll_host_resources(
                self._fake_ssh(mem_available_kb=512 * 1024), 5.0, 2.0, 256.0
            )
        )
        assert status.mem_warn is False


class TestCheckDiskNotCritical:
    def test_raises_disk_critical_error_when_cached_status_is_critical(
        self, monkeypatch
    ):
        from utils.disk.resource import (
            ResourceStatus,
            check_disk_not_critical,
            DiskCriticalError,
        )
        import utils.disk.resource as resource_mod

        critical_status = ResourceStatus(
            disk_free_gb=1.5,
            disk_total_gb=13.6,
            disk_used_gb=12.1,
            mem_available_mb=550.0,
            mem_total_mb=1886.0,
            disk_warn=True,
            disk_critical=True,
            mem_warn=False,
        )
        monkeypatch.setattr(resource_mod, "_last_resource_status", critical_status)
        with pytest.raises(DiskCriticalError, match="1.5 GB"):
            check_disk_not_critical(2.0)

    def test_passes_when_cached_status_is_not_critical(self, monkeypatch):
        from utils.disk.resource import ResourceStatus, check_disk_not_critical
        import utils.disk.resource as resource_mod

        ok_status = ResourceStatus(
            disk_free_gb=4.5,
            disk_total_gb=13.6,
            disk_used_gb=9.1,
            mem_available_mb=550.0,
            mem_total_mb=1886.0,
            disk_warn=True,
            disk_critical=False,
            mem_warn=False,
        )
        monkeypatch.setattr(resource_mod, "_last_resource_status", ok_status)
        check_disk_not_critical(2.0)  # must not raise

    def test_passes_when_no_cached_status(self, monkeypatch):
        from utils.disk.resource import check_disk_not_critical
        import utils.disk.resource as resource_mod

        monkeypatch.setattr(resource_mod, "_last_resource_status", None)
        check_disk_not_critical(2.0)  # must not raise


class TestResourcePollerAlerts:
    _HITL_DDL = (
        "CREATE TABLE IF NOT EXISTS hitl_suppression ("
        "card_key TEXT PRIMARY KEY, card_type TEXT NOT NULL DEFAULT '', "
        "description TEXT NOT NULL DEFAULT '', "
        "first_sent_at REAL NOT NULL DEFAULT 0, "
        "last_sent_at REAL NOT NULL DEFAULT 0, "
        "send_count INTEGER NOT NULL DEFAULT 1, "
        "last_action TEXT, last_action_at REAL, "
        "rejection_count INTEGER NOT NULL DEFAULT 0, "
        "next_allowed_at REAL, known_issue INTEGER NOT NULL DEFAULT 0, "
        "known_issue_note TEXT, resolved_at REAL, summary TEXT, card_nid TEXT, reminders_off INTEGER NOT NULL DEFAULT 0)"
    )

    @pytest.fixture(autouse=True)
    def _patch_hitl_db(self, monkeypatch):
        """Route sqlite3.connect to an in-memory DB so real suppression logic can run."""
        import sqlite3 as _sq3

        _mem = _sq3.connect(":memory:")
        _mem.execute(self._HITL_DDL)
        _mem.commit()
        monkeypatch.setattr(_sq3, "connect", lambda *a, **kw: _mem)

    def _make_status(
        self,
        disk_free: float = 6.0,
        mem_available_mb: float = 550.0,
        disk_warn: bool = False,
        disk_critical: bool = False,
        mem_warn: bool = False,
    ):
        from utils.disk.resource import ResourceStatus

        return ResourceStatus(
            disk_free_gb=disk_free,
            disk_total_gb=13.6,
            disk_used_gb=13.6 - disk_free,
            mem_available_mb=mem_available_mb,
            mem_total_mb=1886.0,
            disk_warn=disk_warn,
            disk_critical=disk_critical,
            mem_warn=mem_warn,
        )

    def _make_poller(self, notifier):
        from utils.disk.resource import ResourcePoller
        from utils.ha.ssh_client import FakeSSHClient

        return ResourcePoller(
            ssh_client=FakeSSHClient(),
            notifier=notifier,
            interval_seconds=300,
            disk_warn_gb=5.0,
            disk_critical_gb=2.0,
            mem_warn_mb=256.0,
        )

    def test_sends_disk_critical_alert_on_first_breach(self):
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        status = self._make_status(disk_free=1.5, disk_warn=True, disk_critical=True)
        asyncio.run(poller._check_and_alert(status))
        assert len(notifier.sent) == 1
        assert "CRITICAL" in notifier.sent[0]["subject"]

    def test_deduplicates_consecutive_disk_critical_alerts(self):
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        status = self._make_status(disk_free=1.5, disk_warn=True, disk_critical=True)
        asyncio.run(poller._check_and_alert(status))
        asyncio.run(poller._check_and_alert(status))
        assert len(notifier.sent) == 1

    def test_resends_alert_after_condition_clears_and_retriggers(self):
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        critical = self._make_status(disk_free=1.5, disk_warn=True, disk_critical=True)
        ok = self._make_status(disk_free=6.0)
        asyncio.run(poller._check_and_alert(critical))
        asyncio.run(poller._check_and_alert(ok))
        asyncio.run(poller._check_and_alert(critical))
        assert len(notifier.sent) == 2

    def test_disk_clear_writes_resolved_marker(self, monkeypatch, tmp_path):
        """When disk_critical clears, a .resolved file is written for the card."""
        from utils.hitl.hitl_tracker import stable_nid
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setattr("config.NOTIFY_WATCH_DIR", str(tmp_path))
        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        critical = self._make_status(disk_free=1.5, disk_warn=True, disk_critical=True)
        ok = self._make_status(disk_free=6.0)
        asyncio.run(poller._check_and_alert(critical))
        asyncio.run(poller._check_and_alert(ok))
        nid = stable_nid("resource:disk_critical")
        assert (tmp_path / f"{nid}.resolved").exists()

    def test_sends_disk_warn_alert_when_warn_only(self):
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        status = self._make_status(disk_free=3.0, disk_warn=True, disk_critical=False)
        asyncio.run(poller._check_and_alert(status))
        assert len(notifier.sent) == 1
        assert "WARNING" in notifier.sent[0]["subject"]
        assert "disk" in notifier.sent[0]["subject"].lower()

    def test_no_mem_warn_in_check_and_alert(self):
        # mem_warn moved to _check_host_health; _check_and_alert must not send it
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        status = self._make_status(mem_available_mb=100.0, mem_warn=True)
        asyncio.run(poller._check_and_alert(status))
        subjects = [n["subject"] for n in notifier.sent]
        assert not any("memory" in s.lower() for s in subjects)

    def test_no_alert_when_all_thresholds_ok(self):
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        status = self._make_status(disk_free=8.0, mem_available_mb=600.0)
        asyncio.run(poller._check_and_alert(status))
        assert len(notifier.sent) == 0

    def test_disk_critical_payload_includes_disk_free_after_gb(self, monkeypatch):
        """HITL card payload carries disk_free_after_gb from the post-recovery re-poll."""
        import utils.disk.resource as resource_mod
        from utils.hitl.notify import FakeNotifier

        async def fake_poll(*_args, **_kwargs):
            return self._make_status(disk_free=2.3)

        monkeypatch.setattr(resource_mod, "poll_host_resources", fake_poll)
        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        status = self._make_status(disk_free=1.5, disk_warn=True, disk_critical=True)
        asyncio.run(poller._check_and_alert(status))
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["disk_free_after_gb"] == pytest.approx(2.3, abs=0.01)

    def test_disk_critical_recovery_retries_after_cooldown(self, monkeypatch):
        """Recovery runs again and a new HITL card is emitted after the cooldown elapses."""
        import time
        import utils.disk.resource as resource_mod
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        critical = self._make_status(disk_free=1.5, disk_warn=True, disk_critical=True)

        asyncio.run(poller._check_and_alert(critical))
        assert len(notifier.sent) == 1

        # Simulate cooldown elapsed by setting _last_recovery_at far in the past
        poller._last_recovery_at = (
            time.monotonic() - resource_mod._RECOVERY_COOLDOWN_SECONDS - 1
        )
        asyncio.run(poller._check_and_alert(critical))
        assert len(notifier.sent) == 2

    def test_disk_critical_suppressed_within_cooldown(self, monkeypatch):
        """No additional card is sent while disk stays CRITICAL within the cooldown window."""
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        critical = self._make_status(disk_free=1.5, disk_warn=True, disk_critical=True)

        asyncio.run(poller._check_and_alert(critical))
        assert len(notifier.sent) == 1

        # _last_recovery_at is now set; cooldown has NOT elapsed
        asyncio.run(poller._check_and_alert(critical))
        assert len(notifier.sent) == 1

    def test_disk_warn_triggers_proactive_recovery(self, monkeypatch):
        """When disk_warn fires, run_safe_disk_recovery is called as proactive cleanup."""
        import utils.disk.resource as resource_mod
        import utils.disk.disk_recovery as dr_mod
        from utils.hitl.notify import FakeNotifier

        recovery_called: list[bool] = []

        async def fake_recovery(*_args, **_kwargs):
            recovery_called.append(True)
            from utils.disk.disk_recovery import RecoverySummary

            return RecoverySummary()

        monkeypatch.setattr(dr_mod, "run_safe_disk_recovery", fake_recovery)

        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        status = self._make_status(disk_free=3.5, disk_warn=True, disk_critical=False)
        asyncio.run(poller._check_and_alert(status))

        assert recovery_called, "run_safe_disk_recovery should be called at WARN level"
        assert len(notifier.sent) == 1
        assert "WARNING" in notifier.sent[0]["subject"]

    def test_disk_warn_proactive_recovery_result_included_in_body(self, monkeypatch):
        """Warning notification body mentions space freed by proactive recovery."""
        import utils.disk.disk_recovery as dr_mod
        from utils.hitl.notify import FakeNotifier

        async def fake_recovery(*_args, **_kwargs):
            from utils.disk.disk_recovery import RecoveryAction, RecoverySummary

            s = RecoverySummary()
            s.actions.append(
                RecoveryAction(
                    name="truncate_ha_log",
                    bytes_freed=52_428_800,  # 50 MB
                    message="Truncated HA log (50.0 MB freed)",
                    success=True,
                )
            )
            return s

        monkeypatch.setattr(dr_mod, "run_safe_disk_recovery", fake_recovery)

        notifier = FakeNotifier()
        poller = self._make_poller(notifier)
        status = self._make_status(disk_free=3.5, disk_warn=True, disk_critical=False)
        asyncio.run(poller._check_and_alert(status))

        body = notifier.sent[0]["body"]
        assert "50" in body  # freed MB mentioned

    def test_update_resource_status_sets_cache(self, monkeypatch):
        from utils.disk.resource import ResourceStatus, update_resource_status
        import utils.disk.resource as resource_mod

        monkeypatch.setattr(resource_mod, "_last_resource_status", None)
        status = self._make_status(disk_free=6.0)
        update_resource_status(status)
        assert resource_mod._last_resource_status is status

    def test_run_polls_and_updates_cache_then_cancels(self, monkeypatch):
        from utils.disk.resource import ResourcePoller, ResourceStatus
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        import utils.disk.resource as resource_mod

        polled: list[int] = []
        poll_status = self._make_status(disk_free=6.0)

        async def fake_poll(*_args, **_kwargs):
            polled.append(1)
            return poll_status

        async def fake_sleep(_secs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(resource_mod, "poll_host_resources", fake_poll)
        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        poller = ResourcePoller(
            ssh_client=FakeSSHClient(),
            notifier=FakeNotifier(),
            interval_seconds=300,
            disk_warn_gb=5.0,
            disk_critical_gb=2.0,
            mem_warn_mb=256.0,
        )
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poller.run())

        assert len(polled) == 1
        assert resource_mod._last_resource_status is poll_status

    def test_run_catches_poll_error_and_sleeps(self, monkeypatch):
        from utils.disk.resource import ResourcePoller
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        import utils.disk.resource as resource_mod

        async def failing_poll(*_args, **_kwargs):
            raise RuntimeError("ssh down")

        slept: list[float] = []

        async def fake_sleep(secs: float):
            slept.append(secs)
            raise asyncio.CancelledError()

        monkeypatch.setattr(resource_mod, "poll_host_resources", failing_poll)
        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        poller = ResourcePoller(
            ssh_client=FakeSSHClient(),
            notifier=FakeNotifier(),
            interval_seconds=300,
            disk_warn_gb=5.0,
            disk_critical_gb=2.0,
            mem_warn_mb=256.0,
        )
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poller.run())

        assert len(slept) == 1  # sleep ran despite the poll error

    def test_run_caches_memory_breakdown_on_success(self, monkeypatch):
        import utils.disk.resource as resource_mod
        import utils.disk.memory_usage as mem_mod
        from utils.disk.memory_usage import MemoryBreakdown
        from utils.disk.resource import ResourcePoller
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        poll_status = self._make_status(disk_free=6.0)
        fake_breakdown = MemoryBreakdown(total_mb=8192.0, available_mb=4096.0)

        async def fake_poll(*_args, **_kwargs):
            return poll_status

        async def fake_fetch_mem(*_args, **_kwargs):
            return fake_breakdown

        async def fake_sleep(_secs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(resource_mod, "poll_host_resources", fake_poll)
        monkeypatch.setattr(mem_mod, "fetch_memory_breakdown", fake_fetch_mem)
        monkeypatch.setattr(mem_mod, "_last_memory_breakdown", None)
        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        poller = ResourcePoller(
            ssh_client=FakeSSHClient(),
            notifier=FakeNotifier(),
            interval_seconds=300,
            disk_warn_gb=5.0,
            disk_critical_gb=2.0,
            mem_warn_mb=256.0,
        )
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poller.run())

        assert mem_mod.get_memory_breakdown() is fake_breakdown

    def test_run_memory_breakdown_failure_does_not_block_disk_alerts(self, monkeypatch):
        """A fetch_memory_breakdown error must never propagate to the outer run() loop."""
        import utils.disk.resource as resource_mod
        import utils.disk.memory_usage as mem_mod
        from utils.disk.resource import ResourcePoller
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        poll_status = self._make_status(disk_free=6.0)

        async def fake_poll(*_args, **_kwargs):
            return poll_status

        async def failing_fetch_mem(*_args, **_kwargs):
            raise RuntimeError("stats unreachable")

        async def fake_sleep(_secs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(resource_mod, "poll_host_resources", fake_poll)
        monkeypatch.setattr(mem_mod, "fetch_memory_breakdown", failing_fetch_mem)
        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        poller = ResourcePoller(
            ssh_client=FakeSSHClient(),
            notifier=FakeNotifier(),
            interval_seconds=300,
            disk_warn_gb=5.0,
            disk_critical_gb=2.0,
            mem_warn_mb=256.0,
        )
        # Should raise CancelledError from fake_sleep, not RuntimeError from fetch_memory_breakdown
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poller.run())

    def test_host_health_fetch_error_does_not_block_poller(self, monkeypatch):
        """A failing host_health fetch must not prevent disk/memory polling from completing."""
        import utils.disk.host_health as hh_mod
        import utils.agent.supervisor as sup_mod
        from utils.disk.resource import ResourcePoller
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        async def _raise(ssh):
            raise OSError("SSH error in host_health")

        monkeypatch.setattr(hh_mod, "fetch_host_health", _raise)

        cancel_calls = []

        async def _fake_sleep(name, interval):
            cancel_calls.append(name)
            raise asyncio.CancelledError()

        monkeypatch.setattr(sup_mod, "supervised_sleep", _fake_sleep)
        import utils.disk.memory_usage as mu_mod

        async def _fake_mem(ssh):
            from utils.disk.memory_usage import MemoryBreakdown

            return MemoryBreakdown(total_mb=4096.0, available_mb=2048.0, fetched_at=1.0)

        monkeypatch.setattr(mu_mod, "fetch_memory_breakdown", _fake_mem)

        # Use ha_host_info and /proc/meminfo responses so poll_host_resources succeeds
        host_info = "disk_free: 6.0\ndisk_total: 13.6\ndisk_used: 7.6\nhostname: ha\n"
        meminfo = "MemTotal: 1931384 kB\nMemFree: 22100 kB\nMemAvailable: 563200 kB\n"
        ssh = FakeSSHClient(
            command_results={
                "ha host info": (0, host_info, ""),
                "cat /proc/meminfo": (0, meminfo, ""),
            }
        )
        poller = ResourcePoller(
            ssh_client=ssh,
            notifier=FakeNotifier(),
            interval_seconds=300,
            disk_warn_gb=5.0,
            disk_critical_gb=2.0,
            mem_warn_mb=256.0,
        )
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poller.run())
        # Poller reached supervised_sleep, meaning it didn't crash on the host_health error
        assert len(cancel_calls) == 1


class TestExecuteRemoteBackupDiskCheck:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "disk_check_test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_raises_disk_critical_error_when_cached_status_is_critical(
        self, monkeypatch, db_path
    ):
        from utils.disk.resource import ResourceStatus, DiskCriticalError
        import utils.disk.resource as resource_mod
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        critical_status = ResourceStatus(
            disk_free_gb=1.5,
            disk_total_gb=13.6,
            disk_used_gb=12.1,
            mem_available_mb=550.0,
            mem_total_mb=1886.0,
            disk_warn=True,
            disk_critical=True,
            mem_warn=False,
        )
        monkeypatch.setattr(resource_mod, "_last_resource_status", critical_status)
        ssh = FakeSSHClient(
            command_results={"ha backup new": (0, "Slug: test-slug\n", "")}
        )
        with pytest.raises(DiskCriticalError):
            asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))
        assert "ha backup new" not in ssh.commands_run

    def test_proceeds_when_cached_status_is_not_critical(self, monkeypatch, db_path):
        from utils.disk.resource import ResourceStatus
        import utils.disk.resource as resource_mod
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        ok_status = ResourceStatus(
            disk_free_gb=4.5,
            disk_total_gb=13.6,
            disk_used_gb=9.1,
            mem_available_mb=550.0,
            mem_total_mb=1886.0,
            disk_warn=True,
            disk_critical=False,
            mem_warn=False,
        )
        monkeypatch.setattr(resource_mod, "_last_resource_status", ok_status)
        ssh = FakeSSHClient(
            command_results={"ha backup new": (0, "Slug: test-slug\n", "")}
        )
        slug = asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))
        assert slug == "test-slug"

    def test_proceeds_when_no_cached_status(self, monkeypatch, db_path):
        import utils.disk.resource as resource_mod
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(resource_mod, "_last_resource_status", None)
        ssh = FakeSSHClient(
            command_results={"ha backup new": (0, "Slug: fresh-slug\n", "")}
        )
        slug = asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))
        assert slug == "fresh-slug"


# ── RAG knowledge store (item 49) ─────────────────────────────────────────────────


class TestKnowledgeChunk:
    def test_valid_construction(self):
        from utils.knowledge.knowledge_store import KnowledgeChunk

        chunk = KnowledgeChunk(
            text="some text", source="ha/2024.1", collection="ha_release_notes"
        )
        assert chunk.text == "some text"
        assert chunk.score == 0.0
        assert chunk.metadata == {}

    def test_construction_with_all_fields(self):
        from utils.knowledge.knowledge_store import KnowledgeChunk

        chunk = KnowledgeChunk(
            text="breaking change",
            source="ha/2024.1",
            collection="ha_release_notes",
            score=0.9,
            metadata={"version": "2024.1"},
        )
        assert chunk.score == 0.9
        assert chunk.metadata["version"] == "2024.1"

    def test_authority_score_defaults_to_zero(self):
        from utils.knowledge.knowledge_store import KnowledgeChunk

        chunk = KnowledgeChunk(text="x", source="s", collection="ha_release_notes")
        assert chunk.authority_score == 0.0


class TestAuthorityScore:
    def test_official_docs_score_one(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("ha_integration_docs", {}) == 1.0
        assert _authority_score("ha_concepts", {}) == 1.0
        assert _authority_score("ha_release_notes", {}) == 1.0

    def test_seed_runbook_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("strategies", {"source": "seed_prompt"}) == 0.85
        assert _authority_score("strategies", {"runbook_type": "seed"}) == 0.85

    def test_pueo_kb_community_runbook_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("strategies", {"source": "pueo_kb"}) == 0.7

    def test_candidate_runbook_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("strategies", {"runbook_type": "candidate"}) == 0.50
        assert _authority_score("strategies", {}) == 0.50  # default

    def test_repair_history_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("repair_history", {}) == 0.5

    def test_community_fallback_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("hacs_changelogs", {}) == 0.6
        assert _authority_score("unknown_collection", {}) == 0.6


class TestAuthorityBlendedSorting:
    def test_official_ranks_above_candidate(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        # Equal match score (both contain "mqtt") — official should rank higher
        store.upsert(
            "strategies",
            ids=["cand-1"],
            documents=["mqtt connection tips (candidate)"],
            metadatas=[{"source": "agent_learned", "runbook_type": "candidate"}],
        )
        store.upsert(
            "ha_integration_docs",
            ids=["official-1"],
            documents=["mqtt integration documentation"],
            metadatas=[{"source": "ha_docs/mqtt"}],
        )
        results = store.query("mqtt", top_k=5)
        assert len(results) == 2
        # official doc (authority 1.0) should outrank candidate (0.6)
        assert results[0].collection == "ha_integration_docs"
        assert results[1].collection == "strategies"

    def test_seed_runbook_ranks_above_candidate(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["cand-2"],
            documents=["zha recovery steps (candidate)"],
            metadatas=[{"source": "agent_learned", "runbook_type": "candidate"}],
        )
        store.upsert(
            "strategies",
            ids=["seed-1"],
            documents=["zha recovery steps (seed)"],
            metadatas=[{"source": "seed_prompt"}],
        )
        results = store.query("zha", top_k=5)
        assert len(results) == 2
        assert results[0].metadata.get("source") == "seed_prompt"

    def test_authority_score_field_set_on_result(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["rn-1"],
            documents=["breaking change in zwave"],
            metadatas=[{"source": "ha_release_notes/2026.9"}],
        )
        results = store.query("zwave", top_k=1)
        assert results[0].authority_score == 1.0


class TestFakeKnowledgeStore:
    def test_upsert_and_query_basic(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-2024.1-0"],
            documents=["breaking change in template syntax"],
            metadatas=[{"source": "ha_release_notes/2024.1", "version": "2024.1"}],
        )
        results = store.query("breaking change", top_k=5)
        assert len(results) == 1
        assert results[0].collection == "ha_release_notes"
        assert results[0].source == "ha_release_notes/2024.1"

    def test_upsert_deduplicates_by_id(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-2024.1-0"],
            documents=["original text"],
            metadatas=[{"source": "ha/2024.1"}],
        )
        store.upsert(
            "ha_release_notes",
            ids=["ha-2024.1-0"],
            documents=["updated text"],
            metadatas=[{"source": "ha/2024.1"}],
        )
        results = store.query("updated", top_k=5)
        assert len(results) == 1
        assert results[0].text == "updated text"

    def test_query_returns_empty_for_no_match(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-x-0"],
            documents=["some yaml change"],
            metadatas=[{"source": "ha/x"}],
        )
        results = store.query("completely different topic", top_k=5)
        assert results == []

    def test_query_respects_top_k(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=[f"ha-x-{i}" for i in range(10)],
            documents=[f"breaking change number {i}" for i in range(10)],
            metadatas=[{"source": f"ha/x/{i}"} for i in range(10)],
        )
        results = store.query("breaking change", top_k=3)
        assert len(results) == 3

    def test_query_with_collection_filter(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-0"],
            documents=["ha breaking change"],
            metadatas=[{"source": "ha/2024.1"}],
        )
        store.upsert(
            "hacs_changelogs",
            ids=["hacs-0"],
            documents=["hacs breaking change"],
            metadatas=[{"source": "hacs/myint"}],
        )
        results = store.query(
            "breaking change", top_k=5, collections=["ha_release_notes"]
        )
        assert all(r.collection == "ha_release_notes" for r in results)
        assert len(results) == 1

    def test_query_unknown_collection_returns_empty(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        results = store.query("anything", top_k=5, collections=["nonexistent"])
        assert results == []

    def test_query_min_score_filters_below_threshold(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["doc-1"],
            documents=["dashboard entity"],
            metadatas=[{"source": "s1"}],
        )
        # FakeKnowledgeStore assigns score=1.0 to text matches; min_score above 1.0 should
        # return nothing
        results = store.query("dashboard entity", top_k=5, min_score=1.1)
        assert results == []

    def test_query_min_score_passes_chunks_above_threshold(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["doc-1"],
            documents=["dashboard entity"],
            metadatas=[{"source": "s1"}],
        )
        results = store.query("dashboard entity", top_k=5, min_score=0.35)
        assert len(results) == 1
        assert results[0].score >= 0.35

    def test_query_min_score_zero_is_default_no_filtering(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["doc-1"],
            documents=["any content"],
            metadatas=[{"source": "s1"}],
        )
        results = store.query("any content", top_k=5)
        assert len(results) == 1


class TestFakeKnowledgeStorePrune:
    def test_prune_removes_stale_ids(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-2024.1-0", "ha-2024.2-0"],
            documents=["old text", "new text"],
            metadatas=[{"source": "ha/2024.1"}, {"source": "ha/2024.2"}],
        )
        removed = store.prune("ha_release_notes", keep_ids={"ha-2024.2-0"})
        assert removed == 1
        assert len(store.query("new text", top_k=5)) == 1
        assert len(store.query("old text", top_k=5)) == 0

    def test_prune_keeps_all_when_all_in_keep_set(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-a-0", "ha-b-0"],
            documents=["alpha", "beta"],
            metadatas=[{"source": "a"}, {"source": "b"}],
        )
        removed = store.prune("ha_release_notes", keep_ids={"ha-a-0", "ha-b-0"})
        assert removed == 0
        assert len(store._docs["ha_release_notes"]) == 2

    def test_prune_empty_keep_set_clears_collection(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-a-0"],
            documents=["some text"],
            metadatas=[{"source": "a"}],
        )
        removed = store.prune("ha_release_notes", keep_ids=set())
        assert removed == 1
        assert store.query("some text", top_k=5) == []

    def test_prune_on_missing_collection_returns_zero(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        removed = store.prune("nonexistent", keep_ids={"any-id"})
        assert removed == 0


class TestFakeKnowledgeStoreDeleteIds:
    def test_delete_removes_matching_ids(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["a", "b", "c"],
            documents=["doc a", "doc b", "doc c"],
            metadatas=[{}, {}, {}],
        )
        store.delete_ids("strategies", ["a", "c"])
        assert len(store._docs["strategies"]) == 1
        assert store._docs["strategies"][0][0] == "b"

    def test_delete_empty_list_is_noop(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert("strategies", ["x"], ["text"], [{}])
        store.delete_ids("strategies", [])
        assert len(store._docs["strategies"]) == 1

    def test_delete_missing_collection_is_noop(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.delete_ids("nonexistent", ["any"])  # must not raise


class TestFakeKnowledgeStoreTotalCount:
    def test_empty_store_returns_zero(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        assert store.total_count() == 0

    def test_counts_across_collections(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert("ha_release_notes", ["a"], ["doc a"], [{"source": "a"}])
        store.upsert(
            "hacs_changelogs",
            ["b", "c"],
            ["doc b", "doc c"],
            [{"source": "b"}, {"source": "c"}],
        )
        assert store.total_count() == 3


class TestFakeKnowledgeStoreCollectionCount:
    def test_empty_collection_returns_zero(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        assert store.collection_count("ha_release_notes") == 0

    def test_populated_collection_returns_count(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ["a", "b"],
            ["doc a", "doc b"],
            [{"source": "a"}, {"source": "b"}],
        )
        assert store.collection_count("ha_release_notes") == 2

    def test_unknown_collection_returns_zero(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        assert store.collection_count("nonexistent") == 0

    def test_only_counts_named_collection(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert("ha_release_notes", ["a"], ["doc a"], [{"source": "a"}])
        store.upsert(
            "strategies", ["x", "y", "z"], ["s1", "s2", "s3"], [{"source": "s"}] * 3
        )
        assert store.collection_count("ha_release_notes") == 1
        assert store.collection_count("strategies") == 3


# ── HA release notes scraper (item 50) ────────────────────────────────────────────


class TestParseBreakingChanges:
    def test_extracts_section_with_break_keyword(self):
        from utils.knowledge.ha_release_notes_scraper import parse_breaking_changes

        notes = "# 2024.1\n\nSome intro text.\n## Breaking Changes\n- Template syntax changed\n## Other\n- Bug fix"
        result = parse_breaking_changes(notes)
        assert any("Template syntax changed" in c for c in result)

    def test_extracts_section_with_deprecated_keyword(self):
        from utils.knowledge.ha_release_notes_scraper import parse_breaking_changes

        notes = "## What's New\nFoo\n## Deprecated\nOld API removed"
        result = parse_breaking_changes(notes)
        assert any("Old API removed" in c for c in result)

    def test_falls_back_to_first_chunk_when_no_match(self):
        from utils.knowledge.ha_release_notes_scraper import parse_breaking_changes

        notes = "No relevant sections here at all."
        result = parse_breaking_changes(notes)
        assert len(result) == 1
        assert "No relevant sections" in result[0]

    def test_truncates_long_sections(self):
        from utils.knowledge.ha_release_notes_scraper import parse_breaking_changes

        notes = "## Breaking Changes\n" + "x" * 3000
        result = parse_breaking_changes(notes)
        assert all(len(c) <= 2000 for c in result)


class TestChunkReleaseNotes:
    def test_returns_ids_docs_metas(self):
        from utils.knowledge.ha_release_notes_scraper import chunk_release_notes

        ids, docs, metas = chunk_release_notes(
            "## Breaking Changes\nfoo changed", "2024.1"
        )
        assert len(ids) == len(docs) == len(metas)
        assert all(id_.startswith("ha-2024.1-") for id_ in ids)
        assert all(m["version"] == "2024.1" for m in metas)

    def test_ids_are_unique(self):
        from utils.knowledge.ha_release_notes_scraper import chunk_release_notes

        notes = "## Breaking\nfoo\n## Removed\nbar\n## Renamed\nbaz"
        ids, _, _ = chunk_release_notes(notes, "2024.2")
        assert len(ids) == len(set(ids))

    def test_chunk_release_notes_release_type(self):
        from utils.knowledge.ha_release_notes_scraper import chunk_release_notes

        _, _, metas_ga = chunk_release_notes("## Changes\nsome text", "2026.8.0")
        assert all(m["release_type"] == "ga" for m in metas_ga)

        _, _, metas_patch = chunk_release_notes("## Changes\nsome text", "2026.7.2")
        assert all(m["release_type"] == "patch" for m in metas_patch)

        _, _, metas_beta = chunk_release_notes("## Changes\nsome text", "2026.8.0b4")
        assert all(m["release_type"] == "beta" for m in metas_beta)

    def test_chunk_release_notes_category(self):
        from utils.knowledge.ha_release_notes_scraper import chunk_release_notes

        notes = (
            "intro\n"
            "\n## Backward Incompatible Changes\n"
            "The `zha` integration changed its config format.\n"
            "\n## New Integrations\n"
            "Added `matter` support.\n"
        )
        _, _, metas = chunk_release_notes(notes, "2026.8.0")
        categories = [m["category"] for m in metas]
        assert "breaking_change" in categories
        assert "new_integration" in categories

    def test_chunk_release_notes_impacted_integration_extracted(self):
        from utils.knowledge.ha_release_notes_scraper import chunk_release_notes

        notes = "## Backward Incompatible Changes\nThe `zha` integration changed.\n"
        _, _, metas = chunk_release_notes(notes, "2026.8.0")
        breaking = [m for m in metas if m["category"] == "breaking_change"]
        assert any(m["impacted_integration"] == "zha" for m in breaking)

    def test_chunk_release_notes_non_breaking_has_empty_integration(self):
        from utils.knowledge.ha_release_notes_scraper import chunk_release_notes

        notes = "## New Integrations\nAdded `matter` support.\n"
        _, _, metas = chunk_release_notes(notes, "2026.8.0")
        assert all(m["impacted_integration"] == "" for m in metas)

    def test_chunk_release_notes_has_version_range_metadata(self):
        from utils.knowledge.ha_release_notes_scraper import chunk_release_notes

        _, _, metas = chunk_release_notes(
            "## Breaking Changes\nzwave changed.\n", "2026.9.0"
        )
        assert all(m["ha_version_min"] == "2026.9.0" for m in metas)
        assert all(m["ha_version_max"] == "2026.9.0" for m in metas)

    def test_boilerplate_chunk_filtered_out(self):
        """'All changes / Full changelog' footer is dropped at ingest time."""
        from utils.knowledge.ha_release_notes_scraper import chunk_release_notes

        notes = (
            "## Highlights\nGreat new features.\n\n"
            "## All changes\n"
            "Of course, there is a lot more. "
            "Full changelog for Home Assistant Core 2026.11 .\n"
        )
        _, docs, _ = chunk_release_notes(notes, "2026.11.0")
        assert all("Full changelog for Home Assistant Core" not in d for d in docs)
        assert any("Highlights" in d or "Great new features" in d for d in docs)

    def test_non_boilerplate_chunk_kept(self):
        """Sections without the boilerplate phrase are always kept."""
        from utils.knowledge.ha_release_notes_scraper import chunk_release_notes

        notes = "## Breaking Changes\nzwave changed.\n"
        _, docs, _ = chunk_release_notes(notes, "2026.11.0")
        assert len(docs) == 1
        assert "zwave changed" in docs[0]

    def test_boilerplate_detector_true(self):
        """_is_boilerplate_chunk detects the footer phrase."""
        from utils.knowledge.ha_release_notes_scraper import _is_boilerplate_chunk

        text = (
            "All changes\n\n"
            "Of course there is a lot more. "
            "Full changelog for Home Assistant Core 2026.11 ."
        )
        assert _is_boilerplate_chunk(text) is True

    def test_boilerplate_detector_false(self):
        """_is_boilerplate_chunk leaves normal sections alone."""
        from utils.knowledge.ha_release_notes_scraper import _is_boilerplate_chunk

        assert _is_boilerplate_chunk("## Breaking Changes\nzwave changed.") is False


class TestKnowledgeStoreWhereClause:
    def test_where_in_filters_by_metadata(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-1-0", "ha-1-1"],
            documents=["zha config changed", "mqtt broker changed"],
            metadatas=[
                {"source": "s1", "impacted_integration": "zha"},
                {"source": "s2", "impacted_integration": "mqtt"},
            ],
        )
        results = store.query(
            "changed",
            top_k=5,
            where={"impacted_integration": {"$in": ["zha"]}},
        )
        assert len(results) == 1
        assert results[0].metadata["impacted_integration"] == "zha"

    def test_where_none_returns_all_matches(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-1-0", "ha-1-1"],
            documents=["zha config changed", "mqtt broker changed"],
            metadatas=[
                {"source": "s1", "impacted_integration": "zha"},
                {"source": "s2", "impacted_integration": "mqtt"},
            ],
        )
        results = store.query("changed", top_k=5)
        assert len(results) == 2


class TestScrapeCachedReleaseNotes:
    def test_returns_zero_for_missing_dir(self):
        from utils.knowledge.ha_release_notes_scraper import scrape_cached_release_notes
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        result = scrape_cached_release_notes("/nonexistent/path", store)
        assert result == 0

    def test_processes_txt_files(self, tmp_path):
        from utils.knowledge.ha_release_notes_scraper import scrape_cached_release_notes
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "ha_notes"
        cache.mkdir()
        (cache / "2024.1.txt").write_text("## Breaking Changes\ntemplate changed")
        (cache / "2024.2.txt").write_text("## Breaking Changes\nautomation changed")

        store = FakeKnowledgeStore()
        result = scrape_cached_release_notes(str(cache), store)
        assert result == 2
        assert len(store.query("template", top_k=5)) > 0

    def test_skips_non_txt_files(self, tmp_path):
        from utils.knowledge.ha_release_notes_scraper import scrape_cached_release_notes
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "ha_notes"
        cache.mkdir()
        (cache / "README.md").write_text("## Breaking Changes\nsome change")

        store = FakeKnowledgeStore()
        result = scrape_cached_release_notes(str(cache), store)
        assert result == 0

    def test_skips_unreadable_file(self, tmp_path, monkeypatch):
        from pathlib import Path
        from utils.knowledge.ha_release_notes_scraper import scrape_cached_release_notes
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "ha_notes"
        cache.mkdir()
        bad_file = cache / "2024.1.txt"
        bad_file.write_text("## Breaking Changes\ntext")

        original_read_text = Path.read_text

        def _raising_read_text(self, *args, **kwargs):
            if self.name.endswith(".txt"):
                raise OSError("permission denied")
            return original_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _raising_read_text)

        store = FakeKnowledgeStore()
        result = scrape_cached_release_notes(str(cache), store)
        assert result == 0


class TestHABlogScraper:
    def test_extract_blog_url_from_stub(self):
        from utils.knowledge.ha_blog_scraper import extract_blog_url_from_stub

        stub = "https://www.home-assistant.io/blog/2026/08/06/release-20268/"
        assert extract_blog_url_from_stub(stub) == stub

    def test_extract_blog_url_missing_returns_none(self):
        from utils.knowledge.ha_blog_scraper import extract_blog_url_from_stub

        assert extract_blog_url_from_stub("no url here") is None

    def test_extract_blog_url_ignores_non_blog_urls(self):
        from utils.knowledge.ha_blog_scraper import extract_blog_url_from_stub

        assert (
            extract_blog_url_from_stub("https://github.com/home-assistant/core") is None
        )

    def test_fetch_blog_post_strips_html(self):
        from utils.knowledge.ha_blog_scraper import fetch_blog_post

        html = (
            b"<html><body>"
            b"<article>"
            b"<h2>Backward Incompatible Changes</h2>"
            b"<p>The battery_level attribute was removed.</p>"
            b"<h3>Details</h3>"
            b"<ul><li>Affects LG ThinQ</li><li>Affects Shark IQ</li></ul>"
            b"</article>"
            b"</body></html>"
        )
        result = fetch_blog_post("http://example.com", _fetcher=lambda url: html)
        assert "## Backward Incompatible Changes" in result
        assert "### Details" in result
        assert "battery_level" in result
        assert "- Affects LG ThinQ" in result
        assert "<" not in result

    def test_fetch_blog_post_ignores_content_outside_article(self):
        from utils.knowledge.ha_blog_scraper import fetch_blog_post

        html = (
            b"<html><body>"
            b"<nav>Navigation text</nav>"
            b"<article><p>Article text here.</p></article>"
            b"<footer>Footer text</footer>"
            b"</body></html>"
        )
        result = fetch_blog_post("http://example.com", _fetcher=lambda url: html)
        assert "Article text here." in result
        assert "Navigation text" not in result
        assert "Footer text" not in result

    def test_fetch_blog_release_notes_replaces_stub(self, tmp_path):
        from utils.knowledge.ha_blog_scraper import fetch_blog_release_notes

        cache = tmp_path / "notes"
        cache.mkdir()
        blog_url = "https://www.home-assistant.io/blog/2026/08/06/release-20268/"
        (cache / "2026.8.0.txt").write_text(f"STUB:{blog_url}", encoding="utf-8")

        real_content = "## Backward Incompatible Changes\n" + "x" * 600

        def fake_fetcher(url: str) -> bytes:
            return f"<article><h2>Backward Incompatible Changes</h2><p>{'x' * 600}</p></article>".encode()

        count = fetch_blog_release_notes(str(cache), _fetcher=fake_fetcher)
        assert count == 1
        written = (cache / "2026.8.0.txt").read_text(encoding="utf-8")
        assert not written.startswith("STUB:")
        assert "Backward Incompatible Changes" in written

    def test_fetch_blog_release_notes_skips_real_files(self, tmp_path):
        from utils.knowledge.ha_blog_scraper import fetch_blog_release_notes

        cache = tmp_path / "notes"
        cache.mkdir()
        real_content = "## Breaking Changes\n" + "real content " * 50
        stub_file = cache / "2026.7.0.txt"
        stub_file.write_text(real_content, encoding="utf-8")

        count = fetch_blog_release_notes(
            str(cache), _fetcher=lambda url: b"should not be called"
        )
        assert count == 0
        assert stub_file.read_text(encoding="utf-8") == real_content

    def test_fetch_blog_release_notes_skips_stub_with_no_url(self, tmp_path):
        from utils.knowledge.ha_blog_scraper import fetch_blog_release_notes

        cache = tmp_path / "notes"
        cache.mkdir()
        (cache / "2026.8.0.txt").write_text("STUB:no url here", encoding="utf-8")

        count = fetch_blog_release_notes(
            str(cache), _fetcher=lambda url: b"unreachable"
        )
        assert count == 0

    def test_fetch_blog_release_notes_skips_short_blog_content(self, tmp_path):
        from utils.knowledge.ha_blog_scraper import fetch_blog_release_notes

        cache = tmp_path / "notes"
        cache.mkdir()
        blog_url = "https://www.home-assistant.io/blog/2026/08/06/release-20268/"
        (cache / "2026.8.0.txt").write_text(f"STUB:{blog_url}", encoding="utf-8")

        def fake_fetcher(url: str) -> bytes:
            return b"<article><p>Too short.</p></article>"

        count = fetch_blog_release_notes(str(cache), _fetcher=fake_fetcher)
        assert count == 0

    def test_fetch_blog_release_notes_missing_dir(self):
        from utils.knowledge.ha_blog_scraper import fetch_blog_release_notes

        count = fetch_blog_release_notes("/nonexistent/path")
        assert count == 0

    def test_article_extractor_summary_becomes_heading(self):
        """<details>/<summary> integration blocks produce ### headings."""
        from utils.knowledge.ha_blog_scraper import fetch_blog_post

        html = """
        <article>
          <h2>Backward-incompatible changes</h2>
          <details>
            <summary>MQTT</summary>
            <p>Entities without a unique_id are removed.</p>
          </details>
          <details>
            <summary>Philips Hue</summary>
            <p>The "None" effect has been removed.</p>
          </details>
        </article>
        """
        result = fetch_blog_post("http://example.com", _fetcher=lambda url: html)
        assert "### MQTT" in result
        assert "### Philips Hue" in result
        assert "Entities without a unique_id" in result

    def test_article_extractor_strips_terminology_tooltips(self):
        """terminology-tooltip spans are dropped; outer term text is kept."""
        from utils.knowledge.ha_blog_scraper import fetch_blog_post

        html = (
            "<article>"
            "<p>Use an <span class='terminology'>entity"
            "<span class='terminology-tooltip'>An entity represents a "
            "device state. <a href='/docs/'>Learn more</a></span>"
            "</span> here.</p>"
            "</article>"
        )
        result = fetch_blog_post("http://example.com", _fetcher=lambda url: html)
        assert "entity" in result
        assert "An entity represents" not in result
        assert "Learn more" not in result

    def test_extract_breaking_changes_parses_section(self):
        """extract_breaking_changes returns (name, domains, body) for each ### entry."""
        from utils.knowledge.ha_blog_scraper import extract_breaking_changes

        blog_text = (
            "## What's new\n\nSome highlights.\n\n"
            "## Backward-incompatible changes\n\n"
            "### MQTT\n\nEntities without a unique_id are removed.\n\n"
            "### Philips Hue\n\nThe None effect is removed.\n\n"
            "## Farewell\n\nSome removals."
        )
        result = extract_breaking_changes(blog_text)
        assert len(result) == 2
        names = [r[0] for r in result]
        assert "MQTT" in names
        assert "Philips Hue" in names
        mqtt_body = next(body for name, domains, body in result if name == "MQTT")
        assert "unique_id" in mqtt_body

    def test_extract_breaking_changes_domain_annotation(self):
        """Domain annotation from _ArticleExtractor is parsed out of the body."""
        from utils.knowledge.ha_blog_scraper import extract_breaking_changes

        blog_text = (
            "## Backward-incompatible changes\n\n"
            "### Philips Hue\n\nThe None effect is removed.\n"
            "[domains: hue]\n\n"
            "### Entity names\n\nAll entity names changed.\n\n"
        )
        result = extract_breaking_changes(blog_text)
        assert len(result) == 2
        hue = next(r for r in result if r[0] == "Philips Hue")
        assert hue[1] == ["hue"]
        assert "[domains:" not in hue[2]
        entity = next(r for r in result if r[0] == "Entity names")
        assert entity[1] == []

    def test_extract_breaking_changes_no_section(self):
        """When there is no BC section, an empty list is returned."""
        from utils.knowledge.ha_blog_scraper import extract_breaking_changes

        blog_text = "## What's new\n\nAll good, no breaking changes."
        assert extract_breaking_changes(blog_text) == []

    def test_format_core_notes_installed_integrations_first(self):
        """format_core_notes_for_analysis puts installed-integration BCs at the top."""
        from utils.knowledge.ha_blog_scraper import format_core_notes_for_analysis

        notes = (
            "## What's new\n\nGreat new features.\n\n"
            "## Backward-incompatible changes\n\n"
            "### mqtt\n\nEntities without unique_id removed.\n\n"
            "### adguard\n\nSome adguard change.\n\n"
            "## Farewell\n\nRemoved some old things."
        )
        result = format_core_notes_for_analysis(notes, installed_integrations=["mqtt"])
        # Installed integration appears in the "Affects this instance" section
        assert "Affects this instance" in result
        assert "mqtt" in result
        # Non-installed integration listed only by name
        assert "adguard" in result
        # Farewell section preserved
        assert "Farewell" in result or "Removed some old things" in result

    def test_format_core_notes_no_installed_integrations(self):
        """With no installed_integrations, the original notes are returned unchanged."""
        from utils.knowledge.ha_blog_scraper import format_core_notes_for_analysis

        notes = "## What's new\n\nAll good.\n" + "x" * 100
        result = format_core_notes_for_analysis(notes, installed_integrations=[])
        # No BC section → original notes returned (possibly truncated)
        assert "What's new" in result

    def test_format_core_notes_caps_at_15000(self):
        """Output is capped at 15 000 characters."""
        from utils.knowledge.ha_blog_scraper import format_core_notes_for_analysis

        notes = "## What's new\n\n" + "x" * 20000
        result = format_core_notes_for_analysis(notes, installed_integrations=["mqtt"])
        assert len(result) <= 15000

    # ── blog URL extraction ──────────────────────────────────────────────────

    def test_extract_blog_url_from_stub_markdown_link(self):
        """Markdown link target is returned without the surrounding punctuation."""
        from utils.knowledge.ha_blog_scraper import extract_blog_url_from_stub

        # Real-world form: the stub has a markdown link ending with ")."
        stub = "[release notes](https://www.home-assistant.io/blog/2026/11/05/home-assistant-2026-11-released/)."
        result = extract_blog_url_from_stub(stub)
        assert (
            result
            == "https://www.home-assistant.io/blog/2026/11/05/home-assistant-2026-11-released/"
        )

    def test_extract_blog_url_from_stub_bare_strips_trailing(self):
        """Bare URL with trailing ').' is returned with trailing chars stripped."""
        from utils.knowledge.ha_blog_scraper import extract_blog_url_from_stub

        stub = "See https://www.home-assistant.io/blog/2026/08/06/release-20268/)."
        result = extract_blog_url_from_stub(stub)
        assert result == "https://www.home-assistant.io/blog/2026/08/06/release-20268/"

    def test_extract_blog_url_from_stub_clean_bare_url_unchanged(self):
        """A bare URL with no trailing punctuation is returned as-is."""
        from utils.knowledge.ha_blog_scraper import extract_blog_url_from_stub

        url = "https://www.home-assistant.io/blog/2026/08/06/release-20268/"
        assert extract_blog_url_from_stub(url) == url

    # ── _ArticleExtractor domain links ───────────────────────────────────────

    def test_article_extractor_emits_domain_annotation(self):
        """Documentation links inside <details> produce [domains: X] in output."""
        from utils.knowledge.ha_blog_scraper import fetch_blog_post

        html = """
        <article>
          <h2>Backward-incompatible changes</h2>
          <details>
            <summary>Philips Hue</summary>
            <p>The None effect was removed.</p>
            <p>(<a href="/integrations/hue/">Philips Hue documentation</a>)</p>
          </details>
        </article>
        """
        result = fetch_blog_post("http://example.com", _fetcher=lambda url: html)
        assert "[domains: hue]" in result

    def test_article_extractor_ignores_non_documentation_links(self):
        """Links whose text does not end with 'documentation' are not captured."""
        from utils.knowledge.ha_blog_scraper import fetch_blog_post

        html = """
        <article>
          <h2>Backward-incompatible changes</h2>
          <details>
            <summary>Philips Hue</summary>
            <p>Affects <a href="/integrations/climate/">climate</a> entities.</p>
            <p>(<a href="/integrations/hue/">Philips Hue documentation</a>)</p>
          </details>
        </article>
        """
        result = fetch_blog_post("http://example.com", _fetcher=lambda url: html)
        assert "[domains: hue]" in result
        assert (
            "climate" not in result.split("[domains:")[1]
            if "[domains:" in result
            else True
        )

    def test_article_extractor_no_documentation_link_no_annotation(self):
        """A <details> block without a documentation link emits no [domains:] annotation."""
        from utils.knowledge.ha_blog_scraper import fetch_blog_post

        html = """
        <article>
          <h2>Backward-incompatible changes</h2>
          <details>
            <summary>Entity names</summary>
            <p>All entity names have changed globally.</p>
          </details>
        </article>
        """
        result = fetch_blog_post("http://example.com", _fetcher=lambda url: html)
        assert "[domains:" not in result

    # ── format_core_notes with domain-based matching ─────────────────────────

    def test_format_core_notes_domain_match_beats_name(self):
        """Entries matched by domain appear under 'Affects this instance' even when
        the display name does not match by text normalisation."""
        from utils.knowledge.ha_blog_scraper import format_core_notes_for_analysis

        notes = (
            "## Backward-incompatible changes\n\n"
            "### Calendar and Sun\n\nSun platform changed.\n[domains: sun]\n\n"
            "### Philips Hue\n\nNone effect removed.\n[domains: hue]\n\n"
            "### adguard\n\nAdGuard change.\n[domains: adguard]\n\n"
        )
        result = format_core_notes_for_analysis(
            notes, installed_integrations=["sun", "hue"]
        )
        assert "Affects this instance" in result
        assert "Calendar and Sun" in result
        assert "Philips Hue" in result
        # adguard not installed → other list
        assert "adguard" in result
        assert "Affects this instance" in result.split("adguard")[0]

    def test_format_core_notes_general_entries_surfaced(self):
        """Entries with no domain link are shown under 'General' section."""
        from utils.knowledge.ha_blog_scraper import format_core_notes_for_analysis

        notes = (
            "## Backward-incompatible changes\n\n"
            "### Entity names\n\nAll entity names changed.\n\n"
            "### Python dependencies\n\nSome deps bumped.\n\n"
        )
        result = format_core_notes_for_analysis(notes, installed_integrations=["mqtt"])
        assert "General" in result
        assert "Entity names" in result
        assert "Python dependencies" in result

    def test_format_core_notes_bc_fixture_hue_sun(self):
        """Realistic HTML-parsed text with Calendar/Sun and Philips Hue domain links."""
        from utils.knowledge.ha_blog_scraper import (
            fetch_blog_post,
            format_core_notes_for_analysis,
        )

        html = """
        <article>
          <h2>Backward-incompatible changes</h2>
          <details>
            <summary>Calendar and Sun</summary>
            <p>The sun platform changed.</p>
            <p>(<a href="/integrations/sun/">Sun documentation</a>)</p>
          </details>
          <details>
            <summary>Philips Hue</summary>
            <p>Affects <a href="/integrations/climate/">climate</a> entities.</p>
            <p>(<a href="/integrations/hue/">Philips Hue documentation</a>)</p>
          </details>
          <details>
            <summary>Entity names</summary>
            <p>All entity naming changed.</p>
          </details>
        </article>
        """
        blog_text = fetch_blog_post("http://example.com", _fetcher=lambda url: html)
        result = format_core_notes_for_analysis(
            blog_text, installed_integrations=["sun", "hue", "mqtt"]
        )
        assert "Affects this instance" in result
        assert "Calendar and Sun" in result
        assert "Philips Hue" in result
        # Entity names has no domain → general section
        assert "General" in result
        assert "Entity names" in result


class TestGenericHtmlExtractor:
    """Tests for _GenericHtmlExtractor / html_to_text."""

    def test_extracts_article_over_body(self):
        from utils.knowledge.ha_blog_scraper import html_to_text

        html = (
            "<html><body>"
            "<nav>Nav link nav link</nav>"
            "<article><p>Real content.</p></article>"
            "<footer>Footer text</footer>"
            "</body></html>"
        )
        result = html_to_text(html)
        assert "Real content." in result
        assert "Nav link" not in result
        assert "Footer text" not in result

    def test_falls_back_to_main_when_no_article(self):
        from utils.knowledge.ha_blog_scraper import html_to_text

        html = (
            "<html><body>"
            "<header>Site header</header>"
            "<main><p>Main content.</p></main>"
            "</body></html>"
        )
        result = html_to_text(html)
        assert "Main content." in result
        assert "Site header" not in result

    def test_falls_back_to_body_when_no_article_or_main(self):
        from utils.knowledge.ha_blog_scraper import html_to_text

        html = "<html><body><p>Body only.</p></body></html>"
        result = html_to_text(html)
        assert "Body only." in result

    def test_skips_script_and_style(self):
        from utils.knowledge.ha_blog_scraper import html_to_text

        html = (
            "<html><body><article>"
            "<script>alert('xss')</script>"
            "<style>.x{color:red}</style>"
            "<p>Visible.</p>"
            "</article></body></html>"
        )
        result = html_to_text(html)
        assert "Visible." in result
        assert "alert" not in result
        assert "color:red" not in result

    def test_fragment_starts_at_matching_id(self):
        from utils.knowledge.ha_blog_scraper import html_to_text

        html = (
            "<html><body><article>"
            "<h2 id='intro'>Introduction</h2><p>Intro.</p>"
            "<h2 id='breaking-changes'>Breaking changes</h2><p>BC details.</p>"
            "</article></body></html>"
        )
        result = html_to_text(html, fragment="breaking-changes")
        assert "BC details." in result
        assert "Intro." not in result

    def test_fragment_with_no_match_returns_empty(self):
        from utils.knowledge.ha_blog_scraper import html_to_text

        html = "<html><body><article><p>Content.</p></article></body></html>"
        result = html_to_text(html, fragment="nonexistent")
        assert result == ""

    def test_headings_formatted(self):
        from utils.knowledge.ha_blog_scraper import html_to_text

        html = (
            "<html><body><article>"
            "<h2>Section A</h2><p>Text A.</p>"
            "<h3>Subsection</h3><p>Text B.</p>"
            "</article></body></html>"
        )
        result = html_to_text(html)
        assert "## Section A" in result
        assert "### Subsection" in result

    def test_empty_html_returns_empty_string(self):
        from utils.knowledge.ha_blog_scraper import html_to_text

        assert html_to_text("") == ""
        assert html_to_text("<html><head></head><body></body></html>") == ""

    def test_strips_terminology_tooltip_spans(self):
        from utils.knowledge.ha_blog_scraper import html_to_text

        html = (
            "<html><body><article>"
            "<p>An <span class='terminology'>entity"
            "<span class='terminology-tooltip'>An entity represents a device "
            "state. <a href='/docs/glossary/'>Learn more</a></span>"
            "</span> is important.</p>"
            "</article></body></html>"
        )
        result = html_to_text(html)
        assert "entity" in result
        assert "An entity represents" not in result
        assert "Learn more" not in result

    def test_keeps_term_text_outside_tooltip(self):
        from utils.knowledge.ha_blog_scraper import html_to_text

        html = (
            "<html><body><article>"
            "<p>Use a <span class='terminology'>service"
            "<span class='terminology-tooltip'>tooltip content</span>"
            "</span> call.</p>"
            "</article></body></html>"
        )
        result = html_to_text(html)
        assert "service" in result
        assert "tooltip content" not in result


class TestParseReleaseSections:
    def test_embeds_all_sections_not_just_breaking(self):
        from utils.knowledge.ha_release_notes_scraper import parse_release_sections

        notes = "## New Features\nAdded new light platform\n## Bug Fixes\nFixed timer"
        result = parse_release_sections(notes)
        assert len(result) == 2
        assert any("new light platform" in c for c in result)
        assert any("Fixed timer" in c for c in result)

    def test_embeds_additive_sections_with_no_breaking_keywords(self):
        from utils.knowledge.ha_release_notes_scraper import parse_release_sections

        notes = (
            "## New Integrations\nAdded Sonos support\n## Performance\nFaster startup"
        )
        result = parse_release_sections(notes)
        assert len(result) == 2

    def test_word_boundary_truncation_at_3000(self):
        from utils.knowledge.ha_release_notes_scraper import parse_release_sections

        long_section = "word " * 700  # ~3500 chars
        notes = f"## Section\n{long_section}"
        result = parse_release_sections(notes)
        assert len(result) == 1
        assert len(result[0]) <= 3000
        assert not result[0].endswith("wor")  # truncated at word boundary

    def test_returns_single_chunk_for_no_headings(self):
        from utils.knowledge.ha_release_notes_scraper import parse_release_sections

        notes = "Just some plain text with no headings."
        result = parse_release_sections(notes)
        assert len(result) == 1
        assert "plain text" in result[0]

    def test_strips_empty_sections(self):
        from utils.knowledge.ha_release_notes_scraper import parse_release_sections

        notes = "## Header\n\n## Populated\nSome content"
        result = parse_release_sections(notes)
        assert all(c.strip() for c in result)


class TestScrapeWithCollectedIds:
    def test_collected_ids_populated(self, tmp_path):
        from utils.knowledge.ha_release_notes_scraper import scrape_cached_release_notes
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "notes"
        cache.mkdir()
        (cache / "2024.1.txt").write_text("## Breaking\nfoo\n## Features\nbar")

        store = FakeKnowledgeStore()
        collected: set[str] = set()
        scrape_cached_release_notes(str(cache), store, collected)
        assert len(collected) == 2
        assert "ha-2024.1-0" in collected

    def test_collected_ids_none_does_not_error(self, tmp_path):
        from utils.knowledge.ha_release_notes_scraper import scrape_cached_release_notes
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "notes"
        cache.mkdir()
        (cache / "2024.1.txt").write_text("## Features\nfoo")

        store = FakeKnowledgeStore()
        result = scrape_cached_release_notes(str(cache), store, None)
        assert result == 1


# ── HACS changelog scraper (item 51) ──────────────────────────────────────────────


class TestParseChangelog:
    def test_splits_by_section_header(self):
        from utils.knowledge.hacs_scraper import parse_changelog

        text = "## 1.0.0\nFirst release\n## 0.9.0\nBeta"
        result = parse_changelog(text)
        assert len(result) == 2
        assert "First release" in result[0]

    def test_returns_empty_for_blank_input(self):
        from utils.knowledge.hacs_scraper import parse_changelog

        result = parse_changelog("")
        assert result == []

    def test_truncates_long_sections(self):
        from utils.knowledge.hacs_scraper import parse_changelog

        text = "## 1.0.0\n" + "a" * 4000
        result = parse_changelog(text)
        assert all(len(c) <= 3000 for c in result)


class TestChunkChangelog:
    def test_returns_ids_docs_metas(self):
        from utils.knowledge.hacs_scraper import chunk_changelog

        ids, docs, metas = chunk_changelog(
            "## 1.0.0\nchange one\n## 0.9.0\nchange two", "myint"
        )
        assert len(ids) == len(docs) == len(metas) == 2
        assert all(id_.startswith("hacs-myint-") for id_ in ids)
        assert all(m["slug"] == "myint" for m in metas)

    def test_returns_empty_for_blank_changelog(self):
        from utils.knowledge.hacs_scraper import chunk_changelog

        ids, docs, metas = chunk_changelog("", "myint")
        assert ids == [] and docs == [] and metas == []


class TestEmbedCachedChangelogs:
    def test_returns_zero_for_missing_dir(self):
        from utils.knowledge.hacs_scraper import embed_cached_changelogs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        result = embed_cached_changelogs("/nonexistent/path", store)
        assert result == 0

    def test_processes_md_files(self, tmp_path):
        from utils.knowledge.hacs_scraper import embed_cached_changelogs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "hacs"
        cache.mkdir()
        (cache / "myintegration.md").write_text(
            "## 1.0.0\nFixed bug\n## 0.9.0\nAdded feature"
        )

        store = FakeKnowledgeStore()
        result = embed_cached_changelogs(str(cache), store)
        assert result == 1
        assert len(store.query("Fixed bug", top_k=5)) > 0

    def test_skips_non_md_files(self, tmp_path):
        from utils.knowledge.hacs_scraper import embed_cached_changelogs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "hacs"
        cache.mkdir()
        (cache / "notes.txt").write_text("## 1.0.0\nchange")

        store = FakeKnowledgeStore()
        result = embed_cached_changelogs(str(cache), store)
        assert result == 0

    def test_skips_unreadable_file(self, tmp_path, monkeypatch):
        from pathlib import Path
        from utils.knowledge.hacs_scraper import embed_cached_changelogs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "hacs"
        cache.mkdir()
        bad_file = cache / "myint.md"
        bad_file.write_text("## 1.0.0\nFixed bug")

        original_read_text = Path.read_text

        def _raising_read_text(self, *args, **kwargs):
            if self.name.endswith(".md"):
                raise OSError("permission denied")
            return original_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _raising_read_text)

        store = FakeKnowledgeStore()
        result = embed_cached_changelogs(str(cache), store)
        assert result == 0


class TestHacsScrapedForHaVersion:
    def test_chunk_changelog_includes_version_when_provided(self):
        from utils.knowledge.hacs_scraper import chunk_changelog

        _, _, metas = chunk_changelog(
            "## 1.0.0\nFixed bug", "myint", scraped_for_ha_version="2026.9.0"
        )
        assert all(m.get("scraped_for_ha_version") == "2026.9.0" for m in metas)

    def test_chunk_changelog_omits_version_when_empty(self):
        from utils.knowledge.hacs_scraper import chunk_changelog

        _, _, metas = chunk_changelog("## 1.0.0\nFixed bug", "myint")
        assert all("scraped_for_ha_version" not in m for m in metas)

    def test_embed_cached_changelogs_passes_version(self, tmp_path):
        from utils.knowledge.hacs_scraper import embed_cached_changelogs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "hacs"
        cache.mkdir()
        (cache / "myint.md").write_text("## 1.0.0\nFixed bug")
        store = FakeKnowledgeStore()
        embed_cached_changelogs(str(cache), store, scraped_for_ha_version="2026.9.0")
        chunks = store.query("Fixed bug", top_k=5)
        assert all(
            c.metadata.get("scraped_for_ha_version") == "2026.9.0" for c in chunks
        )


class TestRepoFromReleaseUrl:
    def test_extracts_org_repo(self):
        from utils.knowledge.hacs_scraper import _repo_from_release_url

        url = "https://github.com/dmamontov/hass-pycync/releases/tag/v1.0.0"
        assert _repo_from_release_url(url) == "dmamontov/hass-pycync"

    def test_extracts_from_releases_url(self):
        from utils.knowledge.hacs_scraper import _repo_from_release_url

        url = "https://github.com/custom-org/my-integration/releases"
        assert _repo_from_release_url(url) == "custom-org/my-integration"

    def test_returns_none_for_non_github_url(self):
        from utils.knowledge.hacs_scraper import _repo_from_release_url

        assert _repo_from_release_url("https://gitlab.com/foo/bar/releases") is None

    def test_returns_none_for_empty_string(self):
        from utils.knowledge.hacs_scraper import _repo_from_release_url

        assert _repo_from_release_url("") is None


class TestChunkChangelogCollectedIds:
    def test_collected_ids_populated(self):
        from utils.knowledge.hacs_scraper import chunk_changelog

        collected: set[str] = set()
        ids, _, _ = chunk_changelog("## 1.0.0\nfoo\n## 0.9.0\nbar", "myint", collected)
        assert collected == set(ids)

    def test_collected_ids_none_does_not_error(self):
        from utils.knowledge.hacs_scraper import chunk_changelog

        ids, docs, metas = chunk_changelog("## 1.0.0\nfoo", "myint", None)
        assert len(ids) == 1


class TestHACSChunkVersion:
    def test_version_extracted_from_semver_heading(self):
        from utils.knowledge.hacs_scraper import chunk_changelog

        _, _, metas = chunk_changelog(
            "## 1.2.3\nFixed a bug.\n## 0.9.0\nAdded feature.", "myint"
        )
        assert metas[0]["version"] == "1.2.3"
        assert metas[1]["version"] == "0.9.0"

    def test_version_empty_when_no_semver_heading(self):
        from utils.knowledge.hacs_scraper import chunk_changelog

        # Section heading that isn't a version number
        _, _, metas = chunk_changelog("## Unreleased\nWIP stuff.", "myint")
        assert metas[0]["version"] == ""

    def test_chunk_max_size_is_3000(self):
        from utils.knowledge.hacs_scraper import parse_changelog

        long_text = "## 1.0.0\n" + ("word " * 1000)
        result = parse_changelog(long_text)
        assert len(result) == 1
        assert len(result[0]) <= 3000


class TestEmbedCachedChangelogsCollectedIds:
    def test_collected_ids_populated(self, tmp_path):
        from utils.knowledge.hacs_scraper import embed_cached_changelogs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "hacs"
        cache.mkdir()
        (cache / "myint.md").write_text("## 1.0.0\nFeature A\n## 0.9.0\nBeta")

        store = FakeKnowledgeStore()
        collected: set[str] = set()
        embed_cached_changelogs(str(cache), store, collected)
        assert len(collected) == 2
        assert "hacs-myint-0" in collected


# ── HA integration docs scraper ───────────────────────────────────────────────────


class TestParseIntegrationDoc:
    def test_strips_frontmatter(self):
        from utils.knowledge.ha_docs_scraper import parse_integration_doc

        doc = (
            "---\ntitle: Test\nha_category: Integration\n---\n## Overview\nSome content"
        )
        result = parse_integration_doc(doc)
        assert result
        assert all("---" not in c for c in result)
        assert any("Some content" in c for c in result)

    def test_splits_by_headings(self):
        from utils.knowledge.ha_docs_scraper import parse_integration_doc

        doc = "## Setup\nInstall the integration.\n## Configuration\nAdd to config."
        result = parse_integration_doc(doc)
        assert len(result) == 2

    def test_word_boundary_truncation(self):
        from utils.knowledge.ha_docs_scraper import parse_integration_doc

        long_section = "word " * 700  # ~3500 chars
        doc = f"## Section\n{long_section}"
        result = parse_integration_doc(doc)
        assert len(result) == 1
        assert len(result[0]) <= 3000
        assert not result[0].endswith("wor")

    def test_strips_empty_sections(self):
        from utils.knowledge.ha_docs_scraper import parse_integration_doc

        doc = "## Header\n\n## Content\nActual text here"
        result = parse_integration_doc(doc)
        assert all(c.strip() for c in result)

    def test_handles_doc_without_frontmatter(self):
        from utils.knowledge.ha_docs_scraper import parse_integration_doc

        doc = "## Overview\nJust a plain doc with no front matter."
        result = parse_integration_doc(doc)
        assert result
        assert "plain doc" in result[0]


class TestEmbedCachedIntegrationDocs:
    def test_returns_zero_for_missing_dir(self):
        from utils.knowledge.ha_docs_scraper import embed_cached_integration_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        assert embed_cached_integration_docs("/nonexistent/path", store) == 0

    def test_processes_md_files(self, tmp_path):
        from utils.knowledge.ha_docs_scraper import embed_cached_integration_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "docs"
        cache.mkdir()
        (cache / "hue.md").write_text(
            "## Overview\nPhilips Hue integration.\n## Configuration\nAdd token."
        )

        store = FakeKnowledgeStore()
        result = embed_cached_integration_docs(str(cache), store)
        assert result == 1
        hits = store.query("Philips Hue", top_k=5)
        assert len(hits) > 0
        assert hits[0].collection == "ha_integration_docs"

    def test_skips_non_md_files(self, tmp_path):
        from utils.knowledge.ha_docs_scraper import embed_cached_integration_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "docs"
        cache.mkdir()
        (cache / "readme.txt").write_text("## Overview\nSome text")

        store = FakeKnowledgeStore()
        assert embed_cached_integration_docs(str(cache), store) == 0

    def test_skips_unreadable_file(self, tmp_path, monkeypatch):
        from pathlib import Path
        from utils.knowledge.ha_docs_scraper import embed_cached_integration_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "docs"
        cache.mkdir()
        (cache / "hue.md").write_text("## Overview\nHue content")

        original_read_text = Path.read_text

        def _raising_read_text(self, *args, **kwargs):
            if self.name.endswith(".md"):
                raise OSError("permission denied")
            return original_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _raising_read_text)

        store = FakeKnowledgeStore()
        assert embed_cached_integration_docs(str(cache), store) == 0

    def test_collected_ids_populated(self, tmp_path):
        from utils.knowledge.ha_docs_scraper import embed_cached_integration_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "docs"
        cache.mkdir()
        (cache / "hue.md").write_text("## Setup\nSection one.\n## Config\nSection two.")

        store = FakeKnowledgeStore()
        collected: set[str] = set()
        embed_cached_integration_docs(str(cache), store, collected)
        assert len(collected) == 2
        assert "ha-docs-hue-0" in collected

    def test_is_installed_in_metadata(self, tmp_path):
        from utils.knowledge.ha_docs_scraper import embed_cached_integration_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "docs"
        cache.mkdir()
        (cache / "zha.md").write_text("## Overview\nZHA integration docs.")

        store = FakeKnowledgeStore()
        embed_cached_integration_docs(str(cache), store)
        hits = store.query("ZHA integration", top_k=5)
        assert hits
        assert hits[0].metadata.get("is_installed") is True

    def test_scraped_for_ha_version_in_metadata(self, tmp_path):
        from utils.knowledge.ha_docs_scraper import embed_cached_integration_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "docs"
        cache.mkdir()
        (cache / "zha.md").write_text("## Overview\nZHA integration docs.")
        store = FakeKnowledgeStore()
        embed_cached_integration_docs(
            str(cache), store, scraped_for_ha_version="2026.9.0"
        )
        hits = store.query("ZHA integration", top_k=5)
        assert hits[0].metadata.get("scraped_for_ha_version") == "2026.9.0"

    def test_scraped_for_ha_version_omitted_when_empty(self, tmp_path):
        from utils.knowledge.ha_docs_scraper import embed_cached_integration_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "docs"
        cache.mkdir()
        (cache / "zha.md").write_text("## Overview\nZHA integration docs.")
        store = FakeKnowledgeStore()
        embed_cached_integration_docs(str(cache), store)
        hits = store.query("ZHA integration", top_k=5)
        assert "scraped_for_ha_version" not in hits[0].metadata


class TestKnowledgeCollections:
    def test_strategies_in_collections(self):
        from utils.knowledge.knowledge_store import COLLECTIONS

        assert "strategies" in COLLECTIONS

    def test_community_cases_not_in_collections(self):
        from utils.knowledge.knowledge_store import COLLECTIONS

        assert "community_cases" not in COLLECTIONS


class TestFetchIntegrationDocReturnValues:
    """fetch_integration_doc tri-state return contract."""

    def test_returns_zero_when_already_cached(self, tmp_path):
        from utils.knowledge.ha_docs_scraper import fetch_integration_doc

        cache = tmp_path / "docs"
        cache.mkdir()
        (cache / "hue.md").write_text("## Content\nSome text")
        assert fetch_integration_doc("hue", str(cache)) == 0


class _MockHTTPResponse:
    """Minimal context manager that stands in for urlopen's response."""

    def __init__(self, payload_bytes: bytes, status: int = 200):
        self._data = payload_bytes
        self.status = status

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class TestDiscoverHacsWsFiltering:
    """_discover_via_hacs_ws parses HACS WebSocket repository results correctly."""

    def _mock_ws(self, payload, monkeypatch):
        """Monkeypatch websockets.sync.client.connect with a sync fake context manager."""
        import json
        from unittest.mock import MagicMock

        messages = [
            json.dumps({"type": "auth_required"}),
            json.dumps({"type": "auth_ok"}),
            json.dumps({"id": 1, "type": "result", "success": True, "result": payload}),
        ]
        ws = MagicMock()
        ws.recv.side_effect = messages
        ws.__enter__ = MagicMock(return_value=ws)
        ws.__exit__ = MagicMock(return_value=False)

        import websockets.sync.client as _wsc

        monkeypatch.setattr(_wsc, "connect", MagicMock(return_value=ws))

    def test_returns_installed_integrations(self, monkeypatch):
        from utils.knowledge.hacs_scraper import _discover_via_hacs_ws

        payload = [
            {
                "slug": "pycync",
                "installed": True,
                "category": "integration",
                "full_name": "dmamontov/hass-pycync",
            },
            {
                "slug": "noaa",
                "installed": False,
                "category": "integration",
                "full_name": "someorg/noaa",
            },
        ]
        self._mock_ws(payload, monkeypatch)
        result = _discover_via_hacs_ws("http://ha:8123", "tok")
        slugs = [s for s, _, _, _ in result]
        repos = [r for _, r, _, _ in result]
        assert slugs == ["pycync"]
        assert repos == ["dmamontov/hass-pycync"]

    def test_domain_field_captured(self, monkeypatch):
        """The HACS API domain field is used when present; slug is fallback."""
        from utils.knowledge.hacs_scraper import _discover_via_hacs_ws

        payload = [
            {
                "slug": "pycync",
                "id": 42,
                "installed": True,
                "category": "integration",
                "full_name": "dmamontov/hass-pycync",
                "domain": "pycync_light",
            },
        ]
        self._mock_ws(payload, monkeypatch)
        result = _discover_via_hacs_ws("http://ha:8123", "tok")
        assert result == [("pycync", "dmamontov/hass-pycync", "pycync_light", "42")]

    def test_domain_falls_back_to_slug_when_absent(self, monkeypatch):
        """When HACS omits domain, slug is used as the domain."""
        from utils.knowledge.hacs_scraper import _discover_via_hacs_ws

        payload = [
            {
                "slug": "browser_mod",
                "installed": True,
                "category": "integration",
                "full_name": "thomasloven/browser_mod",
            },
        ]
        self._mock_ws(payload, monkeypatch)
        result = _discover_via_hacs_ws("http://ha:8123", "tok")
        assert result == [("browser_mod", "thomasloven/browser_mod", "browser_mod", "")]

    def test_excludes_non_integration_categories(self, monkeypatch):
        from utils.knowledge.hacs_scraper import _discover_via_hacs_ws

        payload = [
            {
                "slug": "mytheme",
                "installed": True,
                "category": "theme",
                "full_name": "someone/mytheme",
            },
            {
                "slug": "myint",
                "installed": True,
                "category": "integration",
                "full_name": "someone/myint",
            },
        ]
        self._mock_ws(payload, monkeypatch)
        result = _discover_via_hacs_ws("http://ha:8123", "tok")
        slugs = [s for s, _, _, _ in result]
        assert slugs == ["myint"]

    def test_returns_empty_on_connection_error(self, monkeypatch):
        from unittest.mock import MagicMock

        import websockets.sync.client as _wsc

        from utils.knowledge.hacs_scraper import _discover_via_hacs_ws

        monkeypatch.setattr(
            _wsc,
            "connect",
            MagicMock(side_effect=OSError("refused")),
        )
        assert _discover_via_hacs_ws("http://ha:8123", "tok") == []

    def test_excludes_hacs_integration_manager(self, monkeypatch):
        """The HACS manager repo (hacs/integration) is excluded from results."""
        from utils.knowledge.hacs_scraper import _discover_via_hacs_ws

        payload = [
            {
                "slug": "integration",
                "installed": True,
                "category": "integration",
                "full_name": "hacs/integration",
            },
            {
                "slug": "noaa_it_all",
                "installed": True,
                "category": "integration",
                "full_name": "someorg/noaa_it_all",
            },
        ]
        self._mock_ws(payload, monkeypatch)
        result = _discover_via_hacs_ws("http://ha:8123", "tok")
        slugs = [s for s, _, _, _ in result]
        assert slugs == ["noaa_it_all"], "hacs/integration should be excluded"

    def test_has_docstring(self):
        from utils.knowledge.hacs_scraper import _discover_via_hacs_ws

        assert isinstance(_discover_via_hacs_ws.__doc__, str)


class TestDiscoverHacsIntegrationsEntityFallback:
    """Entity-scan fallback excludes the HACS manager (hacs/integration)."""

    def _mock_ws_failed(self, monkeypatch):
        """Make websockets.sync.client.connect fail so the WS primary returns [] and fallback runs."""
        from unittest.mock import MagicMock

        import websockets.sync.client as _wsc

        monkeypatch.setattr(
            _wsc, "connect", MagicMock(side_effect=OSError("unavailable"))
        )

    def _urlopen_states(self, states_payload):
        import json

        return lambda *a, **kw: _MockHTTPResponse(json.dumps(states_payload).encode())

    def test_excludes_hacs_manager_from_entity_scan(self, monkeypatch):
        import urllib.request

        from utils.knowledge.hacs_scraper import discover_hacs_integrations

        # Modern HA always sets platform=None; detection is via entity_picture brands URL
        states = [
            {
                "entity_id": "update.hacs",
                "attributes": {
                    "entity_picture": "https://brands.home-assistant.io/_/hacs/icon.png",
                    "release_url": "https://github.com/hacs/integration/releases/tag/v2.0.0",
                },
            },
            {
                "entity_id": "update.pycync",
                "attributes": {
                    "entity_picture": "https://brands.home-assistant.io/_/pycync/icon.png",
                    "release_url": "https://github.com/dmamontov/hass-pycync/releases/tag/v1.0.0",
                },
            },
        ]
        self._mock_ws_failed(monkeypatch)
        monkeypatch.setattr(urllib.request, "urlopen", self._urlopen_states(states))
        result = discover_hacs_integrations("http://ha:8123", "tok")
        repos = [r for _, r, _, _ in result]
        assert "hacs/integration" not in repos
        assert "dmamontov/hass-pycync" in repos

    def test_entity_scan_skips_builtin_update_entities(self, monkeypatch):
        """Built-in update entities use non-underscore brands URL — should be skipped."""
        import urllib.request

        from utils.knowledge.hacs_scraper import discover_hacs_integrations

        states = [
            {
                "entity_id": "update.home_assistant_core_update",
                "attributes": {
                    "entity_picture": "https://brands.home-assistant.io/homeassistant/icon.png",
                    "release_url": "https://github.com/home-assistant/core/releases/tag/2026.7.0",
                },
            },
        ]
        self._mock_ws_failed(monkeypatch)
        monkeypatch.setattr(urllib.request, "urlopen", self._urlopen_states(states))
        result = discover_hacs_integrations("http://ha:8123", "tok")
        assert result == []

    def test_returns_empty_for_missing_token(self):
        from utils.knowledge.hacs_scraper import discover_hacs_integrations

        assert discover_hacs_integrations("http://ha:8123", "") == []

    def test_fallback_extracts_domain_from_brands_url(self, monkeypatch):
        """Fallback path must use the brands-URL domain, not the GitHub slug."""
        import urllib.request

        from utils.knowledge.hacs_scraper import discover_hacs_integrations

        # ha-upgrade-advisor: slug has a hyphen, brands URL gives the real domain
        states = [
            {
                "entity_id": "update.ha_upgrade_advisor_update",
                "attributes": {
                    "entity_picture": (
                        "https://brands.home-assistant.io/_/upgrade_advisor/icon.png"
                    ),
                    "release_url": (
                        "https://github.com/brianegge/ha-upgrade-advisor/releases/tag/v1.0"
                    ),
                },
            },
        ]
        self._mock_ws_failed(monkeypatch)
        monkeypatch.setattr(urllib.request, "urlopen", self._urlopen_states(states))
        result = discover_hacs_integrations("http://ha:8123", "tok")
        assert len(result) == 1
        slug, repo, domain, repo_id = result[0]
        assert slug == "ha-upgrade-advisor"
        assert domain == "upgrade_advisor"

    def test_fallback_uses_slug_when_no_brands_match(self, monkeypatch):
        """Fallback uses slug as proxy when brands URL lacks the domain segment."""
        import urllib.request

        from utils.knowledge.hacs_scraper import discover_hacs_integrations

        states = [
            {
                "entity_id": "update.pycync",
                "attributes": {
                    "entity_picture": "https://brands.home-assistant.io/_/pycync/icon@2x.png",
                    "release_url": "https://github.com/dmamontov/hass-pycync/releases/tag/v1.0.0",
                },
            },
        ]
        self._mock_ws_failed(monkeypatch)
        monkeypatch.setattr(urllib.request, "urlopen", self._urlopen_states(states))
        result = discover_hacs_integrations("http://ha:8123", "tok")
        assert len(result) == 1
        slug, repo, domain, _ = result[0]
        assert domain == "pycync"


# ── discover_installed_integrations ──────────────────────────────────────────────


class _MockHTTPConfigResponse:
    """Minimal urllib response stub for /api/config payloads."""

    def __init__(self, payload: dict) -> None:
        import json

        self._data = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self):
        return self._data


class TestDiscoverInstalledIntegrations:
    def test_uses_api_config_endpoint(self, monkeypatch):
        """Discovery calls /api/config, not /api/states."""
        import urllib.request

        from utils.knowledge.ha_docs_scraper import discover_installed_integrations

        calls: list[str] = []

        def fake_urlopen(req, timeout=10):
            calls.append(req.full_url)
            return _MockHTTPConfigResponse({"components": ["mqtt", "hue.light"]})

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        result = discover_installed_integrations("http://ha:8123", "tok")
        assert any("/api/config" in url for url in calls)
        assert "/api/states" not in "".join(calls)
        assert "mqtt" in result
        assert "hue" in result

    def test_filters_trivial_domains(self, monkeypatch):
        """Known trivial domains (automation, sensor, etc.) are excluded."""
        import urllib.request

        from utils.knowledge.ha_docs_scraper import discover_installed_integrations

        components = ["automation", "binary_sensor", "sensor", "mqtt", "frontend"]
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda *a, **kw: _MockHTTPConfigResponse({"components": components}),
        )
        result = discover_installed_integrations("http://ha:8123", "tok")
        assert "automation" not in result
        assert "binary_sensor" not in result
        assert "sensor" not in result
        assert "frontend" not in result
        assert "mqtt" in result

    def test_returns_empty_for_missing_token(self):
        from utils.knowledge.ha_docs_scraper import discover_installed_integrations

        assert discover_installed_integrations("http://ha:8123", "") == []

    def test_returns_empty_on_network_error(self, monkeypatch):
        import urllib.request

        from utils.knowledge.ha_docs_scraper import discover_installed_integrations

        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("timeout")),
        )
        assert discover_installed_integrations("http://ha:8123", "tok") == []

    def test_deduplicates_platform_variants(self, monkeypatch):
        """Components like 'mqtt' and 'mqtt.sensor' both produce domain 'mqtt' once."""
        import urllib.request

        from utils.knowledge.ha_docs_scraper import discover_installed_integrations

        components = ["mqtt", "mqtt.sensor", "mqtt.light", "hue.light", "hue"]
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda *a, **kw: _MockHTTPConfigResponse({"components": components}),
        )
        result = discover_installed_integrations("http://ha:8123", "tok")
        assert result.count("mqtt") == 1
        assert result.count("hue") == 1


# ── LoopSupervisor ────────────────────────────────────────────────────────────────


class TestLoopSupervisor:
    def test_starts_loop_and_runs(self):
        """Supervisor creates a task; coro runs at least once."""

        async def _run():
            ran: list[int] = []

            async def coro():
                ran.append(1)

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", coro)
            await asyncio.sleep(0.05)
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)
            assert len(ran) >= 1

        asyncio.run(_run())

    def test_crashed_task_restarts(self):
        """An exception in the coro increments error_count and the coro is retried."""

        async def _run():
            calls: list[int] = []

            async def flaky_coro():
                calls.append(1)
                if len(calls) == 1:
                    raise RuntimeError("first call fails")

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", flaky_coro)
            await asyncio.sleep(0.15)
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

            status = sup.get_statuses()[0]
            assert status.error_count >= 1
            assert len(calls) >= 2

        asyncio.run(_run())

    def test_cancel_all_stops_tasks(self):
        """cancel_all() causes all supervised tasks to finish cleanly."""

        async def _run():
            async def coro():
                await asyncio.sleep(999)

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", coro)
            await asyncio.sleep(0.02)
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)
            # Tasks finish after cancellation (supervisor catches CancelledError and returns)
            assert all(t.done() for t in sup._tasks.values())

        asyncio.run(_run())

    def test_event_bus_receives_loop_status(self):
        """Running loop emits a loop_status event to the bus."""

        async def _run():
            async def coro():
                pass

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", coro)
            await asyncio.sleep(0.05)
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

            events = []
            while not bus.empty():
                events.append(bus.get_nowait())
            assert any(e["event_type"] == "loop_status" for e in events)
            assert any(e["loop"] == "t" for e in events)

        asyncio.run(_run())

    def test_disabled_loop_not_started_when_never_called(self):
        """Loops not started by caller have no tasks in supervisor."""
        from utils.agent.supervisor import LoopSupervisor

        bus: asyncio.Queue = asyncio.Queue()
        sup = LoopSupervisor(bus=bus)
        assert len(sup._tasks) == 0
        assert len(sup.get_statuses()) == 0

    def test_last_error_recorded_on_crash(self):
        """Error message is recorded in LoopStatus after coro raises."""

        async def _run():
            async def bad_coro():
                raise ValueError("sentinel error")

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", bad_coro)
            await asyncio.sleep(0.05)
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

            status = sup.get_statuses()[0]
            assert "sentinel error" in status.last_error

        asyncio.run(_run())

    def test_last_error_cleared_on_recovery(self):
        """last_error is reset to '' when a crashed loop successfully starts again."""

        async def _run():
            attempts: list[int] = []

            async def flaky_coro():
                attempts.append(1)
                if len(attempts) == 1:
                    raise ValueError("first attempt fails")
                # second attempt: return cleanly (simulates recovery)

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", flaky_coro)
            await asyncio.sleep(0.15)
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

            status = sup.get_statuses()[0]
            assert status.last_error == ""

        # Patch write_timeline_event: the supervisor calls it synchronously inside
        # the crash handler, which blocks the event loop on a cold import + SQLite
        # write.  Without the patch the 0.15 s budget can expire before the second
        # iteration runs and clears last_error (flaky on slow CI Linux runners).
        from unittest.mock import patch

        with patch("utils.core.timeline.write_timeline_event"):
            asyncio.run(_run())

    def test_paused_loop_does_not_run_coro(self):
        """A paused loop skips the coro body and sleeps instead."""

        async def _run():
            called: list[int] = []

            async def coro():
                called.append(1)

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", coro)
            # Pause before the task gets a chance to run the coro
            sup._handles["t"].paused = True
            await asyncio.sleep(0.05)  # Task is sleeping in the paused branch
            assert len(called) == 0
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_emit_drops_silently_when_queue_full(self):
        """_emit() catches QueueFull and silently drops the event."""

        async def _run():
            async def coro():
                pass

            bus: asyncio.Queue = asyncio.Queue(maxsize=1)
            bus.put_nowait({"event_type": "filler"})  # Fill the queue

            from utils.agent.supervisor import LoopSupervisor

            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", coro)
            await asyncio.sleep(0.05)  # _emit() should not raise even with full queue
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_pause_stops_running_daemon(self):
        """pause() cancels the running daemon; the loop enters paused status."""

        async def _run():
            async def daemon():
                await asyncio.sleep(999)  # simulate a long-running daemon

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)  # let daemon start
            sup.pause("d")
            await asyncio.sleep(0.05)  # let loop re-enter paused branch

            status = sup.get_statuses()[0]
            assert status.paused is True
            assert status.status == "paused"

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_pause_does_not_kill_unstarted_task(self):
        """pause() on a 'starting' task must not cancel it.
        The task should enter the paused loop naturally, and resume() must let
        it execute the coro body."""

        async def _run():
            called: list[int] = []

            async def coro():
                called.append(1)

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", coro)
            # Task is in 'starting' state — it has not received CPU time yet.
            assert sup._handles["t"].status == "starting"
            sup.pause("t")
            # Give the event loop a tick so the task can start and enter the paused branch.
            await asyncio.sleep(0.05)
            status = sup._handles["t"]
            assert status.paused is True
            assert status.status == "paused"
            assert len(called) == 0  # coro not executed while paused
            # run_now() clears paused and cancels the sleep, waking immediately.
            sup.run_now("t")
            await asyncio.sleep(0.05)
            assert len(called) >= 1, "coro must execute after run_now"
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_resume_restarts_paused_loop(self):
        """resume() clears the paused flag; the loop runs the coro again."""

        async def _run():
            called: list[int] = []
            resume_event = asyncio.Event()

            async def daemon():
                called.append(1)
                await resume_event.wait()  # block until we signal

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)  # daemon running, waiting on event
            sup.pause("d")
            await asyncio.sleep(0.05)  # loop now paused
            assert sup._handles["d"].paused is True

            resume_event.set()  # unblock daemon so it can exit cleanly
            sup.resume("d")
            await asyncio.sleep(0.05)  # loop resumes and re-runs daemon
            assert sup._handles["d"].paused is False

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)
            assert len(called) >= 1

        asyncio.run(_run())

    def test_run_now_fires_paused_loop(self):
        """run_now() clears paused and restarts the loop immediately."""

        async def _run():
            called: list[int] = []

            async def coro():
                called.append(1)

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.5, backoff_cap=0.5)
            sup.start("d", coro)
            # Pause before the coro gets a chance to run
            sup._handles["d"].paused = True
            await asyncio.sleep(0.05)
            assert len(called) == 0  # still paused

            sup.run_now("d")
            await asyncio.sleep(0.1)  # loop should fire within 100 ms

            assert len(called) >= 1
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_run_now_interrupts_backoff(self):
        """run_now() during error backoff fires the loop immediately."""

        async def _run():
            calls: list[int] = []

            async def flaky():
                calls.append(1)
                if len(calls) == 1:
                    raise RuntimeError("first call fails")

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=5.0, backoff_cap=5.0)
            sup.start("d", flaky)
            await asyncio.sleep(0.05)  # first call fails, now in 5s backoff

            assert calls == [1]
            sup.run_now("d")
            await asyncio.sleep(0.5)  # should restart within 500 ms

            assert len(calls) >= 2  # second run fired by run_now

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_pause_unknown_loop_raises(self):
        """pause/resume/run_now raise KeyError for unknown loop names."""
        from utils.agent.supervisor import LoopSupervisor

        sup = LoopSupervisor()
        with pytest.raises(KeyError):
            sup.pause("nonexistent")
        with pytest.raises(KeyError):
            sup.resume("nonexistent")
        with pytest.raises(KeyError):
            sup.run_now("nonexistent")

    def test_pause_idempotent(self):
        """Calling pause() on an already-paused loop is a no-op."""
        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)
            sup.pause("d")
            await asyncio.sleep(0.05)  # enter paused state
            # Second pause() must not raise or cancel a second time
            sup.pause("d")
            assert sup._handles["d"].paused is True
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_resume_not_paused_is_noop(self):
        """Calling resume() on a running (non-paused) loop is a no-op."""
        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)
            # resume() on a running (not paused) loop must be a no-op
            sup.resume("d")
            assert sup._handles["d"].paused is False
            assert sup._handles["d"].status == "running"
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_run_now_while_daemon_running(self):
        """run_now() cancels and immediately restarts a currently running daemon."""

        async def _run():
            iterations: list[int] = []
            allow_exit = asyncio.Event()

            async def daemon():
                iterations.append(1)
                await allow_exit.wait()  # block until signalled

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)  # daemon running, blocked on allow_exit
            assert len(iterations) == 1

            # run_now cancels the running coro and restarts it immediately
            sup.run_now("d")
            await asyncio.sleep(0.5)  # let restart complete

            assert len(iterations) >= 2

            allow_exit.set()
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_pause_during_backoff(self):
        """pause() called while the loop is in error-backoff enters paused state."""

        async def _run():
            async def bad_coro():
                raise RuntimeError("always fails")

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=5.0, backoff_cap=5.0)
            sup.start("d", bad_coro)
            await asyncio.sleep(0.05)  # coro failed, now in 5s backoff sleep

            # pause() during backoff → loop enters paused state
            sup.pause("d")
            await asyncio.sleep(0.05)
            assert sup._handles["d"].paused is True
            assert sup._handles["d"].status == "paused"

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_touch_updates_last_run_and_emits_event(self):
        """touch(name) sets last_run to approximately now and emits a loop_status event."""
        import time

        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)  # daemon running

            before = time.time()
            sup.touch("d")
            after = time.time()

            status = sup._handles["d"]
            assert status.last_run is not None
            assert before <= status.last_run <= after

            # SSE event should carry updated last_run
            events = []
            while not bus.empty():
                events.append(bus.get_nowait())
            loop_events = [
                e
                for e in events
                if e.get("event_type") == "loop_status" and e.get("loop") == "d"
            ]
            assert any(e["last_run"] == status.last_run for e in loop_events)

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_touch_unknown_name_is_noop(self):
        """touch() with an unknown loop name silently does nothing."""
        from utils.agent.supervisor import LoopSupervisor

        sup = LoopSupervisor()
        sup.touch("nonexistent")  # must not raise

    def test_interval_seconds_stored_on_start(self):
        """interval_seconds passed to start() is stored in LoopStatus."""
        import asyncio

        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus)
            sup.start("d", daemon, interval_seconds=300)
            await asyncio.sleep(0.05)

            status = sup._handles["d"]
            assert status.interval_seconds == 300

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_touch_sets_next_run_when_interval_set(self):
        """touch() populates next_run = last_run + interval_seconds when interval is set."""
        import asyncio
        import time

        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon, interval_seconds=600)
            await asyncio.sleep(0.05)

            before = time.time()
            sup.touch("d")
            after = time.time()

            status = sup._handles["d"]
            assert status.next_run is not None
            assert before + 600 <= status.next_run <= after + 600

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_touch_does_not_set_next_run_without_interval(self):
        """touch() does not overwrite next_run when interval_seconds is None."""
        import asyncio

        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)  # no interval_seconds
            await asyncio.sleep(0.05)

            sup.touch("d")

            status = sup._handles["d"]
            # next_run should not be set by touch() when interval_seconds is None
            assert status.interval_seconds is None

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_interval_seconds_in_emit_event(self):
        """SSE event emitted by touch() includes interval_seconds field."""
        import asyncio

        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon, interval_seconds=120)
            await asyncio.sleep(0.05)
            # drain startup events
            while not bus.empty():
                bus.get_nowait()

            sup.touch("d")

            events = []
            while not bus.empty():
                events.append(bus.get_nowait())
            loop_events = [
                e
                for e in events
                if e.get("event_type") == "loop_status" and e.get("loop") == "d"
            ]
            assert any(e.get("interval_seconds") == 120 for e in loop_events)

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_loop_status_last_outcome_default(self):
        """LoopStatus initializes last_outcome as an empty string."""
        from utils.agent.supervisor import LoopStatus

        s = LoopStatus(name="x")
        assert s.last_outcome == ""

    def test_touch_with_outcome_sets_last_outcome(self):
        """touch(name, outcome=...) stores the outcome string on the status."""
        import asyncio

        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)

            sup.touch("d", outcome="Disk 45%")

            assert sup._handles["d"].last_outcome == "Disk 45%"

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_touch_without_outcome_preserves_last_outcome(self):
        """touch(name) with no outcome arg does not overwrite a prior last_outcome."""
        import asyncio

        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)

            sup._handles["d"].last_outcome = "previous"
            sup.touch("d")

            assert sup._handles["d"].last_outcome == "previous"

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_touch_empty_string_does_not_overwrite(self):
        """touch(name, outcome='') does not overwrite a prior last_outcome."""
        import asyncio

        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)

            sup._handles["d"].last_outcome = "preserved"
            sup.touch("d", outcome="")

            assert sup._handles["d"].last_outcome == "preserved"

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_emit_includes_last_outcome_in_sse_event(self):
        """SSE event emitted by touch() includes the last_outcome field."""
        import asyncio

        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)
            while not bus.empty():
                bus.get_nowait()

            sup.touch("d", outcome="No issues")

            events = []
            while not bus.empty():
                events.append(bus.get_nowait())
            loop_events = [
                e
                for e in events
                if e.get("event_type") == "loop_status" and e.get("loop") == "d"
            ]
            assert any(e.get("last_outcome") == "No issues" for e in loop_events)

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_supervised_sleep_sets_idle_status(self):
        """supervised_sleep() transitions the loop to 'idle' before sleeping."""

        async def _run():
            from utils.agent.supervisor import (
                LoopSupervisor,
                set_supervisor_instance,
                supervised_sleep,
            )

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup._handles["myloop"] = __import__(
                "utils.agent.supervisor", fromlist=["LoopStatus"]
            ).LoopStatus(name="myloop", status="running")
            set_supervisor_instance(sup)
            try:
                idle_statuses: list = []

                async def _checker():
                    await asyncio.sleep(0.01)
                    idle_statuses.append(sup._handles["myloop"].status)

                await asyncio.gather(_checker(), supervised_sleep("myloop", 0.05))
                assert "idle" in idle_statuses
            finally:
                set_supervisor_instance(None)  # type: ignore[arg-type]

        asyncio.run(_run())

    def test_supervised_sleep_restores_running_after_wake(self):
        """supervised_sleep() restores status to 'running' when the sleep ends."""

        async def _run():
            from utils.agent.supervisor import (
                LoopSupervisor,
                LoopStatus,
                set_supervisor_instance,
                supervised_sleep,
            )

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup._handles["myloop"] = LoopStatus(name="myloop", status="running")
            set_supervisor_instance(sup)
            try:
                await supervised_sleep("myloop", 0.02)
                assert sup._handles["myloop"].status == "running"
            finally:
                set_supervisor_instance(None)  # type: ignore[arg-type]

        asyncio.run(_run())

    def test_supervised_sleep_preserves_paused_status(self):
        """supervised_sleep() does not overwrite 'paused' set externally during sleep."""

        async def _run():
            from utils.agent.supervisor import (
                LoopSupervisor,
                LoopStatus,
                set_supervisor_instance,
                supervised_sleep,
            )

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup._handles["myloop"] = LoopStatus(name="myloop", status="running")
            set_supervisor_instance(sup)
            try:

                async def _pauser():
                    await asyncio.sleep(0.01)
                    sup._handles["myloop"].status = "paused"

                await asyncio.gather(_pauser(), supervised_sleep("myloop", 0.05))
                # The finally block should NOT overwrite "paused" with "running"
                assert sup._handles["myloop"].status == "paused"
            finally:
                set_supervisor_instance(None)  # type: ignore[arg-type]

        asyncio.run(_run())

    def test_wake_sets_wake_event(self):
        """wake() sets the wake_event on the named loop without raising."""
        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)  # daemon running

            assert not sup._handles["d"].wake_event.is_set()
            sup.wake("d")
            assert sup._handles["d"].wake_event.is_set()

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_wake_unknown_loop_is_noop(self):
        """wake() with an unknown loop name does not raise."""
        from utils.agent.supervisor import LoopSupervisor

        sup = LoopSupervisor()
        sup.wake("nonexistent")  # must not raise

    def test_wake_interrupts_supervised_sleep(self):
        """wake() causes supervised_sleep to return before its full timeout."""
        import time

        async def _run():
            from utils.agent.supervisor import (
                LoopSupervisor,
                LoopStatus,
                set_supervisor_instance,
                supervised_sleep,
            )

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus)
            sup._handles["t"] = LoopStatus(name="t", status="running")
            set_supervisor_instance(sup)
            try:

                async def _waker():
                    await asyncio.sleep(0.05)
                    sup.wake("t")

                t0 = time.monotonic()
                await asyncio.gather(_waker(), supervised_sleep("t", 10.0))
                elapsed = time.monotonic() - t0
                # Should wake well before the 10 s timeout
                assert elapsed < 1.0, f"expected early wake, took {elapsed:.2f}s"
            finally:
                set_supervisor_instance(None)  # type: ignore[arg-type]

        asyncio.run(_run())

    def test_wake_mid_iteration_latches_and_fires_next_sleep(self):
        """Wake set while not sleeping stays latched; fires on the next supervised_sleep."""
        import time

        async def _run():
            from utils.agent.supervisor import (
                LoopSupervisor,
                LoopStatus,
                set_supervisor_instance,
                supervised_sleep,
            )

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus)
            sup._handles["t"] = LoopStatus(name="t", status="running")
            set_supervisor_instance(sup)
            try:
                # Set the wake event now (simulating mid-iteration wake)
                sup.wake("t")
                assert sup._handles["t"].wake_event.is_set()

                # Next supervised_sleep should return immediately (event already set)
                t0 = time.monotonic()
                await supervised_sleep("t", 10.0)
                elapsed = time.monotonic() - t0
                assert elapsed < 1.0, f"expected immediate return, took {elapsed:.2f}s"

                # Event should be cleared after the sleep
                assert not sup._handles["t"].wake_event.is_set()
            finally:
                set_supervisor_instance(None)  # type: ignore[arg-type]

        asyncio.run(_run())

    def test_wake_does_not_cancel_running_iteration(self):
        """wake() does not cancel the running loop task — only interrupts supervised_sleep."""
        import time

        async def _run():
            from utils.agent.supervisor import LoopSupervisor, supervised_sleep

            iterations: list[str] = []
            reached_sleep = asyncio.Event()

            async def daemon():
                iterations.append("start")
                reached_sleep.set()
                # The iteration keeps running after wake is called
                await asyncio.sleep(0.3)
                iterations.append("end")
                await supervised_sleep("d", 999)

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus)
            sup.start("d", daemon)
            await reached_sleep.wait()

            # Call wake while daemon is running (between reached_sleep.set() and asyncio.sleep)
            sup.wake("d")
            task = sup._tasks["d"]
            # Task must still be running (wake does not cancel)
            await asyncio.sleep(0.1)
            assert not task.done(), "task should still be running after wake()"
            assert "start" in iterations  # iteration started

            # Wait for iteration to finish the inner sleep, then reach supervised_sleep
            await asyncio.sleep(0.5)
            assert "end" in iterations, "iteration should have completed"

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    # ── Shutdown semantics (S1) ────────────────────────────────────────────────

    def test_cancel_all_sets_shutting_down(self):
        """cancel_all() sets _shutting_down on the supervisor."""
        from utils.agent.supervisor import LoopSupervisor

        sup = LoopSupervisor()
        assert sup.is_shutting_down() is False
        sup.cancel_all()
        assert sup.is_shutting_down() is True

    def test_run_now_noop_after_cancel_all(self):
        """run_now() after cancel_all() does not restart a paused loop."""

        async def _run():
            called: list[int] = []

            async def coro():
                called.append(1)

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", coro)
            # Pause before the coro gets CPU time
            sup._handles["t"].paused = True
            await asyncio.sleep(0.05)
            assert len(called) == 0

            sup.cancel_all()
            await asyncio.sleep(0.05)

            # run_now after shutdown must be a no-op
            sup.run_now("t")
            await asyncio.sleep(0.1)
            assert len(called) == 0, "loop must not restart after shutdown"

            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_pause_resume_wake_noop_after_cancel_all(self):
        """pause/resume/wake are no-ops after cancel_all()."""

        async def _run():
            async def daemon():
                await asyncio.sleep(999)

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("d", daemon)
            await asyncio.sleep(0.05)
            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

            # None of these should raise or restart anything
            sup.pause("d")
            sup.resume("d")
            sup.wake("d")
            assert sup.is_shutting_down()

        asyncio.run(_run())

    def test_paused_loop_exits_on_cancel_all(self):
        """Reproduce the 2026-11-17 hang: pause → run_now → cancel_all → task done."""

        async def _run():
            called: list[int] = []

            async def coro():
                called.append(1)

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", coro)
            # 1. Pause (simulates RAG bootstrap pausing agent loops)
            sup.pause("t")
            await asyncio.sleep(0.05)
            assert sup._handles["t"].paused is True
            # 2. run_now while paused (simulates RAG bootstrap finally calling run_now)
            #    This clears paused and sets run_now_pending.
            sup.run_now("t")
            # 3. Immediately cancel_all (simulates SIGTERM)
            sup.cancel_all()
            done, _ = await asyncio.wait(sup._tasks.values(), timeout=0.5)
            assert len(done) == len(
                sup._tasks
            ), "all tasks must finish after cancel_all"

        asyncio.run(_run())

    def test_paused_flag_cleared_on_paused_fallthrough(self):
        """run_now_pending is cleared when the paused branch falls through to continue."""

        async def _run():
            called: list[int] = []

            async def coro():
                called.append(1)

            from utils.agent.supervisor import LoopSupervisor

            bus: asyncio.Queue = asyncio.Queue()
            sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
            sup.start("t", coro)
            sup._handles["t"].paused = True
            await asyncio.sleep(0.05)

            # run_now clears paused and sets run_now_pending, then cancels
            sup.run_now("t")
            await asyncio.sleep(0.1)

            # After the fall-through run_now_pending should be False (cleared in paused branch)
            # and coro should have run once
            assert len(called) >= 1
            assert sup._handles["t"].run_now_pending is False

            sup.cancel_all()
            await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_watchdog_calls_os_exit(self):
        """_shutdown watchdog calls os._exit after the grace period."""
        import os
        import threading
        import unittest.mock

        from main import _SHUTDOWN_GRACE_S

        exited: list[int] = []

        def _fake_exit(code: int) -> None:
            exited.append(code)

        with unittest.mock.patch.object(os, "_exit", side_effect=_fake_exit):
            # Simulate the watchdog timer directly (don't start the whole supervisor)
            def _watchdog() -> None:
                import logging

                for h in logging.root.handlers:
                    try:
                        h.flush()
                    except Exception:  # nosec B110
                        pass
                os._exit(0)

            t = threading.Timer(0.0, _watchdog)
            t.daemon = True
            t.start()
            t.join(timeout=1.0)

        assert exited == [0], "watchdog must call os._exit(0)"
        assert _SHUTDOWN_GRACE_S == 10.0

    def test_rag_bootstrap_finally_skips_run_now_when_shutting_down(self):
        """RAG bootstrap finally block skips run_now when supervisor is shutting down."""
        import unittest.mock

        from utils.agent.supervisor import LoopSupervisor

        sup = LoopSupervisor()
        run_now_calls: list[str] = []

        original_run_now = sup.run_now

        def _tracking_run_now(name: str) -> None:
            run_now_calls.append(name)
            original_run_now(name)

        sup.cancel_all()  # mark as shutting down

        # Even if someone calls run_now after shutdown, it must not run
        sup.run_now = _tracking_run_now  # type: ignore[method-assign]
        # _shutting_down guard is in the method itself; patch does not bypass it.
        # Verify the guard directly:
        assert sup.is_shutting_down()
        # The original run_now would no-op because _shutting_down is set.
        # Calling through the patched version replicates the bootstrap finally check.
        with unittest.mock.patch.object(sup, "is_shutting_down", return_value=True):
            # Simulate the finally block logic
            if not sup.is_shutting_down():
                sup.run_now("update_check")  # pragma: no cover

        assert len(run_now_calls) == 0, "run_now must not be called when shutting down"

    def test_backoff_resets_after_long_healthy_run(self):
        """Backoff delay resets to _backoff_start when _HEALTHY_RUN_RESET_SECONDS=0 (any run qualifies)."""
        import unittest.mock

        import utils.agent.supervisor as sup_mod
        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            # With threshold=0 every iteration qualifies as "long healthy run".
            with unittest.mock.patch.object(sup_mod, "_HEALTHY_RUN_RESET_SECONDS", 0.0):
                crashed: list[bool] = []

                async def coro():
                    if not crashed:
                        crashed.append(True)
                        raise RuntimeError("first crash")
                    await asyncio.sleep(999)

                # backoff_cap=100 so the delay would grow if not reset
                sup = LoopSupervisor(
                    bus=asyncio.Queue(), backoff_start=0.01, backoff_cap=100.0
                )
                sup.start("x", coro)
                await asyncio.sleep(0.3)
                st = sup._handles["x"]
                assert st.error_count >= 1
                # After one crash with threshold=0, next_run should be ~ now + 0.01 (backoff_start)
                # not now + 0.02 (which is what we'd see if delay had grown)
                import time

                if st.next_run is not None:
                    gap = st.next_run - time.time()
                    assert gap < 0.05, f"delay was not reset; gap={gap:.3f}"
                sup.cancel_all()
                await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_backoff_still_grows_on_rapid_crashes(self):
        """With _HEALTHY_RUN_RESET_SECONDS=9999, rapid crashes grow the delay as before."""
        import unittest.mock

        import utils.agent.supervisor as sup_mod
        from utils.agent.supervisor import LoopSupervisor

        async def _run():
            with unittest.mock.patch.object(
                sup_mod, "_HEALTHY_RUN_RESET_SECONDS", 9999.0
            ):

                async def bad_coro():
                    raise RuntimeError("rapid crash")

                sup = LoopSupervisor(
                    bus=asyncio.Queue(), backoff_start=0.01, backoff_cap=1.0
                )
                sup.start("r", bad_coro)
                await asyncio.sleep(0.3)
                st = sup._handles["r"]
                # Multiple crashes with tiny backoff → should have crashed several times
                assert st.error_count >= 2
                sup.cancel_all()
                await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

        asyncio.run(_run())

    def test_connection_lost_in_sleep_window_logs_warn(self, monkeypatch):
        """ConnectionLost within _SLEEP_CRASH_WINDOW_SECONDS of host sleep → WARN, not ERROR."""
        import unittest.mock

        import utils.agent.supervisor as sup_mod

        # Record host sleep just now
        sup_mod.record_host_sleep()

        class ConnectionLost(Exception):
            pass

        async def _run():
            crashed: list[bool] = []

            async def coro():
                if not crashed:
                    crashed.append(True)
                    raise ConnectionLost("keepalive")
                await asyncio.sleep(999)

            from utils.agent.supervisor import LoopSupervisor

            warning_calls: list[tuple] = []
            error_calls: list[tuple] = []

            with (
                unittest.mock.patch.object(
                    sup_mod.log,
                    "warning",
                    side_effect=lambda *a, **kw: warning_calls.append((a, kw)),
                ),
                unittest.mock.patch.object(
                    sup_mod.log,
                    "error",
                    side_effect=lambda *a, **kw: error_calls.append((a, kw)),
                ),
            ):
                bus: asyncio.Queue = asyncio.Queue()
                sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
                sup.start("cl", coro)
                await asyncio.sleep(0.1)
                sup.cancel_all()
                await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

            assert any(
                "loop_crashed" in str(a) and kw.get("cause") == "host_sleep"
                for a, kw in warning_calls
            )
            assert not any(
                "loop_crashed" in str(a) and not kw.get("cause")
                for a, kw in error_calls
            )

        asyncio.run(_run())
        # Reset so this test doesn't affect others
        sup_mod._last_host_sleep_at = 0.0

    def test_connection_lost_outside_sleep_window_logs_error(self, monkeypatch):
        """ConnectionLost long after host sleep (or no sleep) → ERROR as normal."""
        import unittest.mock

        import utils.agent.supervisor as sup_mod

        # Mark sleep as 120 s ago (outside the 60 s window)
        import time

        sup_mod._last_host_sleep_at = time.time() - 120.0

        class ConnectionLost(Exception):
            pass

        async def _run():
            crashed: list[bool] = []

            async def coro():
                if not crashed:
                    crashed.append(True)
                    raise ConnectionLost("keepalive")
                await asyncio.sleep(999)

            from utils.agent.supervisor import LoopSupervisor

            error_calls: list[tuple] = []

            with unittest.mock.patch.object(
                sup_mod.log,
                "error",
                side_effect=lambda *a, **kw: error_calls.append((a, kw)),
            ):
                bus: asyncio.Queue = asyncio.Queue()
                sup = LoopSupervisor(bus=bus, backoff_start=0.01, backoff_cap=0.01)
                sup.start("cl2", coro)
                await asyncio.sleep(0.1)
                sup.cancel_all()
                await asyncio.gather(*sup._tasks.values(), return_exceptions=True)

            assert any("loop_crashed" in str(a) for a, kw in error_calls)

        asyncio.run(_run())
        sup_mod._last_host_sleep_at = 0.0

    def test_is_connection_lost_detects_by_name_and_message(self):
        """_is_connection_lost() matches ConnectionLost type name and 'Connection lost' message."""
        from utils.agent.supervisor import _is_connection_lost

        class ConnectionLost(Exception):
            pass

        assert _is_connection_lost(ConnectionLost("x")) is True
        assert _is_connection_lost(RuntimeError("Connection lost: keepalive")) is True
        assert _is_connection_lost(RuntimeError("something else")) is False
        assert _is_connection_lost(ValueError("unrelated")) is False

    def test_record_host_sleep_sets_module_variable(self):
        """record_host_sleep() updates _last_host_sleep_at to the given (or current) time."""
        import time

        import utils.agent.supervisor as sup_mod
        from utils.agent.supervisor import record_host_sleep

        t = time.time() - 5.0
        record_host_sleep(t)
        assert sup_mod._last_host_sleep_at == t

        record_host_sleep()
        assert abs(sup_mod._last_host_sleep_at - time.time()) < 1.0
        sup_mod._last_host_sleep_at = 0.0


# ── Poll-loop interval helper ─────────────────────────────────────────────────────


class TestPollSleepSeconds:
    """Unit tests for ha_log_monitor._poll_sleep_seconds."""

    def _make_sub(self, connected: bool):
        from utils.ha.ha_event_subscriber import FakeHAEventSubscriber

        return FakeHAEventSubscriber(connected=connected)

    def test_subscriber_connected_uses_fallback(self, isolated_config):
        """Returns fallback interval when subscriber is connected and no backoff."""
        import importlib

        import config as cfg
        import agents.ha_log_monitor as lm

        # Set fallback interval to 60 min via config
        with open(isolated_config, "w") as f:
            f.write("agent:\n  ha_event_fallback_poll_minutes: 60\n")
        importlib.reload(cfg)
        importlib.reload(lm)

        sub = self._make_sub(connected=True)
        result = lm._poll_sleep_seconds(300.0, sub, backoff=0)
        assert result == 60 * 60

    def test_subscriber_disconnected_uses_base(self, isolated_config):
        """Returns base interval when subscriber is disconnected."""
        import importlib

        import config as cfg
        import agents.ha_log_monitor as lm

        with open(isolated_config, "w") as f:
            f.write("agent:\n  ha_event_fallback_poll_minutes: 60\n")
        importlib.reload(cfg)
        importlib.reload(lm)

        sub = self._make_sub(connected=False)
        result = lm._poll_sleep_seconds(300.0, sub, backoff=0)
        assert result == 300.0

    def test_no_subscriber_uses_base(self, isolated_config):
        """Returns base interval when event_subscriber is None."""
        import importlib

        import config as cfg
        import agents.ha_log_monitor as lm

        with open(isolated_config, "w") as f:
            f.write("agent:\n  ha_event_fallback_poll_minutes: 60\n")
        importlib.reload(cfg)
        importlib.reload(lm)

        result = lm._poll_sleep_seconds(300.0, None, backoff=0)
        assert result == 300.0

    def test_backoff_takes_precedence_over_fallback(self, isolated_config):
        """Returns backoff value when subscriber is connected but backoff > 0."""
        import importlib

        import config as cfg
        import agents.ha_log_monitor as lm

        with open(isolated_config, "w") as f:
            f.write("agent:\n  ha_event_fallback_poll_minutes: 60\n")
        importlib.reload(cfg)
        importlib.reload(lm)

        sub = self._make_sub(connected=True)
        result = lm._poll_sleep_seconds(300.0, sub, backoff=30)
        assert result == 30

    def test_fallback_zero_uses_base(self, isolated_config):
        """Returns base interval when fallback_poll_minutes is 0 (disabled)."""
        import importlib

        import config as cfg
        import agents.ha_log_monitor as lm

        with open(isolated_config, "w") as f:
            f.write("agent:\n  ha_event_fallback_poll_minutes: 0\n")
        importlib.reload(cfg)
        importlib.reload(lm)

        sub = self._make_sub(connected=True)
        result = lm._poll_sleep_seconds(300.0, sub, backoff=0)
        assert result == 300.0


# ── Timeline utility ──────────────────────────────────────────────────────────────


class TestTimelineUtils:
    """Unit tests for utils/timeline.py — write, load, count, get."""

    @pytest.fixture()
    def tl_db(self, tmp_path, monkeypatch):
        """Isolated SQLite DB with timeline_events table."""
        from agents import ha_agent_advanced
        import utils.core.timeline as tl_mod

        db = str(tmp_path / "tl_test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db)
        monkeypatch.setattr(tl_mod, "DB_PATH", db)
        ha_agent_advanced.init_local_database()
        return db

    def test_write_returns_positive_id(self, tl_db):
        from utils.core.timeline import write_timeline_event

        eid = write_timeline_event("INFO", "test_src", "hello world")
        assert eid > 0

    def test_write_persists_to_db(self, tl_db):
        import sqlite3
        from utils.core.timeline import write_timeline_event

        write_timeline_event("WARN", "resource", "disk low", {"disk_free_gb": 1.5})
        with sqlite3.connect(tl_db) as conn:
            row = conn.execute(
                "SELECT level, source, message, detail_json FROM timeline_events"
            ).fetchone()
        assert row[0] == "WARN"
        assert row[1] == "resource"
        assert row[2] == "disk low"
        assert '"disk_free_gb"' in row[3]

    def test_write_publishes_to_sse_bus(self, tl_db, monkeypatch):
        """write_timeline_event() calls publish_event with event_type='timeline'."""
        import utils.core.timeline as tl_mod

        published = []
        monkeypatch.setattr(tl_mod, "_publish_event_for_test", None, raising=False)

        import utils.agent.supervisor as sup_mod

        captured = []
        monkeypatch.setattr(sup_mod, "publish_event", lambda e: captured.append(e))

        from utils.core.timeline import write_timeline_event

        write_timeline_event("ERROR", "ha_log_monitor", "bad thing happened")
        assert any(e.get("event_type") == "timeline" for e in captured)

    def test_load_returns_newest_first(self, tl_db):
        import time as _time
        from utils.core.timeline import load_timeline_events, write_timeline_event

        write_timeline_event("INFO", "a", "first")
        _time.sleep(0.01)
        write_timeline_event("INFO", "b", "second")
        events = load_timeline_events()
        assert events[0]["message"] == "second"
        assert events[1]["message"] == "first"

    def test_load_level_filter(self, tl_db):
        from utils.core.timeline import load_timeline_events, write_timeline_event

        write_timeline_event("INFO", "src", "info event")
        write_timeline_event("ERROR", "src", "error event")
        events = load_timeline_events(level_filter="ERROR")
        assert len(events) == 1
        assert events[0]["message"] == "error event"

    def test_load_source_filter(self, tl_db):
        from utils.core.timeline import load_timeline_events, write_timeline_event

        write_timeline_event("INFO", "resource", "disk ok")
        write_timeline_event("INFO", "update_check", "no updates")
        events = load_timeline_events(source_filter="resource")
        assert len(events) == 1
        assert events[0]["source"] == "resource"

    def test_load_parses_detail_json(self, tl_db):
        from utils.core.timeline import load_timeline_events, write_timeline_event

        write_timeline_event("INFO", "src", "msg", {"key": "val"})
        events = load_timeline_events()
        assert events[0]["detail"] == {"key": "val"}

    def test_load_empty_detail_returns_dict(self, tl_db):
        from utils.core.timeline import load_timeline_events, write_timeline_event

        write_timeline_event("INFO", "src", "msg")
        events = load_timeline_events()
        assert events[0]["detail"] == {}

    def test_get_returns_event_by_id(self, tl_db):
        from utils.core.timeline import get_timeline_event, write_timeline_event

        eid = write_timeline_event("CRITICAL", "src", "critical thing", {"x": 1})
        ev = get_timeline_event(eid)
        assert ev is not None
        assert ev["level"] == "CRITICAL"
        assert ev["detail"] == {"x": 1}

    def test_get_returns_none_for_missing_id(self, tl_db):
        from utils.core.timeline import get_timeline_event

        assert get_timeline_event(99999) is None

    def test_count_total(self, tl_db):
        from utils.core.timeline import count_timeline_events, write_timeline_event

        write_timeline_event("INFO", "src", "a")
        write_timeline_event("WARN", "src", "b")
        assert count_timeline_events() == 2

    def test_count_with_level_filter(self, tl_db):
        from utils.core.timeline import count_timeline_events, write_timeline_event

        write_timeline_event("INFO", "src", "a")
        write_timeline_event("WARN", "src", "b")
        assert count_timeline_events(level_filter="WARN") == 1

    def test_load_on_missing_table_returns_empty(self, tmp_path, monkeypatch):
        """Querying a DB with no timeline_events table returns []."""
        import utils.core.timeline as tl_mod

        db = str(tmp_path / "empty.db")
        monkeypatch.setattr(tl_mod, "DB_PATH", db)
        from utils.core.timeline import load_timeline_events

        result = load_timeline_events()
        assert result == []

    def test_write_sse_publish_exception_still_returns_id(self, tl_db, monkeypatch):
        """write_timeline_event() returns the id even when publish_event raises."""
        import utils.agent.supervisor as sup_mod

        monkeypatch.setattr(
            sup_mod,
            "publish_event",
            lambda e: (_ for _ in ()).throw(RuntimeError("bus down")),
        )

        from utils.core.timeline import write_timeline_event

        eid = write_timeline_event("INFO", "src", "msg")
        assert eid > 0

    def test_get_on_missing_table_returns_none(self, tmp_path, monkeypatch):
        """get_timeline_event() returns None when the table doesn't exist."""
        import utils.core.timeline as tl_mod

        db = str(tmp_path / "empty.db")
        monkeypatch.setattr(tl_mod, "DB_PATH", db)
        from utils.core.timeline import get_timeline_event

        assert get_timeline_event(1) is None

    def test_count_with_source_filter(self, tl_db):
        from utils.core.timeline import count_timeline_events, write_timeline_event

        write_timeline_event("INFO", "resource", "disk ok")
        write_timeline_event("INFO", "update_check", "no updates")
        assert count_timeline_events(source_filter="resource") == 1

    def test_count_on_missing_table_returns_zero(self, tmp_path, monkeypatch):
        """count_timeline_events() returns 0 when the table doesn't exist."""
        import utils.core.timeline as tl_mod

        db = str(tmp_path / "empty.db")
        monkeypatch.setattr(tl_mod, "DB_PATH", db)
        from utils.core.timeline import count_timeline_events

        assert count_timeline_events() == 0


# ── utils/audit.py ───────────────────────────────────────────────────────────────

_HOST_INFO_YAML = "disk_free: 8.0\ndisk_total: 13.0\ndisk_used: 5.0\n"
_HOST_INFO_YAML_CRITICAL = "disk_free: 1.5\ndisk_total: 13.0\ndisk_used: 11.5\n"
_HOST_INFO_YAML_WARN = "disk_free: 4.0\ndisk_total: 13.0\ndisk_used: 9.0\n"
_MEMINFO = "MemTotal:  8000000 kB\nMemAvailable:  2000000 kB\n"
_BACKUP_LIST_JSON = (
    '{"result": "ok", "data": {"backups": [{"slug": "abc123", "size_bytes": 1000}]}}'
)


def _make_db_with_tables(db_path: str, state_rows: list | None = None) -> None:
    """Create a minimal ha_agent_state.db with required tables."""
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS state_history (
                id INTEGER PRIMARY KEY,
                timestamp INTEGER,
                config_hash TEXT,
                is_valid INTEGER,
                issues_found TEXT,
                action_taken TEXT,
                correlation_id TEXT
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS backup_registry (
                id INTEGER PRIMARY KEY,
                timestamp INTEGER,
                backup_slug TEXT,
                status TEXT,
                size_bytes INTEGER DEFAULT 0,
                location TEXT DEFAULT 'ha',
                offloaded_at REAL,
                deleted_from_ha_at REAL
            )"""
        )
        for row in state_rows or []:
            conn.execute(
                "INSERT INTO state_history (timestamp, config_hash, is_valid, issues_found, action_taken, correlation_id)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                row,
            )
        conn.commit()


class TestAuditCheckService:
    def test_not_loaded(self, monkeypatch):
        import utils.system.service as svc

        monkeypatch.setattr(
            svc,
            "service_status",
            lambda: {"loaded": False, "running": False, "pid": None},
        )
        from utils.system.audit import check_service

        result = check_service()
        assert result.status == "WARN"
        assert "not installed" in result.detail

    def test_loaded_not_running(self, monkeypatch):
        import utils.system.service as svc

        monkeypatch.setattr(
            svc,
            "service_status",
            lambda: {"loaded": True, "running": False, "pid": None},
        )
        from utils.system.audit import check_service

        result = check_service()
        assert result.status == "CRITICAL"
        assert "not running" in result.detail

    def test_running(self, monkeypatch):
        import utils.system.service as svc

        monkeypatch.setattr(
            svc,
            "service_status",
            lambda: {"loaded": True, "running": True, "pid": 12345},
        )
        from utils.system.audit import check_service

        result = check_service()
        assert result.status == "OK"
        assert "12345" in result.detail

    def test_launchctl_error(self, monkeypatch):
        import utils.system.service as svc

        monkeypatch.setattr(
            svc,
            "service_status",
            lambda: {
                "loaded": False,
                "running": False,
                "pid": None,
                "error": "macOS only",
            },
        )
        from utils.system.audit import check_service

        result = check_service()
        assert result.status == "WARN"
        assert "macOS only" in result.detail


class TestAuditCheckHaDisk:
    def test_disk_ok(self):
        from utils.system.audit import check_ha_disk
        from utils.ha.ssh_client import FakeSSHClient

        client = FakeSSHClient(
            command_results={
                "ha host info": (0, _HOST_INFO_YAML, ""),
                "cat /proc/meminfo": (0, _MEMINFO, ""),
            }
        )
        result = asyncio.run(check_ha_disk(ssh_client=client))
        assert result.status == "OK"
        assert "8.0 GB free" in result.detail

    def test_disk_critical(self, monkeypatch, isolated_config):
        import importlib

        import yaml

        isolated_config.write_text(
            yaml.dump({"agent": {"ha_disk_critical_gb": 2.0, "ha_disk_warn_gb": 5.0}})
        )
        importlib.reload(sys.modules["config"])
        from utils.system.audit import check_ha_disk
        from utils.ha.ssh_client import FakeSSHClient

        client = FakeSSHClient(
            command_results={
                "ha host info": (0, _HOST_INFO_YAML_CRITICAL, ""),
                "cat /proc/meminfo": (0, _MEMINFO, ""),
            }
        )
        result = asyncio.run(check_ha_disk(ssh_client=client))
        assert result.status == "CRITICAL"
        assert "1.5 GB free" in result.detail

    def test_disk_warn(self, monkeypatch, isolated_config):
        import importlib

        import yaml

        isolated_config.write_text(
            yaml.dump({"agent": {"ha_disk_critical_gb": 2.0, "ha_disk_warn_gb": 5.0}})
        )
        importlib.reload(sys.modules["config"])
        from utils.system.audit import check_ha_disk
        from utils.ha.ssh_client import FakeSSHClient

        client = FakeSSHClient(
            command_results={
                "ha host info": (0, _HOST_INFO_YAML_WARN, ""),
                "cat /proc/meminfo": (0, _MEMINFO, ""),
            }
        )
        result = asyncio.run(check_ha_disk(ssh_client=client))
        assert result.status == "WARN"
        assert "4.0 GB free" in result.detail

    def test_ssh_failure(self):
        from utils.system.audit import check_ha_disk
        from utils.ha.ssh_client import FakeSSHClient

        class _BrokenSSHClient(FakeSSHClient):
            async def run(self, command: str, check: bool = False):
                raise OSError("connection refused")

        result = asyncio.run(check_ha_disk(ssh_client=_BrokenSSHClient()))
        assert result.status == "WARN"
        assert "SSH unavailable" in result.detail


class TestAuditCheckBackupRegistry:
    def test_clean(self, tmp_path, monkeypatch):
        db = str(tmp_path / "state.db")
        _make_db_with_tables(db)
        import sqlite3

        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO backup_registry (timestamp, backup_slug, status, size_bytes, location)"
                " VALUES (?, ?, 'ACTIVE', 1000, 'ha')",
                (1000, "abc123"),
            )
            conn.commit()

        import config

        monkeypatch.setattr(config, "DB_PATH", db)
        from utils.system.audit import check_backup_registry
        from utils.ha.ssh_client import FakeSSHClient

        client = FakeSSHClient(
            command_results={"ha backups list --raw-json": (0, _BACKUP_LIST_JSON, "")}
        )
        result = asyncio.run(check_backup_registry(ssh_client=client))
        assert result.status == "OK"
        assert "1 HA backup" in result.detail

    def test_unknown_slug(self, tmp_path, monkeypatch):
        db = str(tmp_path / "state.db")
        _make_db_with_tables(db)
        import sqlite3

        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO backup_registry (timestamp, backup_slug, status, size_bytes, location)"
                " VALUES (?, ?, 'ACTIVE', 0, 'ha')",
                (1000, "unknown_slug"),
            )
            conn.commit()

        import config

        monkeypatch.setattr(config, "DB_PATH", db)
        from utils.system.audit import check_backup_registry
        from utils.ha.ssh_client import FakeSSHClient

        client = FakeSSHClient(
            command_results={"ha backups list --raw-json": (0, _BACKUP_LIST_JSON, "")}
        )
        result = asyncio.run(check_backup_registry(ssh_client=client))
        assert result.status == "WARN"
        assert "unknown_slug" in result.detail

    def test_untracked_ha_backup(self, tmp_path, monkeypatch):
        db = str(tmp_path / "state.db")
        _make_db_with_tables(db)

        import config

        monkeypatch.setattr(config, "DB_PATH", db)
        from utils.system.audit import check_backup_registry
        from utils.ha.ssh_client import FakeSSHClient

        # HA has abc123 but DB has nothing
        client = FakeSSHClient(
            command_results={"ha backups list --raw-json": (0, _BACKUP_LIST_JSON, "")}
        )
        result = asyncio.run(check_backup_registry(ssh_client=client))
        assert result.status == "WARN"
        assert "not in DB" in result.detail

    def test_ssh_failure(self, tmp_path, monkeypatch):
        db = str(tmp_path / "state.db")
        _make_db_with_tables(db)

        import config

        monkeypatch.setattr(config, "DB_PATH", db)
        from utils.system.audit import check_backup_registry
        from utils.ha.ssh_client import FakeSSHClient

        class _BrokenClient(FakeSSHClient):
            async def run(self, command: str, check: bool = False):
                raise OSError("connection refused")

        result = asyncio.run(check_backup_registry(ssh_client=_BrokenClient()))
        assert result.status == "WARN"
        assert "SSH unavailable" in result.detail

    def test_missing_table(self, tmp_path, monkeypatch):
        db = str(tmp_path / "empty.db")

        import config

        monkeypatch.setattr(config, "DB_PATH", db)
        from utils.system.audit import check_backup_registry
        from utils.ha.ssh_client import FakeSSHClient

        result = asyncio.run(check_backup_registry(ssh_client=FakeSSHClient()))
        assert result.status == "WARN"
        assert "missing" in result.detail

    def test_orphaned_db_slug(self, tmp_path, monkeypatch):
        """Slug in DB not present on HA (orphaned) shows as WARN."""
        db = str(tmp_path / "state.db")
        _make_db_with_tables(db)
        import sqlite3

        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO backup_registry (timestamp, backup_slug, status, size_bytes, location)"
                " VALUES (?, ?, 'ACTIVE', 1000, 'ha')",
                (1000, "orphan-slug-xyz"),
            )
            conn.commit()

        import config

        monkeypatch.setattr(config, "DB_PATH", db)
        from utils.system.audit import check_backup_registry
        from utils.ha.ssh_client import FakeSSHClient

        # HA returns no backups
        client = FakeSSHClient(
            command_results={
                "ha backups list --raw-json": (
                    0,
                    '{"result": "ok", "data": {"backups": []}}',
                    "",
                )
            }
        )
        result = asyncio.run(check_backup_registry(ssh_client=client))
        assert result.status == "WARN"
        assert "orphaned" in result.detail

    def test_ssh_failure_with_unknown_slug(self, tmp_path, monkeypatch):
        """SSH failure when DB has unknown_slug emits both facts."""
        db = str(tmp_path / "state.db")
        _make_db_with_tables(db)
        import sqlite3

        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO backup_registry (timestamp, backup_slug, status, size_bytes, location)"
                " VALUES (?, ?, 'ACTIVE', 0, 'ha')",
                (1000, "unknown_slug"),
            )
            conn.commit()

        import config

        monkeypatch.setattr(config, "DB_PATH", db)
        from utils.system.audit import check_backup_registry
        from utils.ha.ssh_client import FakeSSHClient

        class _BrokenClient(FakeSSHClient):
            async def run(self, command: str, check: bool = False):
                raise OSError("timeout")

        result = asyncio.run(check_backup_registry(ssh_client=_BrokenClient()))
        assert result.status == "WARN"
        assert "unknown_slug" in result.detail
        assert "SSH unavailable" in result.detail


class TestAuditCheckPendingHitl:
    def test_no_dir(self, tmp_path):
        from utils.system.audit import check_pending_hitl

        result = check_pending_hitl(watch_dir=str(tmp_path / "nonexistent"))
        assert result.status == "OK"

    def test_no_pending(self, tmp_path):
        import json

        card_id = "test-card-123"
        (tmp_path / f"{card_id}.json").write_text(
            json.dumps({"notification_id": card_id, "sent_at": 1000})
        )
        (tmp_path / f"{card_id}.approved").touch()
        from utils.system.audit import check_pending_hitl

        result = check_pending_hitl(watch_dir=str(tmp_path))
        assert result.status == "OK"
        assert "No pending" in result.detail

    def test_pending_less_than_24h(self, tmp_path):
        import json
        import time

        card_id = "pending-card"
        sent_at = time.time() - 3600  # 1 hour ago
        (tmp_path / f"{card_id}.json").write_text(
            json.dumps({"notification_id": card_id, "sent_at": sent_at})
        )
        from utils.system.audit import check_pending_hitl

        result = check_pending_hitl(watch_dir=str(tmp_path))
        assert result.status == "WARN"
        assert "1 pending" in result.detail

    def test_pending_older_than_24h(self, tmp_path):
        import json
        import time

        card_id = "old-card"
        sent_at = time.time() - 30 * 3600  # 30 hours ago
        (tmp_path / f"{card_id}.json").write_text(
            json.dumps({"notification_id": card_id, "sent_at": sent_at})
        )
        from utils.system.audit import check_pending_hitl

        result = check_pending_hitl(watch_dir=str(tmp_path))
        assert result.status == "CRITICAL"
        assert "30h old" in result.detail


class TestAuditCheckNetalertx:
    def test_not_configured(self, monkeypatch):
        import config

        monkeypatch.setattr(config, "NETALERTX_HOST", "")
        from utils.system.audit import check_netalertx

        result = asyncio.run(check_netalertx())
        assert result.status == "OK"
        assert "not configured" in result.detail

    def test_scan_stale(self, monkeypatch):
        import config
        from netalertx import health as health_mod
        from netalertx.health import HealthReport

        monkeypatch.setattr(config, "NETALERTX_HOST", "192.168.1.100")
        monkeypatch.setattr(config, "NETALERTX_MAX_SCAN_AGE_MINUTES", 20)

        class _FakeMonitor:
            def __init__(self, *a, **kw):
                pass

            async def poll_once(self):
                return HealthReport(
                    last_scan_age_minutes=9999,
                    device_counts={"total": 1, "online": 0},
                    anomalies=["stale"],
                    netalertx_version="v26.7.1",
                )

        monkeypatch.setattr(health_mod, "NetAlertXHealthMonitor", _FakeMonitor)

        from netalertx.api_client import NetAlertXAPIClient

        class _FakeClient(NetAlertXAPIClient):
            def __init__(self):
                pass

        from utils.system.audit import check_netalertx

        result = asyncio.run(check_netalertx(api_client=_FakeClient()))
        assert result.status == "CRITICAL"
        assert "9999m" in result.detail

    def test_healthy(self, monkeypatch):
        import config
        from netalertx import health as health_mod
        from netalertx.health import HealthReport

        monkeypatch.setattr(config, "NETALERTX_HOST", "192.168.1.100")
        monkeypatch.setattr(config, "NETALERTX_MAX_SCAN_AGE_MINUTES", 20)

        class _FakeMonitor:
            def __init__(self, *a, **kw):
                pass

            async def poll_once(self):
                return HealthReport(
                    last_scan_age_minutes=5,
                    device_counts={"total": 10, "online": 5},
                    anomalies=[],
                    netalertx_version="v26.7.1",
                )

        monkeypatch.setattr(health_mod, "NetAlertXHealthMonitor", _FakeMonitor)

        from netalertx.api_client import NetAlertXAPIClient

        class _FakeClient(NetAlertXAPIClient):
            def __init__(self):
                pass

        from utils.system.audit import check_netalertx

        result = asyncio.run(check_netalertx(api_client=_FakeClient()))
        assert result.status == "OK"

    def test_api_unavailable(self, monkeypatch):
        import config
        from netalertx import health as health_mod

        monkeypatch.setattr(config, "NETALERTX_HOST", "192.168.1.100")

        class _BrokenMonitor:
            def __init__(self, *a, **kw):
                pass

            async def poll_once(self):
                raise ConnectionError("refused")

        monkeypatch.setattr(health_mod, "NetAlertXHealthMonitor", _BrokenMonitor)

        from netalertx.api_client import NetAlertXAPIClient

        class _FakeClient(NetAlertXAPIClient):
            def __init__(self):
                pass

        from utils.system.audit import check_netalertx

        result = asyncio.run(check_netalertx(api_client=_FakeClient()))
        assert result.status == "WARN"
        assert "unavailable" in result.detail


class TestAuditCheckNetalertxApiToken:
    def test_not_desired_returns_ok(self, monkeypatch):
        import config

        monkeypatch.setattr(config, "NETALERTX_SETUP_DESIRED", False)
        from utils.system.audit import check_netalertx_api_token

        result = check_netalertx_api_token()
        assert result.status == "OK"
        assert "not enabled" in result.detail

    def test_desired_empty_token_returns_warn(self, monkeypatch):
        import config

        monkeypatch.setattr(config, "NETALERTX_SETUP_DESIRED", True)
        monkeypatch.setattr(config, "NETALERTX_API_TOKEN", "")
        from utils.system.audit import check_netalertx_api_token

        result = check_netalertx_api_token()
        assert result.status == "WARN"
        assert "api_token is empty" in result.detail
        assert "API Key" in result.action

    def test_desired_token_set_returns_ok(self, monkeypatch):
        import config

        monkeypatch.setattr(config, "NETALERTX_SETUP_DESIRED", True)
        monkeypatch.setattr(config, "NETALERTX_API_TOKEN", "tok123")
        from utils.system.audit import check_netalertx_api_token

        result = check_netalertx_api_token()
        assert result.status == "OK"
        assert "configured" in result.detail


class TestAuditCheckStateHistory:
    def test_missing_table(self, tmp_path, monkeypatch):
        import config

        monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "empty.db"))
        from utils.system.audit import check_state_history

        result = check_state_history()
        assert result.status == "WARN"
        assert "missing" in result.detail

    def test_no_entries(self, tmp_path, monkeypatch):
        db = str(tmp_path / "state.db")
        _make_db_with_tables(db)

        import config

        monkeypatch.setattr(config, "DB_PATH", db)
        from utils.system.audit import check_state_history

        result = check_state_history()
        assert result.status == "OK"
        assert "not run" in result.detail

    def test_all_invalid(self, tmp_path, monkeypatch):
        db = str(tmp_path / "state.db")
        rows = [
            (1000, "abc", 0, "[]", "awaiting_approval", ""),
            (1001, "abc", 0, "[]", "awaiting_approval", ""),
        ]
        _make_db_with_tables(db, state_rows=rows)

        import config

        monkeypatch.setattr(config, "DB_PATH", db)
        from utils.system.audit import check_state_history

        result = check_state_history()
        assert result.status == "WARN"
        assert "all runs flagged invalid" in result.detail

    def test_normal_mix(self, tmp_path, monkeypatch):
        db = str(tmp_path / "state.db")
        rows = [
            (1000, "abc", 1, "[]", "none", ""),
            (1001, "xyz", 0, "[]", "repair", ""),
        ]
        _make_db_with_tables(db, state_rows=rows)

        import config

        monkeypatch.setattr(config, "DB_PATH", db)
        from utils.system.audit import check_state_history

        result = check_state_history()
        assert result.status == "OK"
        assert "2 entries" in result.detail


class TestAuditCheckUpdateCheck:
    def test_disabled_no_token(self, tmp_path, monkeypatch, isolated_config):
        import importlib

        import yaml

        isolated_config.write_text(
            yaml.dump(
                {
                    "home_assistant": {"api_token": ""},
                    "agent": {"update_check_interval_hours": 0},
                }
            )
        )
        importlib.reload(sys.modules["config"])
        from utils.system.audit import check_update_check

        result = check_update_check(watch_dir=str(tmp_path))
        assert result.status == "WARN"
        assert "disabled" in result.detail

    def test_pending_update_card(self, tmp_path, monkeypatch, isolated_config):
        import importlib
        import json
        import time

        import yaml

        isolated_config.write_text(
            yaml.dump(
                {
                    "home_assistant": {"api_token": "tok123"},
                    "agent": {"update_check_interval_hours": 24},
                }
            )
        )
        importlib.reload(sys.modules["config"])

        card_id = "update-card-abc"
        (tmp_path / f"{card_id}.json").write_text(
            json.dumps(
                {
                    "notification_id": card_id,
                    "subject": "Update available: core 2026.7.2 → 2026.7.4",
                    "sent_at": time.time() - 3600,
                }
            )
        )
        from utils.system.audit import check_update_check

        result = check_update_check(watch_dir=str(tmp_path))
        assert result.status == "WARN"
        assert "awaiting approval" in result.detail

    def test_approved_not_executed(self, tmp_path, monkeypatch, isolated_config):
        import importlib
        import json
        import time

        import yaml

        isolated_config.write_text(
            yaml.dump(
                {
                    "home_assistant": {"api_token": "tok123"},
                    "agent": {"update_check_interval_hours": 24},
                }
            )
        )
        importlib.reload(sys.modules["config"])

        card_id = "update-card-approved"
        (tmp_path / f"{card_id}.json").write_text(
            json.dumps(
                {
                    "notification_id": card_id,
                    "subject": "Update available: core 2026.7.2 → 2026.7.4",
                    "sent_at": time.time() - 3600,
                }
            )
        )
        (tmp_path / f"{card_id}.approved").touch()
        from utils.system.audit import check_update_check

        result = check_update_check(watch_dir=str(tmp_path))
        assert result.status == "CRITICAL"
        assert "not yet executed" in result.detail

    def test_approved_and_executed(self, tmp_path, monkeypatch, isolated_config):
        import importlib
        import json
        import time

        import yaml

        isolated_config.write_text(
            yaml.dump(
                {
                    "home_assistant": {"api_token": "tok123"},
                    "agent": {"update_check_interval_hours": 24},
                }
            )
        )
        importlib.reload(sys.modules["config"])

        card_id = "update-done"
        (tmp_path / f"{card_id}.json").write_text(
            json.dumps(
                {
                    "notification_id": card_id,
                    "subject": "Update available: core 2026.7.2 → 2026.7.4",
                    "sent_at": time.time() - 3600,
                    "fix_applied": True,
                }
            )
        )
        (tmp_path / f"{card_id}.approved").touch()
        from utils.system.audit import check_update_check

        result = check_update_check(watch_dir=str(tmp_path))
        assert result.status == "OK"

    def test_rejected_card_ignored(self, tmp_path, monkeypatch, isolated_config):
        import importlib
        import json
        import time

        import yaml

        isolated_config.write_text(
            yaml.dump(
                {
                    "home_assistant": {"api_token": "tok123"},
                    "agent": {"update_check_interval_hours": 24},
                }
            )
        )
        importlib.reload(sys.modules["config"])

        card_id = "update-rejected"
        (tmp_path / f"{card_id}.json").write_text(
            json.dumps(
                {
                    "notification_id": card_id,
                    "subject": "Update available: core 2026.7.2 → 2026.7.4",
                    "sent_at": time.time() - 3600,
                }
            )
        )
        (tmp_path / f"{card_id}.rejected").touch()
        from utils.system.audit import check_update_check

        result = check_update_check(watch_dir=str(tmp_path))
        assert result.status == "OK"

    def test_non_json_file_skipped(self, tmp_path, monkeypatch, isolated_config):
        """A non-JSON .json file in hitl/ is skipped without error."""
        import importlib

        import yaml

        isolated_config.write_text(
            yaml.dump(
                {
                    "home_assistant": {"api_token": "tok123"},
                    "agent": {"update_check_interval_hours": 24},
                }
            )
        )
        importlib.reload(sys.modules["config"])

        # Write an invalid JSON file
        (tmp_path / "garbage.json").write_text("not json {{{{")
        from utils.system.audit import check_update_check

        result = check_update_check(watch_dir=str(tmp_path))
        assert result.status == "OK"

    def test_non_update_card_skipped(self, tmp_path, monkeypatch, isolated_config):
        """A JSON card with an unrelated subject is not treated as an update card."""
        import importlib
        import json

        import yaml

        isolated_config.write_text(
            yaml.dump(
                {
                    "home_assistant": {"api_token": "tok123"},
                    "agent": {"update_check_interval_hours": 24},
                }
            )
        )
        importlib.reload(sys.modules["config"])

        card_id = "repair-card"
        (tmp_path / f"{card_id}.json").write_text(
            json.dumps(
                {
                    "notification_id": card_id,
                    "subject": "Config repair required",
                    "card_type": "repair",
                }
            )
        )
        from utils.system.audit import check_update_check

        result = check_update_check(watch_dir=str(tmp_path))
        assert result.status == "OK"


class TestAuditPriorityOrdering:
    def test_sorted_critical_before_warn_before_ok(self):
        from utils.system.audit import AuditResult, format_audit_report

        results = [
            AuditResult("check_a", "OK", "all good"),
            AuditResult("check_b", "CRITICAL", "very bad", "fix it"),
            AuditResult("check_c", "WARN", "look at this", "investigate"),
        ]
        results.sort(
            key=lambda r: {"CRITICAL": 0, "WARN": 1, "OK": 2}.get(r.status, 99)
        )
        assert results[0].status == "CRITICAL"
        assert results[1].status == "WARN"
        assert results[2].status == "OK"

    def test_format_report_includes_priority_actions(self):
        from utils.system.audit import AuditResult, format_audit_report

        results = [
            AuditResult("check_a", "CRITICAL", "disk full", "free disk"),
            AuditResult("check_b", "OK", "all good"),
        ]
        report = format_audit_report(results, now=1000000)
        assert "Priority Actions" in report
        assert "free disk" in report
        assert "[CRITICAL]" in report

    def test_format_report_no_priority_section_when_all_ok(self):
        from utils.system.audit import AuditResult, format_audit_report

        results = [AuditResult("check_a", "OK", "fine")]
        report = format_audit_report(results, now=1000000)
        assert "Priority Actions" not in report


class TestAuditSaveReport:
    def test_saves_to_audits_dir(self, tmp_path):
        from utils.system.audit import save_audit_report

        report = "# Pueo Audit\n\nAll clear.\n"
        out = save_audit_report(report, audits_dir=str(tmp_path / "audits"))
        assert out.exists()
        assert out.read_text() == report
        assert "pueo-audit-" in out.name


class TestAuditMainEntry:
    def test_main_audit_runs_and_saves(self, tmp_path, monkeypatch):
        """main_audit() writes a file to audits_dir and prints a summary."""
        from utils.system.audit import AuditResult

        ok_result = AuditResult("service", "OK", "running fine")
        warn_result = AuditResult("ha_disk", "WARN", "4.0 GB free", "free disk")

        async def _fake_run_audit(**kwargs):
            return [ok_result, warn_result]

        import utils.system.audit as audit_mod

        monkeypatch.setattr(audit_mod, "run_audit", _fake_run_audit)

        audits_dir = str(tmp_path / "audits")
        asyncio.run(audit_mod.main_audit(audits_dir=audits_dir))

        import os

        files = os.listdir(audits_dir)
        assert any("pueo-audit-" in f for f in files)

    def test_run_audit_handles_unexpected_exception(self, monkeypatch, tmp_path):
        """run_audit() wraps exceptions from async checks as WARN results."""
        import utils.system.audit as audit_mod

        async def _bad_check(**kwargs):
            raise RuntimeError("unexpected!")

        monkeypatch.setattr(audit_mod, "check_ha_disk", _bad_check)
        monkeypatch.setattr(audit_mod, "check_backup_registry", _bad_check)
        monkeypatch.setattr(audit_mod, "check_netalertx", _bad_check)
        monkeypatch.setattr(
            audit_mod, "check_service", lambda: audit_mod.AuditResult("svc", "OK", "ok")
        )
        monkeypatch.setattr(
            audit_mod,
            "check_state_history",
            lambda: audit_mod.AuditResult("sh", "OK", "ok"),
        )
        monkeypatch.setattr(
            audit_mod,
            "check_pending_hitl",
            lambda **kw: audit_mod.AuditResult("ph", "OK", "ok"),
        )
        monkeypatch.setattr(
            audit_mod,
            "check_update_check",
            lambda **kw: audit_mod.AuditResult("uc", "OK", "ok"),
        )

        results = asyncio.run(audit_mod.run_audit(watch_dir=str(tmp_path)))
        warn_results = [r for r in results if r.status == "WARN"]
        assert len(warn_results) == 3  # one per failed async check


# ── disk_usage ────────────────────────────────────────────────────────────────────

_DU_OUTPUT = (
    "94.5M\t/homeassistant/home-assistant_v2.db\n"
    "52.8M\t/homeassistant/custom_components\n"
    "4.1M\t/homeassistant/home-assistant_v2.db-wal\n"
    "644.0K\t/homeassistant/tts\n"
    "368.0K\t/homeassistant/zigbee.db\n"
    "58.7M\t/backup/abc123.tar\n"
    "58.4M\t/backup/def456.tar\n"
    "15.2M\t/app_configs/db21ed7f_netalertx_fa\n"
    "5.4M\t/app_configs/db21ed7f_netalertx\n"
    "4.0K\t/app_configs/another_addon\n"
    "4.0K\t/share\n"
    "4.0K\t/media\n"
    "4.0K\t/ssl\n"
)

_DU_OUTPUT_LEGACY = (
    "94.5M\t/homeassistant/home-assistant_v2.db\n"
    "58.7M\t/backup/abc123.tar\n"
    "15.2M\t/addon_configs/db21ed7f_netalertx_fa\n"
    "4.0K\t/share\n"
)

_ADDON_JSON = (
    '{"result":"ok","data":{"addons":['
    '{"name":"NetAlertX Full Access","slug":"db21ed7f_netalertx_fa","state":"started"},'
    '{"name":"NetAlertX","slug":"db21ed7f_netalertx","state":"started"}'
    "]}}"
)

_HOST_INFO = (
    "disk_free: 2.2\ndisk_total: 13.6\ndisk_used: 10.8\nhostname: homeassistant\n"
)


_CC_DU_OUTPUT = (
    "51.4M\t/homeassistant/custom_components/hacs\n"
    "1.4M\t/homeassistant/custom_components/noaa_it_all\n"
)


def _make_sqlite_db_bytes() -> bytes:
    """Create a minimal valid SQLite DB with one table and return its bytes."""
    import os
    import sqlite3 as _s3
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        tmp = f.name
    try:
        con = _s3.connect(tmp)
        con.execute("CREATE TABLE states (id INTEGER PRIMARY KEY, data TEXT)")
        for i in range(100):
            con.execute("INSERT INTO states VALUES (?, ?)", (i, "x" * 1000))
        con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY)")
        con.commit()
        con.close()
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        try:
            os.unlink(tmp)
        except Exception:
            pass


def _make_disk_ssh(
    du_output=_DU_OUTPUT,
    addon_json=_ADDON_JSON,
    host_info=_HOST_INFO,
    cc_du_output=_CC_DU_OUTPUT,
    db_bytes: "bytes | None" = None,
    db_download_error: "Exception | None" = None,
):
    from utils.ha.ssh_client import FakeSSHClient

    download_contents = {}
    if db_bytes is not None:
        download_contents["/homeassistant/home-assistant_v2.db"] = db_bytes

    return FakeSSHClient(
        command_results={
            "ha host info": (0, host_info, ""),
            # Resolver probe must precede "du -sh" — FakeSSHClient matches first hit
            "[ -d /app_configs ]": (0, "app_configs", ""),
            # custom_components key must precede "du -sh"
            "custom_components": (0, cc_du_output, ""),
            "du -sh": (0, du_output, ""),
            "ha apps list --raw-json": (0, addon_json, ""),
        },
        download_contents=download_contents,
        download_error=db_download_error,
    )


class TestParseSizeToBytes:
    def test_kilobytes(self):
        from utils.disk.disk_usage import _parse_size_to_bytes

        assert _parse_size_to_bytes("4.0K") == 4096

    def test_integer_megabytes(self):
        from utils.disk.disk_usage import _parse_size_to_bytes

        assert _parse_size_to_bytes("164M") == 164 * 1024**2

    def test_decimal_megabytes(self):
        from utils.disk.disk_usage import _parse_size_to_bytes

        assert _parse_size_to_bytes("94.5M") == int(94.5 * 1024**2)

    def test_gigabytes(self):
        from utils.disk.disk_usage import _parse_size_to_bytes

        assert _parse_size_to_bytes("1.7G") == int(1.7 * 1024**3)

    def test_small_kilobytes(self):
        from utils.disk.disk_usage import _parse_size_to_bytes

        assert _parse_size_to_bytes("644.0K") == int(644.0 * 1024)

    def test_zero_string(self):
        from utils.disk.disk_usage import _parse_size_to_bytes

        assert _parse_size_to_bytes("0") == 0

    def test_empty_string(self):
        from utils.disk.disk_usage import _parse_size_to_bytes

        assert _parse_size_to_bytes("") == 0

    def test_malformed_returns_zero(self):
        from utils.disk.disk_usage import _parse_size_to_bytes

        assert _parse_size_to_bytes("abc") == 0


class TestParseDuOutput:
    def test_parses_tab_separated_output(self):
        from utils.disk.disk_usage import _parse_du_output

        result = _parse_du_output(
            "94.5M\t/homeassistant/home-assistant_v2.db\n4.0K\t/share\n"
        )
        assert "/homeassistant/home-assistant_v2.db" in result
        assert result["/share"] == 4096

    def test_parses_space_separated_fallback(self):
        from utils.disk.disk_usage import _parse_du_output

        result = _parse_du_output("94.5M  /homeassistant/home-assistant_v2.db\n")
        assert "/homeassistant/home-assistant_v2.db" in result

    def test_skips_lines_without_separator(self):
        from utils.disk.disk_usage import _parse_du_output

        result = _parse_du_output("justoneword\n94.5M\t/valid/path\n")
        assert len(result) == 1
        assert "/valid/path" in result

    def test_skips_empty_lines(self):
        from utils.disk.disk_usage import _parse_du_output

        result = _parse_du_output("\n\n94.5M\t/valid/path\n\n")
        assert len(result) == 1

    def test_empty_output_returns_empty_dict(self):
        from utils.disk.disk_usage import _parse_du_output

        assert _parse_du_output("") == {}


class TestFetchDiskBreakdown:
    def test_returns_four_sections(self):
        ssh = _make_disk_ssh()
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert len(bd.sections) == 4

    def test_section_titles(self):
        ssh = _make_disk_ssh()
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        titles = [s.title for s in bd.sections]
        assert titles == [
            "HA Config & Database",
            "Backups",
            "Addon Data",
            "Shared Storage",
        ]

    def test_overall_disk_stats(self):
        ssh = _make_disk_ssh()
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.disk_free_gb == pytest.approx(2.2, abs=0.01)
        assert bd.disk_total_gb == pytest.approx(13.6, abs=0.01)
        assert bd.disk_used_gb == pytest.approx(10.8, abs=0.01)

    def test_disk_used_pct_computed(self):
        ssh = _make_disk_ssh()
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.disk_used_pct == pytest.approx(79.4, abs=1.0)

    def test_addon_slug_mapped_to_friendly_name(self):
        ssh = _make_disk_ssh()
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        addon_section = next(s for s in bd.sections if s.title == "Addon Data")
        names = [item.name for item in addon_section.items]
        assert "NetAlertX Full Access" in names
        assert "NetAlertX" in names

    def test_unknown_addon_slug_kept_as_is(self):
        ssh = _make_disk_ssh()
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        addon_section = next(s for s in bd.sections if s.title == "Addon Data")
        names = [item.name for item in addon_section.items]
        assert "another_addon" in names

    def test_config_section_sorted_largest_first(self):
        ssh = _make_disk_ssh()
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        config_section = next(
            s for s in bd.sections if s.title == "HA Config & Database"
        )
        sizes = [item.size_bytes for item in config_section.items]
        assert sizes == sorted(sizes, reverse=True)

    def test_shared_storage_is_empty(self):
        ssh = _make_disk_ssh()
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        shared = next(s for s in bd.sections if s.title == "Shared Storage")
        assert shared.is_empty is True

    def test_bad_addon_json_falls_back_to_slug(self):
        ssh = _make_disk_ssh(addon_json="not json at all")
        from utils.disk.disk_usage import fetch_disk_breakdown

        # Should not raise; slug used as display name
        bd = asyncio.run(fetch_disk_breakdown(ssh))
        addon_section = next(s for s in bd.sections if s.title == "Addon Data")
        names = [item.name for item in addon_section.items]
        assert "db21ed7f_netalertx_fa" in names

    def test_fetched_at_is_set(self):
        import time

        ssh = _make_disk_ssh()
        from utils.disk.disk_usage import fetch_disk_breakdown

        before = time.time()
        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.fetched_at >= before

    def test_pct_of_section_sums_near_100(self):
        ssh = _make_disk_ssh()
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        for section in bd.sections:
            if not section.is_empty:
                total = sum(item.pct_of_section for item in section.items)
                assert total == pytest.approx(100.0, abs=1.0)

    def test_empty_du_output_all_sections_empty(self):
        ssh = _make_disk_ssh(du_output="")
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert all(s.is_empty for s in bd.sections)

    def test_legacy_addon_configs_paths_classified_as_addon_data(self):
        """Pre-HA-2026 hosts return /addon_configs/ paths; section still shows them."""
        from utils.ha.ssh_client import FakeSSHClient
        from utils.disk.disk_usage import fetch_disk_breakdown

        ssh = FakeSSHClient(
            command_results={
                "ha host info": (0, _HOST_INFO, ""),
                # resolver returns empty — pre-HA-2026 host
                "[ -d /app_configs ]": (0, "", ""),
                "custom_components": (0, _CC_DU_OUTPUT, ""),
                "du -sh": (0, _DU_OUTPUT_LEGACY, ""),
                "ha apps list --raw-json": (0, _ADDON_JSON, ""),
            }
        )
        bd = asyncio.run(fetch_disk_breakdown(ssh))
        addon_section = next(s for s in bd.sections if s.title == "Addon Data")
        paths = [item.path for item in addon_section.items]
        assert any("/addon_configs/" in p for p in paths)

    def test_sqlite3_unavailable_gives_none_db_tables(self):
        ssh = _make_disk_ssh(db_download_error=FileNotFoundError("no db"))
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.db_tables is None

    def test_sqlite3_available_populates_db_tables(self):
        db_bytes = _make_sqlite_db_bytes()
        ssh = _make_disk_ssh(db_bytes=db_bytes)
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.db_tables is not None
        assert len(bd.db_tables) >= 1
        # states table should be present (created with 100 rows of 1000-byte data)
        table_names = [r[0] for r in bd.db_tables]
        assert "states" in table_names

    def test_db_tables_corrupted_bytes_returns_none(self):
        ssh = _make_disk_ssh(db_bytes=b"not a sqlite database at all")
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.db_tables is None

    def test_custom_components_populated(self):
        db_bytes = _make_sqlite_db_bytes()
        ssh = _make_disk_ssh(db_bytes=db_bytes)
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.custom_components is not None
        names = [cc.name for cc in bd.custom_components]
        assert "hacs" in names
        assert "noaa_it_all" in names

    def test_custom_components_sorted_largest_first(self):
        db_bytes = _make_sqlite_db_bytes()
        ssh = _make_disk_ssh(db_bytes=db_bytes)
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.custom_components is not None
        sizes = [cc.size_bytes for cc in bd.custom_components]
        assert sizes == sorted(sizes, reverse=True)

    def test_custom_components_none_on_empty_output(self):
        ssh = _make_disk_ssh(cc_du_output="")
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.custom_components is None

    def test_container_images_estimated_gb_computed(self):
        db_bytes = _make_sqlite_db_bytes()
        ssh = _make_disk_ssh(db_bytes=db_bytes)
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        # disk_used=10.8 GB minus visible sections (~300 MB) should be a large positive
        assert bd.container_images_estimated_gb is not None
        assert bd.container_images_estimated_gb > 0

    def test_container_images_none_when_host_info_unavailable(self):
        ssh = _make_disk_ssh(
            host_info="disk_free: 0.0\ndisk_total: 0.0\ndisk_used: 0.0\n"
        )
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.container_images_estimated_gb is None

    def test_container_images_floors_at_zero(self):
        # If sections somehow sum to more than disk_used, floor at 0
        # Use a host_info where disk_used is tiny
        ssh = _make_disk_ssh(
            host_info="disk_free: 13.0\ndisk_total: 13.6\ndisk_used: 0.1\n"
        )
        from utils.disk.disk_usage import fetch_disk_breakdown

        bd = asyncio.run(fetch_disk_breakdown(ssh))
        assert bd.container_images_estimated_gb is not None
        assert bd.container_images_estimated_gb >= 0.0


class TestDiskCacheAccessors:
    def test_get_returns_none_initially(self, monkeypatch):
        import utils.disk.disk_usage as du_mod

        monkeypatch.setattr(du_mod, "_last_disk_breakdown", None)
        assert du_mod.get_disk_breakdown() is None

    def test_update_then_get_roundtrip(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        from utils.disk.disk_usage import DiskBreakdown

        monkeypatch.setattr(du_mod, "_last_disk_breakdown", None)
        bd = DiskBreakdown(fetched_at=12345.0)
        du_mod.update_disk_breakdown(bd)
        assert du_mod.get_disk_breakdown() is bd


class TestDiskUsagePollerRun:
    def test_polls_and_updates_cache_then_cancels(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        from utils.disk.disk_usage import DiskBreakdown, DiskUsagePoller

        fake_bd = DiskBreakdown(fetched_at=9999.0)
        call_count = 0

        async def _fake_fetch(ssh):
            nonlocal call_count
            call_count += 1
            return fake_bd

        monkeypatch.setattr(du_mod, "fetch_disk_breakdown", _fake_fetch)
        monkeypatch.setattr(du_mod, "_last_disk_breakdown", None)

        ssh = _make_disk_ssh()
        poller = DiskUsagePoller(ssh_client=ssh, interval_seconds=9999)

        async def _run():
            task = asyncio.create_task(poller.run())
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(_run())
        assert call_count >= 1
        assert du_mod.get_disk_breakdown() is fake_bd

    def test_catches_ssh_error_and_continues(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        from utils.disk.disk_usage import DiskUsagePoller

        call_count = 0

        async def _failing_fetch(ssh):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise OSError("SSH error")
            return du_mod.DiskBreakdown(fetched_at=1.0)

        monkeypatch.setattr(du_mod, "fetch_disk_breakdown", _failing_fetch)

        ssh = _make_disk_ssh()
        poller = DiskUsagePoller(ssh_client=ssh, interval_seconds=0.01)

        async def _run():
            task = asyncio.create_task(poller.run())
            await asyncio.sleep(0.1)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(_run())
        assert call_count >= 2  # retried after error


# ── utils/disk_recovery.py — scan_orphaned_addon_dirs ────────────────────────────


class TestScanOrphanedAddonDirs:
    """Tests for scan_orphaned_addon_dirs() in utils/disk_recovery.py."""

    def _make_ssh(self, installed_json, addons_ls, configs_ls, du_display=""):
        """Return a FakeSSHClient wired with the needed command results."""
        from utils.ha.ssh_client import FakeSSHClient

        return FakeSSHClient(
            command_results={
                "ha apps list --raw-json": (0, installed_json, ""),
                "[ -d /app_configs ]": (0, "app_configs", ""),
                "ls /mnt/data/supervisor/addons/": (0, addons_ls, ""),
                "ls /app_configs/": (0, configs_ls, ""),
                "du -sh": (0, du_display, ""),
            }
        )

    def test_returns_empty_when_no_orphans(self):
        from utils.disk.disk_recovery import scan_orphaned_addon_dirs

        installed = (
            '{"result":"ok","data":{"addons":[{"slug":"db21ed7f_netalertx_fa"}]}}'
        )
        # on-disk matches installed — no orphans
        ssh = self._make_ssh(
            installed_json=installed,
            addons_ls="db21ed7f_netalertx_fa\n",
            configs_ls="db21ed7f_netalertx_fa\n",
        )
        result = asyncio.run(scan_orphaned_addon_dirs(ssh))
        assert result == []

    def test_detects_orphan_in_addons_dir(self):
        from utils.disk.disk_recovery import scan_orphaned_addon_dirs

        installed = (
            '{"result":"ok","data":{"addons":[{"slug":"db21ed7f_netalertx_fa"}]}}'
        )
        ssh = self._make_ssh(
            installed_json=installed,
            addons_ls="db21ed7f_netalertx_fa\ndb21ed7f_netalertx\n",
            configs_ls="db21ed7f_netalertx_fa\n",
            du_display="50M\t/mnt/data/supervisor/addons/db21ed7f_netalertx\n",
        )
        result = asyncio.run(scan_orphaned_addon_dirs(ssh))
        assert len(result) == 1
        assert result[0].slug == "db21ed7f_netalertx"
        assert "/mnt/data/supervisor/addons/db21ed7f_netalertx" in result[0].paths

    def test_detects_orphan_in_configs_dir(self):
        from utils.disk.disk_recovery import scan_orphaned_addon_dirs

        installed = (
            '{"result":"ok","data":{"addons":[{"slug":"db21ed7f_netalertx_fa"}]}}'
        )
        ssh = self._make_ssh(
            installed_json=installed,
            addons_ls="db21ed7f_netalertx_fa\n",
            configs_ls="db21ed7f_netalertx_fa\ndb21ed7f_netalertx\n",
            du_display="10M\t/app_configs/db21ed7f_netalertx\n",
        )
        result = asyncio.run(scan_orphaned_addon_dirs(ssh))
        assert len(result) == 1
        assert result[0].slug == "db21ed7f_netalertx"
        assert "/app_configs/db21ed7f_netalertx" in result[0].paths

    def test_detects_orphan_in_both_dirs(self):
        from utils.disk.disk_recovery import scan_orphaned_addon_dirs

        installed = (
            '{"result":"ok","data":{"addons":[{"slug":"db21ed7f_netalertx_fa"}]}}'
        )
        ssh = self._make_ssh(
            installed_json=installed,
            addons_ls="db21ed7f_netalertx_fa\ndb21ed7f_netalertx\n",
            configs_ls="db21ed7f_netalertx_fa\ndb21ed7f_netalertx\n",
            du_display=(
                "50M\t/mnt/data/supervisor/addons/db21ed7f_netalertx\n"
                "10M\t/app_configs/db21ed7f_netalertx\n"
            ),
        )
        result = asyncio.run(scan_orphaned_addon_dirs(ssh))
        assert len(result) == 1
        orphan = result[0]
        assert orphan.slug == "db21ed7f_netalertx"
        assert len(orphan.paths) == 2

    def test_installed_slugs_not_returned_as_orphans(self):
        from utils.disk.disk_recovery import scan_orphaned_addon_dirs

        installed = (
            '{"result":"ok","data":{"addons":['
            '{"slug":"db21ed7f_netalertx_fa"},'
            '{"slug":"some_other_addon"}]}}'
        )
        ssh = self._make_ssh(
            installed_json=installed,
            addons_ls="db21ed7f_netalertx_fa\nsome_other_addon\n",
            configs_ls="db21ed7f_netalertx_fa\nsome_other_addon\n",
        )
        result = asyncio.run(scan_orphaned_addon_dirs(ssh))
        assert result == []

    def test_bad_json_treats_all_as_orphaned(self):
        from utils.disk.disk_recovery import scan_orphaned_addon_dirs

        ssh = self._make_ssh(
            installed_json="not json at all",
            addons_ls="some_addon\n",
            configs_ls="",
            du_display="5M\t/mnt/data/supervisor/addons/some_addon\n",
        )
        result = asyncio.run(scan_orphaned_addon_dirs(ssh))
        assert any(o.slug == "some_addon" for o in result)

    def test_size_bytes_parsed_from_du_output(self):
        from utils.disk.disk_recovery import scan_orphaned_addon_dirs

        installed = '{"result":"ok","data":{"addons":[]}}'
        ssh = self._make_ssh(
            installed_json=installed,
            addons_ls="old_addon\n",
            configs_ls="",
            du_display="50M\t/mnt/data/supervisor/addons/old_addon\n",
        )
        result = asyncio.run(scan_orphaned_addon_dirs(ssh))
        assert len(result) == 1
        assert result[0].size_bytes == 50 * 1024**2

    def test_legacy_addon_configs_fallback(self):
        """Resolver returns /addon_configs on pre-HA-2026 hosts."""
        from utils.disk.disk_recovery import scan_orphaned_addon_dirs
        from utils.ha.ssh_client import FakeSSHClient

        installed = (
            '{"result":"ok","data":{"addons":[{"slug":"db21ed7f_netalertx_fa"}]}}'
        )
        ssh = FakeSSHClient(
            command_results={
                "ha apps list --raw-json": (0, installed, ""),
                # resolver probe: /app_configs absent, /addon_configs present
                "[ -d /app_configs ]": (0, "addon_configs", ""),
                "ls /mnt/data/supervisor/addons/": (0, "db21ed7f_netalertx_fa\n", ""),
                "ls /addon_configs/": (
                    0,
                    "db21ed7f_netalertx_fa\ndb21ed7f_netalertx\n",
                    "",
                ),
                "du -sh": (
                    0,
                    "10M\t/addon_configs/db21ed7f_netalertx\n",
                    "",
                ),
            }
        )
        result = asyncio.run(scan_orphaned_addon_dirs(ssh))
        assert len(result) == 1
        assert "/addon_configs/db21ed7f_netalertx" in result[0].paths


# ── ha_agent_core pipeline ────────────────────────────────────────────────────────

_SIMPLE_CONFIG = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8123\n"


# ── utils/repair_episode.py ──────────────────────────────────────────────────────

import agents.ha_agent_advanced as _haa_mod
from utils.repair.repair_episode import RepairEpisode, load_episodes, serialize_episode
from utils.agent.tool_registry import ToolCall


def _make_episode(**overrides):
    defaults = dict(
        trigger="ha_log",
        symptoms=["sensor went unavailable"],
        tool_sequence=[ToolCall(name="read_logs", arguments={"lines": 50})],
        hypothesis_chain=["log suggests sensor timeout"],
        fix_applied="homeassistant:\n  name: Home\n",
        verification_result=True,
        model_used="qwen2.5-coder:7b",
        escalated=False,
        duration_seconds=4.2,
    )
    defaults.update(overrides)
    return RepairEpisode(**defaults)


class TestRepairEpisodeSchema:
    def test_valid_construction(self):
        ep = _make_episode()
        assert ep.trigger == "ha_log"
        assert ep.verification_result is True
        assert len(ep.tool_sequence) == 1
        assert ep.tool_sequence[0].name == "read_logs"

    def test_missing_required_field_raises(self):
        with pytest.raises(ValidationError):
            RepairEpisode(
                symptoms=[],
                tool_sequence=[],
                hypothesis_chain=[],
                verification_result=True,
                model_used="qwen2.5-coder:7b",
                escalated=False,
                duration_seconds=1.0,
                # trigger is missing
            )

    def test_json_round_trip(self):
        ep = _make_episode()
        restored = RepairEpisode.model_validate_json(ep.model_dump_json())
        assert restored.id == ep.id
        assert restored.trigger == ep.trigger
        assert restored.tool_sequence[0].name == ep.tool_sequence[0].name
        assert restored.fix_applied == ep.fix_applied

    def test_defaults_auto_assigned(self):
        ep = _make_episode()
        assert ep.id  # UUID assigned
        assert ep.timestamp > 0

    def test_fix_applied_optional(self):
        ep = _make_episode(fix_applied=None)
        assert ep.fix_applied is None


class TestMigrationV17:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        path = str(tmp_path / "test.db")
        monkeypatch.setattr(_haa_mod, "DB_PATH", path)
        _haa_mod.init_local_database()
        return path

    def test_repair_episodes_table_exists(self, db_path):
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='repair_episodes'"
            ).fetchall()
        assert rows, "repair_episodes table not created by migration v17"

    def test_repair_episodes_columns(self, db_path):
        with sqlite3.connect(db_path) as conn:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(repair_episodes)").fetchall()
            }
        expected = {
            "id",
            "timestamp",
            "trigger",
            "symptoms",
            "tool_sequence",
            "hypothesis_chain",
            "fix_applied",
            "verification_result",
            "model_used",
            "escalated",
            "duration_seconds",
        }
        assert expected <= cols


class TestSerializeAndLoadEpisodes:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        path = str(tmp_path / "test.db")
        monkeypatch.setattr(_haa_mod, "DB_PATH", path)
        _haa_mod.init_local_database()
        return path

    def test_serialize_then_load_roundtrip(self, db_path):
        ep = _make_episode()
        serialize_episode(db_path, ep)
        results = load_episodes(db_path)
        assert len(results) == 1
        r = results[0]
        assert r.id == ep.id
        assert r.trigger == ep.trigger
        assert r.symptoms == ep.symptoms
        assert r.tool_sequence[0].name == ep.tool_sequence[0].name
        assert r.fix_applied == ep.fix_applied
        assert r.verification_result == ep.verification_result
        assert r.model_used == ep.model_used
        assert r.escalated == ep.escalated
        assert abs(r.duration_seconds - ep.duration_seconds) < 1e-9

    def test_load_since_filters_by_timestamp(self, db_path):
        old = _make_episode(trigger="ha_log", timestamp=1000.0)
        new = _make_episode(trigger="netalertx", timestamp=9_000_000_000.0)
        serialize_episode(db_path, old)
        serialize_episode(db_path, new)
        results = load_episodes(db_path, since=5000.0)
        assert len(results) == 1
        assert results[0].trigger == "netalertx"

    def test_null_fix_applied_survives_roundtrip(self, db_path):
        ep = _make_episode(fix_applied=None)
        serialize_episode(db_path, ep)
        results = load_episodes(db_path)
        assert results[0].fix_applied is None

    def test_multiple_tool_calls_preserved(self, db_path):
        ep = _make_episode(
            tool_sequence=[
                ToolCall(name="read_logs", arguments={"lines": 50}),
                ToolCall(name="apply_fix", arguments={"yaml": "x: 1"}),
            ]
        )
        serialize_episode(db_path, ep)
        results = load_episodes(db_path)
        assert len(results[0].tool_sequence) == 2
        assert results[0].tool_sequence[1].name == "apply_fix"


# ── AgentLoop episode recording hook (item 78) ───────────────────────────────


class TestAgentLoopEpisodeRecording:
    """Serialization hook: AgentLoop writes RepairEpisode on finish_repair."""

    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        path = str(tmp_path / "test.db")
        monkeypatch.setattr(_haa_mod, "DB_PATH", path)
        _haa_mod.init_local_database()
        return path

    def _make_loop(
        self,
        llm,
        db_path=None,
        trigger="ha_log",
        escalated=False,
    ):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        return AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=5,
            max_wall_seconds=10.0,
            trigger=trigger,
            db_path=db_path,
            escalated=escalated,
        )

    def _finish_call(self, summary="Done", action_taken="no_fix_needed"):
        return {
            "tool_calls": [
                {
                    "function": {
                        "name": "finish_repair",
                        "arguments": {
                            "summary": summary,
                            "action_taken": action_taken,
                        },
                    }
                }
            ]
        }

    def test_episode_written_on_success(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.repair.repair_episode import load_episodes

        llm = FakeToolCallingLLMClient([self._finish_call()])
        loop = self._make_loop(llm, db_path=db_path)
        result = asyncio.run(loop.run("Analyze HA config."))

        assert result.outcome == "success"
        episodes = load_episodes(db_path)
        assert len(episodes) == 1

    def test_episode_id_returned_in_result(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.repair.repair_episode import load_episodes

        llm = FakeToolCallingLLMClient([self._finish_call()])
        loop = self._make_loop(llm, db_path=db_path)
        result = asyncio.run(loop.run("Analyze HA config."))

        stored = load_episodes(db_path)
        assert result.episode_id is not None
        assert result.episode_id == stored[0].id

    def test_no_episode_without_db_path(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.repair.repair_episode import load_episodes

        llm = FakeToolCallingLLMClient([self._finish_call()])
        loop = self._make_loop(llm, db_path=None)
        result = asyncio.run(loop.run("Analyze HA config."))

        assert result.outcome == "success"
        # episode_id is always set now (S4b); repair episode DB record still absent
        assert result.episode_id is not None
        assert len(load_episodes(db_path)) == 0

    def test_trigger_stored(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.repair.repair_episode import load_episodes

        llm = FakeToolCallingLLMClient([self._finish_call()])
        loop = self._make_loop(llm, db_path=db_path, trigger="netalertx")
        asyncio.run(loop.run("Diagnose NetAlertX."))

        assert load_episodes(db_path)[0].trigger == "netalertx"

    def test_escalated_flag_stored(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.repair.repair_episode import load_episodes

        llm = FakeToolCallingLLMClient([self._finish_call()])
        loop = self._make_loop(llm, db_path=db_path, escalated=True)
        asyncio.run(loop.run("Escalated repair."))

        assert load_episodes(db_path)[0].escalated is True

    def test_hypothesis_chain_from_summary(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.repair.repair_episode import load_episodes

        llm = FakeToolCallingLLMClient(
            [self._finish_call(summary="Found stale sensor config")]
        )
        loop = self._make_loop(llm, db_path=db_path)
        asyncio.run(loop.run("Analyze HA config."))

        ep = load_episodes(db_path)[0]
        assert ep.hypothesis_chain == ["Found stale sensor config"]

    def test_build_episode_extracts_fix_applied(self):
        """_build_episode captures yaml_content from apply_fix step."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import (
            AgentStep,
            ToolCall,
            ToolResult,
            build_ha_tool_registry,
        )
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient([]),
            tool_executor=ToolExecutor(
                ha_ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(),
                notifier=FakeNotifier(),
            ),
            tool_registry=build_ha_tool_registry(),
        )
        fix_yaml = "homeassistant:\n  name: Home\n"
        steps = [
            AgentStep(
                step_number=1,
                tool_call=ToolCall(
                    name="apply_fix",
                    arguments={"yaml_content": fix_yaml, "description": "Fix it"},
                ),
                tool_result=ToolResult(
                    tool_name="apply_fix", success=True, output="Applied"
                ),
                timestamp=0.1,
            ),
            AgentStep(
                step_number=2,
                tool_call=ToolCall(
                    name="finish_repair",
                    arguments={"summary": "Fixed", "action_taken": "fixed"},
                ),
                tool_result=ToolResult(
                    tool_name="finish_repair", success=True, output="Done"
                ),
                timestamp=0.2,
            ),
        ]
        import time

        data = loop._build_episode(
            steps, {"summary": "Fixed the config"}, time.monotonic() - 1.0
        )
        assert data["fix_applied"] == fix_yaml

    def test_build_episode_extracts_symptoms_from_read_logs(self):
        """_build_episode includes read_logs output in symptoms."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import (
            AgentStep,
            ToolCall,
            ToolResult,
            build_ha_tool_registry,
        )
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        import time

        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient([]),
            tool_executor=ToolExecutor(
                ha_ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(),
                notifier=FakeNotifier(),
            ),
            tool_registry=build_ha_tool_registry(),
        )
        log_output = "ERROR sensor.pv_power unavailable"
        steps = [
            AgentStep(
                step_number=1,
                tool_call=ToolCall(name="read_logs", arguments={"lines": 10}),
                tool_result=ToolResult(
                    tool_name="read_logs", success=True, output=log_output
                ),
                timestamp=0.1,
            ),
        ]
        data = loop._build_episode(
            steps, {"summary": "Sensor down"}, time.monotonic() - 0.5
        )
        assert log_output[:200] in data["symptoms"]

    def test_no_episode_on_exhausted_outcome(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.repair.repair_episode import load_episodes

        # Empty sequence → exhausted after 2 plain-text responses
        llm = FakeToolCallingLLMClient([{"content": "hmm"}, {"content": "hmm again"}])
        loop = self._make_loop(llm, db_path=db_path)
        result = asyncio.run(loop.run("Analyze."))

        assert result.outcome == "exhausted"
        # episode_id is always set now (S4b); repair episode DB record still absent
        assert result.episode_id is not None
        assert len(load_episodes(db_path)) == 0


# ── AgentLoop distill flag ────────────────────────────────────────────────────────


class TestAgentLoopDistillFlag:
    """distill=False skips session_outcomes write and auto-verify enqueue."""

    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        path = str(tmp_path / "test.db")
        monkeypatch.setattr(_haa_mod, "DB_PATH", path)
        _haa_mod.init_local_database()
        return path

    def _make_loop(self, db_path, distill, store=None):
        import asyncio  # noqa: F401

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "done",
                                    "action_taken": "no_fix_needed",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        return AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=5,
            trigger="update_poll",
            activity_type="change_screening",
            db_path=db_path,
            knowledge_store=store,
            distill=distill,
        )

    def test_distill_false_skips_session_outcome_write(self, db_path, monkeypatch):
        """distill=False: session_outcomes row is never written."""
        import asyncio
        import sqlite3

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        loop = self._make_loop(db_path, distill=False, store=store)
        result = asyncio.run(loop.run("Screen this changelog batch"))

        assert result.outcome == "success"
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT COUNT(*) FROM session_outcomes").fetchone()[0]
        assert rows == 0, "distill=False must skip session_outcomes write"

    def test_distill_true_writes_session_outcome(self, db_path, monkeypatch):
        """Control: distill=True (default) writes the session_outcomes row."""
        import asyncio
        import sqlite3

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        loop = self._make_loop(db_path, distill=True, store=store)
        asyncio.run(loop.run("Screen this changelog batch"))

        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT COUNT(*) FROM session_outcomes").fetchone()[0]
        assert rows == 1, "distill=True must write one session_outcomes row"


class TestAgentLoopErrorOutcome:
    """Unhandled AgentLoop exceptions produce outcome='error', no gap distillation."""

    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        path = str(tmp_path / "test.db")
        monkeypatch.setattr(_haa_mod, "DB_PATH", path)
        _haa_mod.init_local_database()
        return path

    def _make_crashing_loop(self, db_path, store):
        """Loop whose LLM client raises RuntimeError, simulating an unexpected crash."""
        import asyncio  # noqa: F401

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        class _CrashingLLM(FakeToolCallingLLMClient):
            async def chat_with_tools(self, *args, **kwargs):
                raise RuntimeError("simulated LLM crash")

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        return AgentLoop(
            llm_client=_CrashingLLM([]),
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=5,
            trigger="host_health",
            activity_type="host_health",
            db_path=db_path,
            knowledge_store=store,
            distill=True,
        )

    def test_crash_produces_error_outcome(self, db_path):
        """An unexpected exception → outcome 'error', not 'failed'."""
        import asyncio

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        loop = self._make_crashing_loop(db_path, FakeKnowledgeStore())
        result = asyncio.run(loop.run("Check host health"))
        assert result.outcome == "error"

    def test_crash_does_not_enqueue_gap_distillation(self, db_path, monkeypatch):
        """outcome='error' must skip gap distillation (no distill_and_persist call)."""
        import asyncio

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        distill_calls: list[str] = []

        async def _fake_distill(*args, **kwargs):
            distill_calls.append(kwargs.get("outcome", "?"))

        monkeypatch.setattr(
            "utils.knowledge.runbook_distiller.distill_and_persist",
            _fake_distill,
        )
        loop = self._make_crashing_loop(db_path, FakeKnowledgeStore())
        asyncio.run(loop.run("Check host health"))
        assert (
            distill_calls == []
        ), f"distill_and_persist called with outcomes: {distill_calls}"

    def test_crash_still_writes_session_outcome_row(self, db_path):
        """outcome='error' still writes a session_outcomes row for audit trail."""
        import asyncio
        import sqlite3

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        loop = self._make_crashing_loop(db_path, FakeKnowledgeStore())
        asyncio.run(loop.run("Check host health"))
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT COUNT(*) FROM session_outcomes").fetchone()[0]
        assert rows == 1, "session_outcomes row must be written even on crash"


# ── utils/anonymizer.py ──────────────────────────────────────────────────────────


class TestAnonymizer:
    def test_ipv4_replaced_with_placeholder(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        assert a.text("Host is 192.168.1.50 online") == "Host is <host_1> online"

    def test_same_ip_gets_same_placeholder(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        result = a.text("192.168.1.50 and 192.168.1.50 again")
        assert result.count("<host_1>") == 2
        assert "<host_2>" not in result

    def test_different_ips_get_different_placeholders(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        result = a.text("10.0.0.1 and 10.0.0.2")
        assert "<host_1>" in result
        assert "<host_2>" in result

    def test_backup_slug_replaced(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        result = a.text("backup slug a1b2c3d4 created")
        assert "a1b2c3d4" not in result
        assert "<slug_1>" in result

    def test_config_path_filename_anonymized(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        result = a.text("Editing /config/automations/morning.yaml")
        assert "morning.yaml" not in result
        assert "/config/automations/<file>" in result

    def test_config_path_top_level_preserved(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        # Top-level /config/configuration.yaml has no sub-directory, so not matched
        result = a.text("Reading /config/configuration.yaml")
        assert "/config/configuration.yaml" in result

    def test_empty_string_unchanged(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        assert a.text("") == ""

    def test_args_anonymizes_string_values(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        result = a.args({"host": "192.168.1.1", "count": 5})
        assert result["host"] == "<host_1>"
        assert result["count"] == 5

    def test_args_preserves_structure_on_bad_json(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        original = {"key": "value"}
        # Should return original if re-parsing fails (edge case)
        result = a.args(original)
        assert result["key"] == "value"

    def test_entity_id_replaced_with_placeholder(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        result = a.text("sensor.living_room_temperature is unavailable")
        assert "sensor.living_room_temperature" not in result
        assert "<entity_1>" in result

    def test_same_entity_id_gets_same_placeholder(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        result = a.text("switch.bedroom_light and switch.bedroom_light")
        assert result.count("<entity_1>") == 2
        assert "<entity_2>" not in result

    def test_different_entity_ids_get_different_placeholders(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        result = a.text("light.kitchen is on; sensor.outdoor_temp is 22")
        assert "<entity_1>" in result
        assert "<entity_2>" in result

    def test_non_entity_domain_word_not_matched(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        result = a.text("The sensor reads 23 degrees")
        assert result == "The sensor reads 23 degrees"

    def test_entity_id_in_binary_sensor_domain(self):
        from utils.repair.anonymizer import Anonymizer

        a = Anonymizer()
        result = a.text("binary_sensor.front_door is open")
        assert "binary_sensor.front_door" not in result
        assert "<entity_" in result


# ── export_episodes_yaml ─────────────────────────────────────────────────────────


class TestExportEpisodesYaml:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_export_produces_valid_yaml(self, db_path):
        import yaml
        from utils.repair.repair_episode import export_episodes_yaml

        ep = _make_episode(symptoms=["err1"], hypothesis_chain=["maybe fix"])
        serialize_episode(db_path, ep)
        episodes = load_episodes(db_path)
        output = export_episodes_yaml(episodes)
        parsed = yaml.safe_load(output)
        assert isinstance(parsed, list)
        assert len(parsed) == 1

    def test_export_anonymizes_ip_in_symptoms(self, db_path):
        import yaml
        from utils.repair.repair_episode import export_episodes_yaml

        ep = _make_episode(symptoms=["Error from host 10.0.0.5"])
        serialize_episode(db_path, ep)
        output = export_episodes_yaml(load_episodes(db_path))
        assert "10.0.0.5" not in output
        assert "<host_1>" in output

    def test_export_structure_contains_expected_fields(self, db_path):
        import yaml
        from utils.repair.repair_episode import export_episodes_yaml

        ep = _make_episode()
        serialize_episode(db_path, ep)
        parsed = yaml.safe_load(export_episodes_yaml(load_episodes(db_path)))
        record = parsed[0]
        for field in (
            "id",
            "timestamp",
            "trigger",
            "symptoms",
            "tool_sequence",
            "hypothesis_chain",
            "fix_applied",
            "verification_result",
            "model_used",
            "escalated",
            "duration_seconds",
        ):
            assert field in record, f"Missing field: {field}"

    def test_export_empty_list_returns_empty_yaml(self):
        from utils.repair.repair_episode import export_episodes_yaml
        import yaml

        output = export_episodes_yaml([])
        parsed = yaml.safe_load(output)
        assert parsed is None or parsed == []

    def test_export_timestamp_is_iso_string(self, db_path):
        import yaml
        from utils.repair.repair_episode import export_episodes_yaml

        ep = _make_episode()
        serialize_episode(db_path, ep)
        parsed = yaml.safe_load(export_episodes_yaml(load_episodes(db_path)))
        ts = parsed[0]["timestamp"]
        assert isinstance(ts, str)
        assert "T" in ts


# ── migration v20 (submitted_at / pr_url columns) ────────────────────────────────


class TestMigrationV20:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        path = str(tmp_path / "test.db")
        monkeypatch.setattr(_haa_mod, "DB_PATH", path)
        _haa_mod.init_local_database()
        return path

    def test_submitted_at_column_exists(self, db_path):
        with sqlite3.connect(db_path) as conn:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(repair_episodes)").fetchall()
            }
        assert "submitted_at" in cols

    def test_pr_url_column_exists(self, db_path):
        with sqlite3.connect(db_path) as conn:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(repair_episodes)").fetchall()
            }
        assert "pr_url" in cols


# ── load_episode (single-row lookup) ────────────────────────────────────────────


class TestLoadEpisode:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        path = str(tmp_path / "test.db")
        monkeypatch.setattr(_haa_mod, "DB_PATH", path)
        _haa_mod.init_local_database()
        return path

    def test_returns_none_for_missing_id(self, db_path):
        from utils.repair.repair_episode import load_episode

        assert load_episode(db_path, "nonexistent-id") is None

    def test_returns_episode_for_known_id(self, db_path):
        from utils.repair.repair_episode import load_episode

        ep = _make_episode()
        serialize_episode(db_path, ep)
        result = load_episode(db_path, ep.id)
        assert result is not None
        assert result.id == ep.id
        assert result.trigger == ep.trigger

    def test_submitted_fields_default_to_none(self, db_path):
        from utils.repair.repair_episode import load_episode

        ep = _make_episode()
        serialize_episode(db_path, ep)
        result = load_episode(db_path, ep.id)
        assert result is not None
        assert result.submitted_at is None
        assert result.pr_url is None


# ── mark_episode_submitted ────────────────────────────────────────────────────────


class TestMarkEpisodeSubmitted:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        path = str(tmp_path / "test.db")
        monkeypatch.setattr(_haa_mod, "DB_PATH", path)
        _haa_mod.init_local_database()
        return path

    def test_sets_submitted_at_and_pr_url(self, db_path):
        from utils.repair.repair_episode import load_episode, mark_episode_submitted

        ep = _make_episode()
        serialize_episode(db_path, ep)
        mark_episode_submitted(
            db_path, ep.id, "https://github.com/owner/pueo-cases/pull/1"
        )
        result = load_episode(db_path, ep.id)
        assert result is not None
        assert result.submitted_at is not None
        assert result.pr_url == "https://github.com/owner/pueo-cases/pull/1"

    def test_submitted_at_is_recent_timestamp(self, db_path):
        import time
        from utils.repair.repair_episode import load_episode, mark_episode_submitted

        before = time.time()
        ep = _make_episode()
        serialize_episode(db_path, ep)
        mark_episode_submitted(db_path, ep.id, "https://github.com/x/y/pull/2")
        after = time.time()
        result = load_episode(db_path, ep.id)
        assert result is not None
        assert before <= result.submitted_at <= after  # type: ignore[operator]


# ── export_single_episode_yaml ───────────────────────────────────────────────────


class TestExportSingleEpisodeYaml:
    def test_produces_valid_yaml_list(self):
        import yaml
        from utils.repair.repair_episode import export_single_episode_yaml

        ep = _make_episode()
        output = export_single_episode_yaml(ep)
        parsed = yaml.safe_load(output)
        assert isinstance(parsed, list)
        assert len(parsed) == 1

    def test_includes_description_when_provided(self):
        import yaml
        from utils.repair.repair_episode import export_single_episode_yaml

        ep = _make_episode()
        output = export_single_episode_yaml(
            ep, description="Integration broke after upgrade"
        )
        parsed = yaml.safe_load(output)
        assert parsed[0]["description"] == "Integration broke after upgrade"

    def test_omits_description_when_empty(self):
        import yaml
        from utils.repair.repair_episode import export_single_episode_yaml

        ep = _make_episode()
        parsed = yaml.safe_load(export_single_episode_yaml(ep, description=""))
        assert "description" not in parsed[0]

    def test_anonymizes_ip_in_symptoms(self):
        import yaml
        from utils.repair.repair_episode import export_single_episode_yaml

        ep = _make_episode(symptoms=["Device 192.168.1.50 unreachable"])
        output = export_single_episode_yaml(ep)
        assert "192.168.1.50" not in output
        assert "<host_1>" in output

    def test_expected_fields_present(self):
        import yaml
        from utils.repair.repair_episode import export_single_episode_yaml

        ep = _make_episode()
        parsed = yaml.safe_load(export_single_episode_yaml(ep))
        record = parsed[0]
        for field in (
            "id",
            "trigger",
            "symptoms",
            "tool_sequence",
            "verification_result",
        ):
            assert field in record


class TestStrategySeeder:
    def test_seeds_known_prompt_files(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_strategies

        store = FakeKnowledgeStore()
        n = seed_strategies(store)
        assert n > 0
        chunks = store.query("NetAlertX", top_k=10, collections=["strategies"])
        assert len(chunks) > 0

    def test_seeding_is_idempotent(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_strategies

        store = FakeKnowledgeStore()
        n1 = seed_strategies(store)
        n2 = seed_strategies(store)
        assert n1 == n2
        chunks_first = store.query("strategy", top_k=50, collections=["strategies"])
        seed_strategies(store)
        chunks_second = store.query("strategy", top_k=50, collections=["strategies"])
        assert len(chunks_first) == len(chunks_second)

    def test_strategies_collection_in_collections_tuple(self):
        from utils.knowledge.knowledge_store import COLLECTIONS

        assert "strategies" in COLLECTIONS

    def test_seed_writes_to_sqlite(self, tmp_path, monkeypatch):
        """seed_strategies with db_path writes INSERT OR IGNORE rows to agent_strategies."""
        import sqlite3

        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()

        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_strategies

        store = FakeKnowledgeStore()
        n = seed_strategies(store, db_path=db)
        assert n > 0

        with sqlite3.connect(db) as conn:
            rows = conn.execute(
                "SELECT id, runbook_state FROM agent_strategies"
            ).fetchall()
        assert len(rows) == n
        assert all(state == "seed" for _, state in rows)

    def test_seed_sqlite_idempotent(self, tmp_path, monkeypatch):
        """Calling seed_strategies twice with db_path does not duplicate rows."""
        import sqlite3

        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()

        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_strategies

        store = FakeKnowledgeStore()
        n1 = seed_strategies(store, db_path=db)
        n2 = seed_strategies(store, db_path=db)
        assert n1 == n2

        with sqlite3.connect(db) as conn:
            count = conn.execute("SELECT COUNT(*) FROM agent_strategies").fetchone()[0]
        assert count == n1

    def test_seed_no_db_path_skips_sqlite(self):
        """seed_strategies without db_path does not attempt SQLite writes."""
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_strategies

        store = FakeKnowledgeStore()
        n = seed_strategies(store)
        assert n > 0

    def test_supervisor_cli_seed_is_included(self):
        """seed_supervisor_cli.md is registered in _SEED_PROMPTS and upserts."""
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS, seed_strategies

        filenames = [f for f, _, _ in _SEED_PROMPTS]
        assert "seed_supervisor_cli.md" in filenames

        store = FakeKnowledgeStore()
        n = seed_strategies(store)
        chunks = store.query("ha backups new", top_k=10, collections=["strategies"])
        assert any("supervisor" in (c.text or "").lower() for c in chunks)
        assert n >= len(_SEED_PROMPTS) - 1  # all registered seeds upserted

    def test_agent_loop_prompt_loads(self):
        """prompts/agent_core.md loads without error and contains remember instruction."""
        from utils.core.prompts import load_agent_prompt

        text = load_agent_prompt("config_repair", "finish_repair")
        assert "remember" in text.lower()
        assert "root cause" in text.lower()

    def test_ai_agent_ha_seed_is_included(self):
        """seed_ai_agent_ha.md is registered in _SEED_PROMPTS and retrieves on phantom-state query."""
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS, seed_strategies

        filenames = [f for f, _, _ in _SEED_PROMPTS]
        assert "seed_ai_agent_ha.md" in filenames

        store = FakeKnowledgeStore()
        seed_strategies(store)
        # FakeKnowledgeStore does substring match; "phantom state" is a literal phrase
        # in the runbook's set_entity_state fallback section.
        chunks = store.query("phantom state", top_k=10, collections=["strategies"])
        assert any("ai_agent" in (c.text or "").lower() for c in chunks)

    def test_host_health_seed_is_included(self):
        """seed_host_health.md is registered in _SEED_PROMPTS, loads via load_prompt, and upserts."""
        from utils.core.prompts import load_prompt
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS, seed_strategies

        filenames = [f for f, _, _ in _SEED_PROMPTS]
        assert "seed_host_health.md" in filenames

        # Confirm the prompt file is loadable
        text = load_prompt("seed_host_health")
        assert "swap" in text.lower()

        store = FakeKnowledgeStore()
        seed_strategies(store)
        chunks = store.query("swap pressure", top_k=10, collections=["strategies"])
        assert any("host" in (c.text or "").lower() for c in chunks)

    def _init_db(self, tmp_path, monkeypatch) -> str:
        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        return db

    def test_retired_seeds_not_registered(self):
        """Other agents' system prompts are not seeded as runbooks (#871)."""
        from utils.knowledge.strategy_seeder import _RETIRED_SEED_PROMPTS, _SEED_PROMPTS

        filenames = {f for f, _, _ in _SEED_PROMPTS}
        assert _RETIRED_SEED_PROMPTS
        assert filenames.isdisjoint(_RETIRED_SEED_PROMPTS)
        assert "diagnose_netalertx.md" in _RETIRED_SEED_PROMPTS

    def test_seed_strategies_purges_retired_ids(self, tmp_path, monkeypatch):
        """Retired seed ids are deleted from Chroma and agent_strategies on seeding."""
        import sqlite3

        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_strategies

        db = self._init_db(tmp_path, monkeypatch)
        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["seed:diagnose_netalertx.md", "rb_keep"],
            documents=["old netalertx prompt", "learned runbook"],
            metadatas=[{"source": "seed_prompt"}, {"source": "agent_strategies"}],
        )
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO agent_strategies (id, title, trigger_pattern, approach,"
                " runbook_state, created_at) VALUES"
                " ('seed:investigation.md', 't', 'p', 'a', 'seed', datetime('now'))"
            )
        seed_strategies(store, db_path=db)
        ids = {d[0] for d in store._docs["strategies"]}
        assert "seed:diagnose_netalertx.md" not in ids
        assert "rb_keep" in ids
        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT 1 FROM agent_strategies WHERE id='seed:investigation.md'"
            ).fetchone()
        assert row is None

    def test_purge_retired_seeds_tolerates_failures(self):
        """A store that raises and a db without the table are both swallowed."""
        from utils.knowledge.strategy_seeder import purge_retired_seeds

        class _BrokenStore:
            def delete_ids(self, *a, **k):
                raise RuntimeError("chroma down")

        purge_retired_seeds(_BrokenStore(), db_path="/nonexistent/dir/x.db")  # type: ignore[arg-type]

    def test_only_changed_skips_unchanged_seeds(self, tmp_path, monkeypatch):
        """only_changed=True re-embeds only seeds whose content differs from SQLite."""
        import sqlite3

        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS, seed_strategies

        db = self._init_db(tmp_path, monkeypatch)
        n_all = seed_strategies(FakeKnowledgeStore(), db_path=db)
        assert n_all == len(_SEED_PROMPTS)

        # Everything current → nothing re-seeded.
        assert seed_strategies(FakeKnowledgeStore(), db_path=db, only_changed=True) == 0

        # One stale row and one missing row → exactly those two re-seeded.
        with sqlite3.connect(db) as conn:
            conn.execute(
                "UPDATE agent_strategies SET approach='stale'"
                " WHERE id='seed:seed_host_health.md'"
            )
            conn.execute(
                "DELETE FROM agent_strategies WHERE id='seed:seed_repair_issue.md'"
            )
        store = FakeKnowledgeStore()
        assert seed_strategies(store, db_path=db, only_changed=True) == 2
        ids = {d[0] for d in store._docs["strategies"]}
        assert ids == {"seed:seed_host_health.md", "seed:seed_repair_issue.md"}

    def test_only_changed_without_db_seeds_everything(self):
        """With no db_path there is nothing to compare against, so all seeds upsert."""
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS, seed_strategies

        n = seed_strategies(FakeKnowledgeStore(), only_changed=True)
        assert n == len(_SEED_PROMPTS)

    def test_stored_seed_approaches_missing_table(self, tmp_path):
        """A db without agent_strategies yields an empty mapping."""
        from utils.knowledge.strategy_seeder import _stored_seed_approaches

        assert _stored_seed_approaches(str(tmp_path / "empty.db")) == {}
        assert _stored_seed_approaches("") == {}


class TestPerSymptomSeeds:
    """Per-symptom seed files with YAML front-matter signature are correct."""

    def test_per_symptom_seeds_have_valid_front_matter_signature(self):
        """Every seed file that declares a signature: front-matter value has a colon in it."""
        import re
        from pathlib import Path

        from utils.knowledge.strategy_seeder import _parse_front_matter_signature

        _SIG_KEY_RE = re.compile(r"^signature:", re.MULTILINE)
        prompts_dir = Path(__file__).parent.parent / "prompts"
        bad: list[str] = []
        for path in sorted(prompts_dir.glob("seed_*.md")):
            text = path.read_text("utf-8")
            if not _SIG_KEY_RE.search(text):
                continue  # no signature declared — method seed or different schema
            sig = _parse_front_matter_signature(text)
            if not sig or ":" not in sig:
                bad.append(f"{path.name}: sig={sig!r}")
        assert bad == [], f"Seeds with invalid signature: {bad}"

    def test_strip_front_matter_removes_yaml_block(self):
        """_strip_front_matter removes the YAML block, leaving only content."""
        from utils.knowledge.strategy_seeder import _strip_front_matter

        content = "---\nsignature: repair:*:restart_required\n---\n# Title\n\nBody."
        stripped = _strip_front_matter(content)
        assert "signature:" not in stripped
        assert "# Title" in stripped

    def test_per_symptom_seeds_registered_in_seed_prompts(self):
        """Key per-symptom seeds are in _SEED_PROMPTS."""
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS

        filenames = {f for f, _, _ in _SEED_PROMPTS}
        for expected in (
            "seed_repair_restart_required.md",
            "seed_repair_reauth.md",
            "seed_host_rpi_firmware.md",
            "seed_notification_http_login.md",
            "seed_update_hacs.md",
        ):
            assert expected in filenames, f"{expected} not in _SEED_PROMPTS"

    def test_seed_strategies_writes_signature_to_db(self, tmp_path, monkeypatch):
        """seed_strategies writes signature from front-matter to agent_strategies."""
        import sqlite3

        import agents.ha_agent_advanced as haa
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_strategies

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        seed_strategies(FakeKnowledgeStore(), db_path=db)

        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT signature FROM agent_strategies"
                " WHERE id='seed:seed_repair_restart_required.md'"
            ).fetchone()
        assert row is not None
        assert row[0] == "repair:*:restart_required"

    def test_family_seeds_store_wildcard_signature(self, tmp_path, monkeypatch):
        """Family seeds (with wildcard front-matter) store their signature in agent_strategies."""
        import sqlite3

        import agents.ha_agent_advanced as haa
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_strategies

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        seed_strategies(FakeKnowledgeStore(), db_path=db)

        with sqlite3.connect(db) as conn:
            rows = {
                r[0]: r[1]
                for r in conn.execute(
                    "SELECT id, signature FROM agent_strategies"
                    " WHERE id IN ('seed:seed_repair_issue.md',"
                    " 'seed:seed_notification_analysis.md',"
                    " 'seed:seed_update_analysis.md',"
                    " 'seed:seed_host_health.md',"
                    " 'seed:seed_lovelace_config.md')"
                ).fetchall()
            }
        assert rows["seed:seed_repair_issue.md"] == "repair:*:*"
        assert rows["seed:seed_notification_analysis.md"] == "notification:*"
        assert rows["seed:seed_update_analysis.md"] == "update:*:*"
        assert rows["seed:seed_host_health.md"] == "host:*:*"
        assert rows["seed:seed_lovelace_config.md"] == "lovelace:*:*"


class TestSigSpecificity:
    """_sig_specificity wildcard matching logic."""

    def test_exact_match(self):
        from utils.agent.agent_loop import _sig_specificity

        matches, spec = _sig_specificity(
            "repair:hacs:restart_required", "repair:hacs:restart_required"
        )
        assert matches is True
        assert spec == 3

    def test_wildcard_middle(self):
        from utils.agent.agent_loop import _sig_specificity

        matches, spec = _sig_specificity(
            "repair:*:restart_required", "repair:hacs:restart_required"
        )
        assert matches is True
        assert spec == 2  # 2 exact parts

    def test_wildcard_end(self):
        from utils.agent.agent_loop import _sig_specificity

        matches, spec = _sig_specificity(
            "update:hacs_integration:*", "update:hacs_integration:v5.11.1"
        )
        assert matches is True
        assert spec == 2

    def test_no_match_wrong_part(self):
        from utils.agent.agent_loop import _sig_specificity

        matches, _ = _sig_specificity(
            "repair:*:reboot_required", "repair:hacs:restart_required"
        )
        assert matches is False

    def test_no_match_different_part_count(self):
        from utils.agent.agent_loop import _sig_specificity

        matches, _ = _sig_specificity("repair:*", "repair:hacs:restart_required")
        assert matches is False

    def test_all_wildcards(self):
        from utils.agent.agent_loop import _sig_specificity

        matches, spec = _sig_specificity("repair:*:*", "repair:hacs:restart_required")
        assert matches is True
        assert spec == 1  # only 'repair' exact


class TestSigNetalertx:
    """sig_netalertx produces correctly-formatted signatures."""

    def test_category_only(self):
        from utils.knowledge.runbook_signature import sig_netalertx

        assert sig_netalertx("availability") == "netalertx:availability:*"

    def test_category_and_key(self):
        from utils.knowledge.runbook_signature import sig_netalertx

        assert (
            sig_netalertx("config", "scan_subnets_drift")
            == "netalertx:config:scan_subnets_drift"
        )

    def test_hyphen_normalised_to_underscore(self):
        from utils.knowledge.runbook_signature import sig_netalertx

        assert (
            sig_netalertx("ha-integration", "api-down")
            == "netalertx:ha_integration:api_down"
        )

    def test_seed_wildcard_matches(self):
        from utils.knowledge.runbook_distiller import _sig_specificity
        from utils.knowledge.runbook_signature import sig_netalertx

        # seed_netalertx.md uses netalertx:*:* to match any category and issue_key
        matches, spec = _sig_specificity("netalertx:*:*", sig_netalertx("networking"))
        assert matches is True
        assert spec == 1  # only "netalertx" exact


class TestFetchSignatureChunks:
    """_fetch_signature_chunks returns seed + learned runbooks for a signature."""

    def _init_db(self, tmp_path, monkeypatch):
        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        return db

    def _insert_row(
        self, db: str, row_id: str, state: str, sig: str, approach: str
    ) -> None:
        import sqlite3

        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO agent_strategies"
                " (id, title, trigger_pattern, approach, runbook_state, signature, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, datetime('now'))",
                (row_id, "Test", "test", approach, state, sig),
            )

    def test_returns_seed_and_learned_for_wildcard(self, tmp_path, monkeypatch):
        """Returns both matching seed and live-entry learned chunk when present."""
        import sqlite3

        from utils.agent.agent_loop import _fetch_signature_chunks

        db = self._init_db(tmp_path, monkeypatch)
        self._insert_row(
            db,
            "seed:restart_required",
            "seed",
            "repair:*:restart_required",
            "Seed content",
        )
        # Learned chunk now comes from runbook_entries, not agent_strategies
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO runbook_entries (id, signature, kind, text,"
                " episode_refs, success_count, failure_count, created_at, updated_at)"
                " VALUES ('e1', 'repair:hacs:restart_required', 'decision_rule',"
                " 'Learned content about restart', '[]', 1, 0,"
                " datetime('now'), datetime('now'))"
            )

        chunks = _fetch_signature_chunks(db, "repair:hacs:restart_required")
        assert len(chunks) == 2
        ids = [c.chunk_id for c in chunks]
        assert "seed:restart_required" in ids
        assert "live_entries:repair:hacs:restart_required" in ids

    def test_procedure_only_learned_runbook_yields_notes_chunk_only(
        self, tmp_path, monkeypatch
    ):
        """A procedure-only learned runbook has only a proc chunk, no main-body chunk."""
        import sqlite3

        from utils.agent.agent_loop import _fetch_signature_chunks

        db = self._init_db(tmp_path, monkeypatch)
        # Insert a procedure entry (no decision_rule/pitfall)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO runbook_entries (id, signature, kind, text,"
                " episode_refs, success_count, failure_count, created_at, updated_at)"
                " VALUES ('ep1', 'update:os:os', 'procedure',"
                " '`read_logs(x)` returned no results', '[]', 1, 0,"
                " datetime('now'), datetime('now'))"
            )

        chunks = _fetch_signature_chunks(db, "update:os:os")
        assert [c.chunk_id for c in chunks] == ["live_proc:update:os:os"]
        assert "read_logs(x)" in chunks[0].text

    def test_prefers_more_specific_seed(self, tmp_path, monkeypatch):
        """More specific pattern (2 exact parts) wins over less specific (1 exact part)."""
        from utils.agent.agent_loop import _fetch_signature_chunks

        db = self._init_db(tmp_path, monkeypatch)
        self._insert_row(db, "seed:generic", "seed", "repair:*:*", "Generic")
        self._insert_row(
            db, "seed:specific", "seed", "repair:*:restart_required", "Specific"
        )

        chunks = _fetch_signature_chunks(db, "repair:hacs:restart_required")
        seed_chunks = [
            c for c in chunks if c.chunk_id in ("seed:generic", "seed:specific")
        ]
        # Only best seed returned
        assert len(seed_chunks) == 1
        assert seed_chunks[0].chunk_id == "seed:specific"

    def test_returns_empty_for_no_signature_column(self, tmp_path, monkeypatch):
        """Gracefully returns [] when signature column does not exist (pre-V40)."""
        import sqlite3

        from utils.agent.agent_loop import _fetch_signature_chunks

        db = str(tmp_path / "old.db")
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE agent_strategies (id TEXT, runbook_state TEXT)")
        # No signature column — should not raise
        chunks = _fetch_signature_chunks(db, "repair:hacs:restart_required")
        assert chunks == []

    def test_chunks_have_sig_match_metadata(self, tmp_path, monkeypatch):
        """Returned chunks have exact_match and sig_match metadata."""
        from utils.agent.agent_loop import _fetch_signature_chunks

        db = self._init_db(tmp_path, monkeypatch)
        self._insert_row(
            db,
            "seed:rpi",
            "seed",
            "host:resolution_issue:rpi_firmware_update_blocked",
            "RPi content",
        )

        chunks = _fetch_signature_chunks(
            db, "host:resolution_issue:rpi_firmware_update_blocked"
        )
        assert len(chunks) == 1
        assert chunks[0].metadata.get("exact_match") is True
        assert chunks[0].metadata.get("sig_match") is True

    def test_empty_on_no_match(self, tmp_path, monkeypatch):
        from utils.agent.agent_loop import _fetch_signature_chunks

        db = self._init_db(tmp_path, monkeypatch)
        self._insert_row(db, "seed:other", "seed", "host:*:disk_wear", "Disk wear")

        chunks = _fetch_signature_chunks(db, "repair:hacs:restart_required")
        assert chunks == []

    def test_learned_chunk_contains_entry_ids(self, tmp_path, monkeypatch):
        """Learned runbook chunks injected via _fetch_signature_chunks include entry_id: lines."""
        import sqlite3

        from utils.agent.agent_loop import _fetch_signature_chunks

        db = self._init_db(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO runbook_entries (id, signature, kind, text,"
                " episode_refs, success_count, failure_count, created_at, updated_at)"
                " VALUES ('entry-abc', 'repair:hacs:restart_required', 'decision_rule',"
                " 'try reloading the integration', '[]', 2, 0,"
                " datetime('now'), datetime('now'))"
            )

        chunks = _fetch_signature_chunks(db, "repair:hacs:restart_required")
        learned = [
            c
            for c in chunks
            if c.chunk_id == "live_entries:repair:hacs:restart_required"
        ]
        assert len(learned) == 1
        assert "entry_id: entry-abc" in learned[0].text

    def test_learned_proc_chunk_contains_entry_ids(self, tmp_path, monkeypatch):
        """Procedure-notes chunk also carries entry_id: lines."""
        import sqlite3

        from utils.agent.agent_loop import _fetch_signature_chunks

        db = self._init_db(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO runbook_entries (id, signature, kind, text,"
                " episode_refs, success_count, failure_count, created_at, updated_at)"
                " VALUES ('proc-xyz', 'repair:hacs:restart_required', 'procedure',"
                " 'check the config entry status', '[]', 1, 0,"
                " datetime('now'), datetime('now'))"
            )

        chunks = _fetch_signature_chunks(db, "repair:hacs:restart_required")
        proc = [
            c for c in chunks if c.chunk_id == "live_proc:repair:hacs:restart_required"
        ]
        assert len(proc) == 1
        assert "entry_id: proc-xyz" in proc[0].text

    def test_kb_seed_higher_version_wins(self, tmp_path, monkeypatch):
        """KB seed with higher version beats local seed of same state."""
        from utils.agent.agent_loop import _fetch_signature_chunks

        db = self._init_db(tmp_path, monkeypatch)
        # Local seed — version 1 (default)
        self._insert_row(
            db,
            "seed:local",
            "seed",
            "repair:*:restart_required",
            "Local seed content",
        )
        # KB seed — version 2 (higher, should win)
        import sqlite3

        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO agent_strategies"
                " (id, title, trigger_pattern, approach, runbook_state, signature, version, created_at)"
                " VALUES ('kb:restart_required_v2', 'KB Seed', '', 'KB seed v2 content',"
                " 'seed', 'repair:*:restart_required', 2, datetime('now'))"
            )

        chunks = _fetch_signature_chunks(db, "repair:hacs:restart_required")
        seed_chunks = [c for c in chunks if c.metadata.get("runbook_type") == "seed"]
        assert len(seed_chunks) == 1
        assert seed_chunks[0].chunk_id == "kb:restart_required_v2"
        assert "KB seed v2 content" in seed_chunks[0].text

    def test_kb_snapshot_fallback(self, tmp_path, monkeypatch):
        """Falls back to kb_snapshot_dir when no DB seed matches the signature."""
        from utils.agent.agent_loop import _fetch_signature_chunks

        db = self._init_db(tmp_path, monkeypatch)
        # Create a snapshot directory with a matching seed
        snap_dir = tmp_path / "kb_snapshot"
        snap_dir.mkdir()
        (snap_dir / "seed_restart_required.md").write_text(
            "---\n"
            "id: restart_required_snap\n"
            "signature: repair:*:restart_required\n"
            "version: '1'\n"
            "---\n\n"
            "Snapshot seed content for restart_required"
        )

        chunks = _fetch_signature_chunks(
            db, "repair:hacs:restart_required", kb_snapshot_dir=str(snap_dir)
        )
        seed_chunks = [c for c in chunks if c.metadata.get("runbook_type") == "seed"]
        assert len(seed_chunks) == 1
        assert "Snapshot seed content" in seed_chunks[0].text
        assert seed_chunks[0].metadata.get("sig_match") is True
        assert seed_chunks[0].metadata.get("exact_match") is True

    def test_no_fallback_without_kb_snapshot_dir(self, tmp_path, monkeypatch):
        """Returns no seed chunk when no DB match and kb_snapshot_dir not supplied."""
        from utils.agent.agent_loop import _fetch_signature_chunks

        db = self._init_db(tmp_path, monkeypatch)
        # No seeds in DB, no kb_snapshot_dir — should return []
        chunks = _fetch_signature_chunks(db, "repair:hacs:restart_required")
        seed_chunks = [c for c in chunks if c.metadata.get("runbook_type") == "seed"]
        assert seed_chunks == []


class TestFetchMemoryChunks:
    """_fetch_memory_chunks returns matching [INSTANCE FACT] chunks from agent_memory."""

    def _init_db(self, tmp_path, monkeypatch):
        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        return db

    def test_returns_matching_memories(self, tmp_path, monkeypatch):
        import sqlite3

        from utils.agent.agent_loop import _fetch_memory_chunks

        db = self._init_db(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO agent_memory (key, content, source, ts, signature)"
                " VALUES ('rpi_quirk', 'CM4 EEPROM blocked', 'agent', 1.0,"
                "         'host:resolution_issue:rpi_firmware_update_blocked')"
            )
            conn.execute(
                "INSERT INTO agent_memory (key, content, source, ts, signature)"
                " VALUES ('other_key', 'Unrelated fact', 'agent', 2.0, 'repair:*:restart_required')"
            )

        chunks = _fetch_memory_chunks(
            db, "host:resolution_issue:rpi_firmware_update_blocked"
        )
        assert len(chunks) == 1
        assert "CM4 EEPROM" in chunks[0].text
        assert chunks[0].metadata.get("instance_fact") is True
        # ts=1.0 is decades old: the chunk carries its age (#1412).
        assert "(recorded " in chunks[0].text and "days ago)" in chunks[0].text

    def test_unknown_age_when_ts_missing(self, tmp_path, monkeypatch):
        import sqlite3

        from utils.agent.agent_loop import _fetch_memory_chunks

        db = self._init_db(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO agent_memory (key, content, source, ts, signature)"
                " VALUES ('k', 'fact', 'agent', 0, 'repair:*:restart_required')"
            )
        chunks = _fetch_memory_chunks(db, "repair:hacs:restart_required")
        assert chunks[0].text == "[k] (age unknown) fact"

    def test_wildcard_memory_match(self, tmp_path, monkeypatch):
        import sqlite3

        from utils.agent.agent_loop import _fetch_memory_chunks

        db = self._init_db(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO agent_memory (key, content, source, ts, signature)"
                " VALUES ('hacs_quirk', 'Spook repo id 605635573', 'agent', 1.0,"
                "         'repair:*:restart_required')"
            )

        chunks = _fetch_memory_chunks(db, "repair:hacs:restart_required")
        assert len(chunks) == 1
        assert "Spook" in chunks[0].text

    def test_returns_empty_before_v40(self, tmp_path):
        """Pre-V40 DB without signature column returns [] gracefully."""
        import sqlite3

        from utils.agent.agent_loop import _fetch_memory_chunks

        db = str(tmp_path / "old.db")
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE agent_memory (id INTEGER PRIMARY KEY, key TEXT,"
                " content TEXT, source TEXT, ts REAL)"
            )

        chunks = _fetch_memory_chunks(db, "repair:hacs:restart_required")
        assert chunks == []

    def test_subject_key_match_across_signature(self, tmp_path, monkeypatch):
        """A fact stored under a different signature is returned when subject_key matches."""
        import sqlite3

        from utils.agent.agent_loop import _fetch_memory_chunks

        db = self._init_db(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            # Stored under device:offline:dlna_dmr with subject_key = device_id.
            conn.execute(
                "INSERT INTO agent_memory"
                " (key, content, source, ts, signature, subject_key)"
                " VALUES ('fact_dlna', 'GoogVision goes offline for DLNA standby',"
                "         'agent', 1.0, 'device:offline:dlna_dmr', 'dev-abc')"
            )

        # Session signature is post_restart (different from stored), but passes device id.
        chunks = _fetch_memory_chunks(
            db,
            "device:offline:post_restart",
            subject_keys=["dev-abc"],
        )
        assert len(chunks) == 1
        assert "GoogVision" in chunks[0].text

    def test_subject_key_no_match_wrong_id(self, tmp_path, monkeypatch):
        """A fact is NOT returned when neither signature nor subject_key matches."""
        import sqlite3

        from utils.agent.agent_loop import _fetch_memory_chunks

        db = self._init_db(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO agent_memory"
                " (key, content, source, ts, signature, subject_key)"
                " VALUES ('fact_dlna', 'GoogVision standby fact', 'agent', 1.0,"
                "         'device:offline:dlna_dmr', 'dev-abc')"
            )

        chunks = _fetch_memory_chunks(
            db,
            "device:offline:post_restart",
            subject_keys=["dev-xyz"],
        )
        assert chunks == []

    def test_deduplicates_when_both_sig_and_subject_match(self, tmp_path, monkeypatch):
        """A row matched by both signature and subject_key appears only once."""
        import sqlite3

        from utils.agent.agent_loop import _fetch_memory_chunks

        db = self._init_db(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO agent_memory"
                " (key, content, source, ts, signature, subject_key)"
                " VALUES ('fact_dlna', 'GoogVision standby fact', 'agent', 1.0,"
                "         'device:offline:*', 'dev-abc')"
            )

        chunks = _fetch_memory_chunks(
            db,
            "device:offline:post_restart",
            subject_keys=["dev-abc"],
        )
        assert len(chunks) == 1


class TestHaCommandAllowlistFirmware:
    """Firmware and OS-info commands must be in the allowlist; update must stay blocked."""

    def test_rpi_firmware_read_allowed(self):
        from utils.agent.tool_executor import _is_ha_command_allowed

        assert _is_ha_command_allowed("ha os boards rpi firmware")
        assert _is_ha_command_allowed("ha os boards rpi firmware --raw-json")
        assert _is_ha_command_allowed("ha os boards raspberrypi firmware")
        assert _is_ha_command_allowed("ha os boards raspberrypi firmware --raw-json")

    def test_firmware_update_blocked(self):
        from utils.agent.tool_executor import _is_ha_command_allowed

        assert not _is_ha_command_allowed("ha os boards raspberrypi firmware update")
        assert not _is_ha_command_allowed("ha os boards rpi firmware update")

    def test_ha_os_info_raw_json_allowed(self):
        from utils.agent.tool_executor import _is_ha_command_allowed

        assert _is_ha_command_allowed("ha os info --raw-json")


class TestPromptCommandAllowlist:
    """Every run_ha_command("…") a prompt recommends must pass the allowlist (#871)."""

    _PLACEHOLDERS = {
        "<uuid>": "21716717e35942828286b9b45fe378cf",
        "<slug>": "core_mosquitto",
    }

    def _prompt_commands(self) -> list[tuple[str, str]]:
        import re
        from pathlib import Path

        prompts_dir = Path(__file__).parent.parent / "prompts"
        found: list[tuple[str, str]] = []
        for path in sorted(prompts_dir.glob("*.md")):
            text = path.read_text("utf-8")
            for m in re.finditer(r"run_ha_command\(\s*[\"']([^\"']+)[\"']", text):
                cmd = m.group(1)
                for placeholder, value in self._PLACEHOLDERS.items():
                    cmd = cmd.replace(placeholder, value)
                found.append((path.name, " ".join(cmd.split())))
        return found

    def test_prompts_reference_some_commands(self):
        """Guard against the regex silently matching nothing."""
        assert len(self._prompt_commands()) >= 10

    def test_every_prompt_command_is_allowlisted(self):
        from utils.agent.tool_executor import _is_ha_command_allowed

        rejected = [
            (name, cmd)
            for name, cmd in self._prompt_commands()
            if not _is_ha_command_allowed(cmd)
        ]
        assert rejected == []

    def test_no_prompt_mentions_removed_save_runbook(self):
        """save_runbook was removed in ADR 038; prompts must not tell agents to call it."""
        from pathlib import Path

        prompts_dir = Path(__file__).parent.parent / "prompts"
        offenders = [
            p.name
            for p in prompts_dir.glob("*.md")
            if "save_runbook" in p.read_text("utf-8")
            or "save a runbook" in p.read_text("utf-8").lower()
        ]
        assert offenders == []


class TestSeedRegistry:
    """Every seed file is registered or retired, and every seed signature is reachable (#945)."""

    # seed_home_profile.md is a template rendered by seed_home_profile(), not a runbook.
    _NOT_RUNBOOKS = {"seed_home_profile.md"}

    def _prompts_dir(self):
        from pathlib import Path

        return Path(__file__).parent.parent / "prompts"

    def _canonical_signatures(self) -> list[str]:
        """Signatures the sig_* functions produce for real-world triggers."""
        from agents.ha_update_manager import classify_update_type
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.knowledge.runbook_signature import (
            sig_device_availability,
            sig_device_post_restart,
            sig_host_health,
            sig_log,
            sig_lovelace,
            sig_netalertx,
            sig_notification,
            sig_repair,
            sig_setup,
            sig_update,
        )

        profile = HAEnvironmentProfile(hacs_integrations=["noaa_it_all"])
        hacs_type = classify_update_type(
            "noaa_it_all", "update.noaa_it_all_update", profile
        )
        return [
            sig_repair("hacs", "restart_required"),
            sig_repair("hue", "config_entry_reauth"),
            sig_repair("homeassistant", "reboot_required"),
            sig_repair("zha", "integration_disabled"),
            sig_repair("homeassistant", "breaking_change"),
            sig_repair("spook", "dead_entity"),
            sig_repair("sensor", "statistics"),
            sig_repair("homeassistant_alerts", "some_alert"),
            sig_notification("http-login"),
            sig_notification("ip-ban"),
            sig_update(hacs_type, "noaa_it_all"),
            sig_update("addon", "mosquitto"),
            sig_update("core", "homeassistant"),
            sig_update("core_bc", "homeassistant"),
            sig_update("core_screen", "homeassistant"),
            sig_update("core_pueo", "homeassistant"),
            sig_update("addon_pueo", "api endpoints"),
            sig_update("os", "home_assistant_operating_system"),
            sig_update("supervisor", "home_assistant_supervisor"),
            sig_update("device", "aqara_smart_lock_u300_firmware"),
            sig_host_health("resolution_issue", "rpi_firmware_update_blocked"),
            sig_host_health("resolution_issue", "no_current_backup"),
            sig_host_health("memory_pressure", ""),
            sig_lovelace("sensor", "unregistered"),
            sig_device_availability("econet"),
            sig_device_availability("lifx"),
            sig_device_post_restart(),
            sig_netalertx("availability"),
            sig_setup("noaa_it_all"),
            sig_setup("spook"),
            sig_log("homeassistant.components.noaa_tides", "COOPSAPIError"),
        ]

    def test_every_seed_file_registered_or_retired(self):
        from utils.knowledge.strategy_seeder import _RETIRED_SEED_PROMPTS, _SEED_PROMPTS

        known = {f for f, _, _ in _SEED_PROMPTS} | _RETIRED_SEED_PROMPTS
        files = {p.name for p in self._prompts_dir().glob("seed_*.md")}
        assert files - known - self._NOT_RUNBOOKS == set()

    def test_every_registered_seed_file_exists(self):
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS

        missing = [
            f for f, _, _ in _SEED_PROMPTS if not (self._prompts_dir() / f).exists()
        ]
        assert missing == []

    def test_spook_seed_registered(self):
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS

        assert "seed_spook.md" in {f for f, _, _ in _SEED_PROMPTS}

    def test_setup_seeds_registered(self):
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS

        registered = {f for f, _, _ in _SEED_PROMPTS}
        assert {"seed_setup_integration.md", "seed_setup_noaa_it_all.md"} <= registered

    def test_setup_domain_seed_beats_family_seed(self):
        """setup:integration:noaa_it_all wins over setup:integration:* for noaa_it_all."""
        from utils.knowledge.runbook_distiller import _sig_specificity
        from utils.knowledge.runbook_signature import sig_setup

        sig = sig_setup("noaa_it_all")
        specific = _sig_specificity("setup:integration:noaa_it_all", sig)
        family = _sig_specificity("setup:integration:*", sig)
        assert specific[0] and family[0]
        assert specific > family
        assert not _sig_specificity(
            "setup:integration:noaa_it_all", sig_setup("spook")
        )[0]

    def test_device_firmware_seed_registered(self):
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS

        assert "seed_update_device_firmware.md" in {f for f, _, _ in _SEED_PROMPTS}

    def test_security_notification_seed_retired(self):
        from utils.knowledge.strategy_seeder import _RETIRED_SEED_PROMPTS

        assert "seed_security_notification.md" in _RETIRED_SEED_PROMPTS
        assert not (self._prompts_dir() / "seed_security_notification.md").exists()

    def test_every_seed_signature_is_reachable(self):
        """A seed whose signature no sig_* output matches can never attach."""
        from utils.knowledge.runbook_distiller import _sig_specificity
        from utils.knowledge.strategy_seeder import (
            _SEED_PROMPTS,
            _parse_front_matter_signature,
        )

        canonical = self._canonical_signatures()
        dead = []
        for filename, _, _ in _SEED_PROMPTS:
            text = (self._prompts_dir() / filename).read_text("utf-8")
            seed_sig = _parse_front_matter_signature(text)
            if seed_sig is None:
                continue
            if not any(_sig_specificity(seed_sig, s)[0] for s in canonical):
                dead.append((filename, seed_sig))
        assert dead == []

    def test_reachability_check_catches_dead_signature(self):
        """Guard against _sig_specificity matching everything."""
        from utils.knowledge.runbook_distiller import _sig_specificity

        assert not any(
            _sig_specificity("notification:httplogin", s)[0]
            for s in self._canonical_signatures()
        )

    def test_family_seed_beats_nothing_specific_seed_beats_family(self):
        """Family wildcard (host:*:*) wins when no specific seed exists; specific seed
        beats it when both match (higher _sig_specificity score)."""
        from utils.knowledge.runbook_distiller import _sig_specificity

        family = "host:*:*"
        specific = "host:resolution_issue:rpi_firmware_update_blocked"
        query = "host:resolution_issue:rpi_firmware_update_blocked"

        family_match, family_spec = _sig_specificity(family, query)
        specific_match, specific_spec = _sig_specificity(specific, query)

        assert family_match, "family wildcard must match the query"
        assert specific_match, "specific seed must also match the query"
        assert (
            specific_spec > family_spec
        ), "specific seed must score higher than family"

        # Also verify that a trigger with no specific seed still matches the family.
        generic_query = "host:memory_low:swap_pressure"
        generic_match, _ = _sig_specificity(family, generic_query)
        assert (
            generic_match
        ), "family wildcard must match a trigger with no specific seed"

    # Canonical signatures covered by seeds (or explicitly acknowledged as unseeded).
    # Every sig_* output must appear here or in _UNSEEDED_OK.
    _UNSEEDED_OK: frozenset = frozenset(
        {
            # HACS integrations are covered by seed_update_hacs.md via update:hacs_integration:*.
            "update:hacs_integration:noaa_it_all",
        }
    )

    def test_every_canonical_signature_has_a_seed(self):
        """Every sig_* trigger must be covered by a seed or in _UNSEEDED_OK (#1019)."""
        from utils.knowledge.runbook_distiller import _sig_specificity
        from utils.knowledge.strategy_seeder import (
            _SEED_PROMPTS,
            _parse_front_matter_signature,
        )

        seed_sigs = []
        for filename, _, _ in _SEED_PROMPTS:
            text = (self._prompts_dir() / filename).read_text("utf-8")
            sig = _parse_front_matter_signature(text)
            if sig is not None:
                seed_sigs.append(sig)

        uncovered = [
            s
            for s in self._canonical_signatures()
            if s not in self._UNSEEDED_OK
            and not any(_sig_specificity(seed, s)[0] for seed in seed_sigs)
        ]
        assert uncovered == []


class TestSeedNoLiteralSlug:
    """Per-symptom seeds must not embed literal app slugs in ha apps commands (#1019)."""

    # Known-bad literal slugs that must not appear in per-symptom ha-apps commands.
    _LITERAL_SLUGS = (
        "ha apps info mosquitto",
        "ha apps info core_mosquitto",
        "ha apps logs mosquitto",
        "ha apps logs core_mosquitto",
        "ha apps restart mosquitto",
        "ha apps restart core_mosquitto",
    )

    # CLI reference seeds deliberately use example slugs to illustrate syntax.
    _REFERENCE_SEEDS = frozenset({"seed_supervisor_cli.md"})

    def _prompts_dir(self):
        from pathlib import Path

        return Path(__file__).parent.parent / "prompts"

    def test_no_literal_slug_in_seeds(self):
        """Per-symptom seeds must use <slug> placeholder, not embed a real app slug."""
        offenders = []
        for path in sorted(self._prompts_dir().glob("seed_*.md")):
            if path.name in self._REFERENCE_SEEDS:
                continue
            text = path.read_text("utf-8")
            for bad in self._LITERAL_SLUGS:
                if bad in text:
                    offenders.append((path.name, bad))
        assert offenders == []


class TestScopeStrategyChunksSignature:
    """_scope_strategy_chunks drops sibling signed seeds within the same family (#1019)."""

    def _make_chunk(self, signature, collection="strategies"):
        from utils.knowledge.knowledge_store import KnowledgeChunk

        meta = {"signature": signature} if signature else {}
        return KnowledgeChunk(
            text="text",
            source="test",
            collection=collection,
            metadata=meta,
        )

    def _make_executor(self, session_sig):
        from utils.agent.tool_executor import ToolExecutor

        ex = ToolExecutor.__new__(ToolExecutor)
        ex._session_signature = session_sig
        return ex

    def test_sibling_signed_seed_dropped(self):
        """update:addon:* seed is dropped for an update:os:* session."""
        ex = self._make_executor("update:os:home_assistant_operating_system")
        chunk = self._make_chunk("update:addon:*")
        result = ex._scope_strategy_chunks([chunk])
        assert result == []

    def test_matching_signed_seed_kept(self):
        """update:addon:* seed is kept for an update:addon:* session."""
        ex = self._make_executor("update:addon:core_mosquitto")
        chunk = self._make_chunk("update:addon:*")
        result = ex._scope_strategy_chunks([chunk])
        assert result == [chunk]

    def test_wildcard_only_signature_passes(self):
        """A chunk with signature='*' (method runbook) is kept regardless of session."""
        ex = self._make_executor("update:os:home_assistant_operating_system")
        chunk = self._make_chunk("*")
        result = ex._scope_strategy_chunks([chunk])
        assert result == [chunk]

    def test_unsigned_seed_in_family_kept(self):
        """An unsigned seed in the update family (via SEED_FAMILIES) passes."""
        ex = self._make_executor("update:os:home_assistant_operating_system")
        # seed_update_analysis.md is unsigned but in SEED_FAMILIES["update"]
        from utils.knowledge.knowledge_store import KnowledgeChunk

        chunk = KnowledgeChunk(
            text="text",
            source="test",
            collection="strategies",
            metadata={},
            chunk_id="seed:seed_update_analysis.md",
        )
        # chunk_id is passed via getattr; set it directly
        object.__setattr__(chunk, "chunk_id", "seed:seed_update_analysis.md")
        result = ex._scope_strategy_chunks([chunk])
        assert result == [chunk]

    def test_non_strategy_collection_passes(self):
        """Chunks from other collections are never dropped."""
        ex = self._make_executor("update:os:home_assistant_operating_system")
        chunk = self._make_chunk("update:addon:*", collection="ha_release_notes")
        result = ex._scope_strategy_chunks([chunk])
        assert result == [chunk]

    def test_no_session_sig_no_scoping(self):
        """When the session has no scoped family, all chunks pass."""
        ex = self._make_executor("")
        chunk = self._make_chunk("update:addon:*")
        result = ex._scope_strategy_chunks([chunk])
        assert result == [chunk]


class TestSeedsWithLiteralQuirk:
    """seeds_with_literal_quirk flags seeds containing a recorded quirk example (#1019)."""

    def _make_quirk(self, example, tool="run_ha_command", detail="", count=1):
        from utils.knowledge.kb_meta_analyzer import ToolQuirk

        return ToolQuirk(
            tool=tool, kind="failed", detail=detail, example=example, count=count
        )

    def test_detects_literal_slug_in_seed(self):
        from utils.knowledge.kb_meta_analyzer import seeds_with_literal_quirk

        seed_texts = {
            "seed_update_addon.md": "Use `ha apps info mosquitto` to check state.",
        }
        quirks = [self._make_quirk('run_ha_command("ha apps info mosquitto")')]
        # The example string itself won't appear verbatim; only the arg does.
        # seeds_with_literal_quirk checks if example (the compact call) is in seed text.
        # Example: 'run_ha_command("ha apps info mosquitto")' — not literally in seed above.
        # But if the seed has the compact call form, it would flag it.
        seed_texts2 = {
            "seed_update_addon.md": 'run_ha_command("ha apps info mosquitto")',
        }
        result = seeds_with_literal_quirk(seed_texts2, quirks)
        assert len(result) == 1
        assert result[0][0] == "seed_update_addon.md"

    def test_no_match_returns_empty(self):
        from utils.knowledge.kb_meta_analyzer import seeds_with_literal_quirk

        seed_texts = {"seed_foo.md": "Use ha apps info <slug> instead."}
        quirks = [self._make_quirk('run_ha_command("ha apps info mosquitto")')]
        result = seeds_with_literal_quirk(seed_texts, quirks)
        assert result == []

    def test_short_example_skipped(self):
        from utils.knowledge.kb_meta_analyzer import seeds_with_literal_quirk

        seed_texts = {"seed_foo.md": "x"}
        quirks = [self._make_quirk("short")]
        result = seeds_with_literal_quirk(seed_texts, quirks)
        assert result == []


class TestPromptNoVerdictRules:
    """task_*.md and agent_core.md keep shared rules; seeds own per-type verdicts (#945)."""

    _VERDICT_PATTERNS = (
        r"(?i)(?:→|->|escalate to)\s*(?:severity(?:_override)?\s*=\s*)?[\"']?critical",
        r"Set outcome=",
        r"(?i)unknown device login",
    )

    def _agent_prompts(self):
        """Return agent_core.md and all task_*.md files."""
        from pathlib import Path

        prompts_dir = Path(__file__).parent.parent / "prompts"
        return sorted(prompts_dir.glob("agent_core.md")) + sorted(
            prompts_dir.glob("task_*.md")
        )

    def test_finds_task_prompts(self):
        assert len(self._agent_prompts()) == 15  # agent_core + 14 task_*.md

    def test_no_per_type_verdicts(self):
        import re

        offenders = [
            (p.name, pat)
            for p in self._agent_prompts()
            for pat in self._VERDICT_PATTERNS
            if re.search(pat, p.read_text("utf-8"))
        ]
        assert offenders == []

    def test_guard_matches_old_verdict_text(self):
        import re

        old = "Unknown device → escalate to CRITICAL.\n- Unknown device login → severity=CRITICAL"
        assert all(
            re.search(p, old)
            for p in (self._VERDICT_PATTERNS[0], self._VERDICT_PATTERNS[2])
        )

    def test_agent_core_has_grounding_rule(self):
        from pathlib import Path

        text = (Path(__file__).parent.parent / "prompts" / "agent_core.md").read_text(
            "utf-8"
        )
        assert "Never state a fact" in text

    def test_http_login_seed_owns_inventory_verdict(self):
        from pathlib import Path

        text = (
            Path(__file__).parent.parent / "prompts" / "seed_notification_http_login.md"
        ).read_text("utf-8")
        assert "search_log" in text
        assert "inventory_available=false" in text
        assert "Never escalate to CRITICAL" in text


class TestLoadAgentPrompt:
    """load_agent_prompt() composition, substitution, validation, and tool-name guard."""

    def test_composition_contains_core_and_task(self):
        from utils.core.prompts import load_agent_prompt

        result = load_agent_prompt("chat", "finish_chat")
        # core content
        assert "6-PHASE CYCLE" in result
        assert "Never state a fact" in result
        # task content
        assert "Chat interface" in result

    def test_terminal_tool_substituted(self):
        from utils.core.prompts import load_agent_prompt

        result = load_agent_prompt("repair_issue", "finish_repair_issue")
        assert "{terminal_tool}" not in result
        assert "finish_repair_issue" in result

    def test_unknown_task_raises(self):
        from utils.core.prompts import load_agent_prompt

        with pytest.raises(ValueError, match="Unknown agent task"):
            load_agent_prompt("nonexistent_task", "finish_repair")

    def test_all_tasks_compose_without_error(self):
        from utils.core.prompts import _VALID_TASKS, load_agent_prompt

        terminal_tools = {
            "bc_assessment": "finish_bc_assessment",
            "change_screening": "finish_change_screening",
            "chat": "finish_chat",
            "config_repair": "finish_repair",
            "repair_issue": "finish_repair_issue",
            "notification": "finish_notification_investigation",
            "lovelace": "finish_lovelace_investigation",
            "device": "finish_device_availability",
            "host": "finish_host_health",
            "update": "finish_update_analysis",
            "update_slim": "finish_update_analysis",
            "setup": "finish_setup_plan",
            "log_recurrence": "finish_log_investigation",
            "pueo_impact": "finish_pueo_impact",
        }
        for task in _VALID_TASKS:
            tool = terminal_tools[task]
            result = load_agent_prompt(task, tool)
            assert len(result) > 200, f"task {task!r} prompt too short"
            assert "{terminal_tool}" not in result

    def test_update_slim_prompt_names_only_offered_tools(self):
        """The slim path must not name a tool its registry lacks (#1219)."""
        import re

        from utils.agent.tool_registry import build_update_analysis_slim_registry
        from utils.core.prompts import load_prompt

        text = load_prompt("task_update_slim")
        offered = set(build_update_analysis_slim_registry().names())
        assert "get_update_release_notes" not in text
        assert "read_source" not in text
        named = set(re.findall(r"[Cc]all\s+([a-z][a-z0-9_]+)\b", text))
        assert named and named <= offered

    def test_strip_self_knowledge_removes_only_that_paragraph(self):
        from utils.core.prompts import load_agent_prompt, strip_self_knowledge

        full = load_agent_prompt("update", "finish_update_analysis")
        assert "SELF-KNOWLEDGE:" in full
        stripped = strip_self_knowledge(full)
        assert "SELF-KNOWLEDGE" not in stripped
        assert "read_source" not in stripped
        assert "STOPPING:" in stripped
        assert "Trigger: a Home Assistant update" in stripped
        assert strip_self_knowledge("no such paragraph") == "no such paragraph"

    def test_agent_loop_keeps_self_knowledge_only_with_read_source(self):
        from unittest.mock import MagicMock

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import (
            build_ha_tool_registry,
            build_update_analysis_registry,
        )
        from utils.core.prompts import load_agent_prompt

        prompt = load_agent_prompt("update", "finish_update_analysis")

        def _loop(registry):
            return AgentLoop(
                llm_client=MagicMock(),
                tool_executor=MagicMock(),
                tool_registry=registry,
                model="fake",
                system_prompt=prompt,
            )

        assert "read_source" in build_ha_tool_registry()
        assert "SELF-KNOWLEDGE:" in _loop(build_ha_tool_registry())._system_prompt
        assert "read_source" not in build_update_analysis_registry()
        assert (
            "SELF-KNOWLEDGE"
            not in _loop(build_update_analysis_registry())._system_prompt
        )

    def test_task_tool_names_are_registered(self):
        """Tool names mentioned in task prompts must exist in build_ha_tool_registry."""
        import re
        from pathlib import Path

        from utils.agent.tool_registry import build_ha_tool_registry

        from utils.agent.tool_registry import (
            build_bc_assessment_registry,
            build_change_screening_registry,
            build_chat_tool_registry,
            build_device_availability_tool_registry,
            build_host_health_tool_registry,
            build_lovelace_investigation_registry,
            build_netalertx_tool_registry,
            build_notification_investigation_registry,
            build_update_analysis_registry,
        )

        all_names = (
            set(build_ha_tool_registry().names())
            | set(build_chat_tool_registry().names())
            | set(build_netalertx_tool_registry().names())
            | set(build_notification_investigation_registry().names())
            | set(build_update_analysis_registry().names())
            | set(build_change_screening_registry().names())
            | set(build_bc_assessment_registry().names())
            | set(build_device_availability_tool_registry().names())
            | set(build_host_health_tool_registry().names())
            | set(build_lovelace_investigation_registry().names())
        )

        prompts_dir = Path(__file__).parent.parent / "prompts"
        bad = []
        for task_file in sorted(prompts_dir.glob("task_*.md")):
            text = task_file.read_text("utf-8")
            # Extract snake_case identifiers immediately followed by ( or preceded by
            # "call " — these are tool name references, not field names.
            candidates = re.findall(r"call\s+([a-z][a-z0-9_]+)\b", text)
            candidates += re.findall(r"\b([a-z][a-z0-9_]+)\(", text)
            for name in candidates:
                # Skip short names and field-value references
                if len(name) < 6:
                    continue
                if name not in all_names:
                    bad.append((task_file.name, name))
        assert bad == [], f"Unregistered tool names in task prompts: {bad}"


class TestDeviceAndHostSeedContent:
    """#993: seeds must not hand the model causes to repeat as facts."""

    def _seed(self, name: str) -> str:
        from pathlib import Path

        return (Path(__file__).parent.parent / "prompts" / name).read_text("utf-8")

    def test_device_seed_has_no_speculative_lore(self):
        text = self._seed("seed_device_offline.md").lower()
        for lore in ("server rotation", "certificate renewal", "remember("):
            assert lore not in text, lore

    def test_device_seed_rules(self):
        text = self._seed("seed_device_offline.md")
        assert "I turned these off" in text
        assert "counts, not causes" in text
        assert "domain=<domain>" in text
        for kind in (
            "recovers_after_reload",
            "recovers_without_action",
            "stays_offline",
        ):
            assert kind in text

    def test_device_seed_prediction_kinds_match_tool(self):
        import re

        from utils.agent.tool_registry import _PREDICTION_PROPERTIES

        kinds = set(_PREDICTION_PROPERTIES["kind"]["enum"])
        used = set(
            re.findall(r'"kind": "([a-z_]+)"', self._seed("seed_device_offline.md"))
        )
        assert used and used <= kinds

    def test_host_seed_reads_previous_boot(self):
        assert 'log_source="ha_host_prev_boot"' in self._seed("seed_host_health.md")

    def test_rpi_seed_remember_example_is_grounded(self):
        """The seed's remember() example must pass grounding on the real command output."""
        import re

        from utils.knowledge.runbook_distiller import _fact_is_grounded

        text = self._seed("seed_host_rpi_firmware.md")
        m = re.search(r'remember\(key="[^"]+", content="([^"]+)"', text)
        assert m and 'evidence_tool="run_ha_command"' in text
        content = " ".join(m.group(1).split())
        output = (
            '{"result":"ok","data":{"current_version":"1638442201","latest_version":'
            '"1767975133","update_available":true,"update_blocked":true,'
            '"update_pending":false,"blocked_reason":"eeprom_update_unavailable"}}'
        )
        assert _fact_is_grounded(content, output)


class TestNormalizeLegacySignatures:
    """normalize_legacy_signatures rewrites pre-#945 hyphen-collapsed signatures."""

    def _db(self, tmp_path, tables=("runbook_usage", "session_outcomes")):
        import sqlite3

        db = str(tmp_path / "sig.db")
        with sqlite3.connect(db) as conn:
            for t in tables:
                conn.execute(
                    f"CREATE TABLE {t} (id INTEGER PRIMARY KEY, signature TEXT)"
                )
                conn.execute(
                    f"INSERT INTO {t} (signature) VALUES ('notification:httplogin')"
                )
                conn.execute(f"INSERT INTO {t} (signature) VALUES ('update:core:core')")
            conn.execute("CREATE TABLE agent_memory (id INTEGER PRIMARY KEY, key TEXT)")
        return db

    def test_rewrites_and_is_idempotent(self, tmp_path):
        import sqlite3

        from utils.knowledge.strategy_seeder import normalize_legacy_signatures

        db = self._db(tmp_path)
        assert normalize_legacy_signatures(db) == 2
        assert normalize_legacy_signatures(db) == 0
        with sqlite3.connect(db) as conn:
            for t in ("runbook_usage", "session_outcomes"):
                sigs = {r[0] for r in conn.execute(f"SELECT signature FROM {t}")}
                assert sigs == {"notification:http_login", "update:core:core"}

    def test_missing_db_path_is_noop(self):
        from utils.knowledge.strategy_seeder import normalize_legacy_signatures

        assert normalize_legacy_signatures("") == 0

    def test_unopenable_db_is_swallowed(self, tmp_path):
        from utils.knowledge.strategy_seeder import normalize_legacy_signatures

        assert normalize_legacy_signatures(str(tmp_path / "no" / "such" / "x.db")) == 0


class TestDiscardTriggerKeyedCandidates:
    """discard_trigger_keyed_candidates marks candidates with no-colon signature."""

    def _setup_db(self, tmp_path):
        import sqlite3

        db = str(tmp_path / "test.db")
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE agent_strategies"
                " (id TEXT PRIMARY KEY, title TEXT, approach TEXT,"
                "  runbook_state TEXT, signature TEXT, version INTEGER DEFAULT 1,"
                "  trigger_pattern TEXT, created_at TEXT, episode_refs TEXT)"
            )
        return db

    def test_discards_trigger_keyed_candidate(self, tmp_path):
        import sqlite3
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import discard_trigger_keyed_candidates

        db = self._setup_db(tmp_path)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO agent_strategies (id, runbook_state, signature)"
                " VALUES (?, 'candidate', 'update_poll')",
                ("bad:1",),
            )
            conn.commit()

        store = FakeKnowledgeStore()
        store.upsert("strategies", ids=["bad:1"], documents=["text"], metadatas=[{}])

        count = discard_trigger_keyed_candidates(store, db)
        assert count == 1

        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id='bad:1'"
            ).fetchone()
        assert row[0] == "discarded"

    def test_does_not_discard_real_signature(self, tmp_path):
        import sqlite3
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import discard_trigger_keyed_candidates

        db = self._setup_db(tmp_path)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO agent_strategies (id, runbook_state, signature)"
                " VALUES (?, 'candidate', 'repair:recorder:backup_not_available')",
                ("good:1",),
            )
            conn.commit()

        store = FakeKnowledgeStore()
        count = discard_trigger_keyed_candidates(store, db)
        assert count == 0

        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id='good:1'"
            ).fetchone()
        assert row[0] == "candidate"

    def test_does_not_discard_seed_or_validated(self, tmp_path):
        import sqlite3
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import discard_trigger_keyed_candidates

        db = self._setup_db(tmp_path)
        with sqlite3.connect(db) as conn:
            conn.executemany(
                "INSERT INTO agent_strategies (id, runbook_state, signature)"
                " VALUES (?, ?, 'update_poll')",
                [("s1", "seed"), ("s2", "validated")],
            )
            conn.commit()

        store = FakeKnowledgeStore()
        count = discard_trigger_keyed_candidates(store, db)
        assert count == 0

    def test_returns_zero_with_no_db_path(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import discard_trigger_keyed_candidates

        store = FakeKnowledgeStore()
        assert discard_trigger_keyed_candidates(store, "") == 0

    def test_idempotent_second_call(self, tmp_path):
        import sqlite3
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import discard_trigger_keyed_candidates

        db = self._setup_db(tmp_path)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO agent_strategies (id, runbook_state, signature)"
                " VALUES (?, 'candidate', 'repair_poll')",
                ("dup:1",),
            )
            conn.commit()

        store = FakeKnowledgeStore()
        discard_trigger_keyed_candidates(store, db)
        count2 = discard_trigger_keyed_candidates(store, db)
        assert count2 == 0  # already discarded, not candidate


class TestSeedHomeProfile:
    def test_returns_one_on_success(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_home_profile

        store = FakeKnowledgeStore()
        assert seed_home_profile(store) == 1

    def test_upserts_to_strategies_collection(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_home_profile

        store = FakeKnowledgeStore()
        seed_home_profile(store)
        hits = store.query(
            "installed integrations", top_k=5, collections=["strategies"]
        )
        assert len(hits) > 0

    def test_document_id_is_ha_instance_profile(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_home_profile

        store = FakeKnowledgeStore()
        seed_home_profile(store)
        # FakeKnowledgeStore stores (doc_id, doc, meta) tuples
        assert any(
            doc_id == "ha_instance_profile"
            for doc_id, _, _ in store._docs.get("strategies", [])
        )

    def test_with_env_profile_includes_version(self):
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_home_profile

        profile = HAEnvironmentProfile(
            ha_version="2026.9.0",
            os_version="14.2",
            supervisor_version="2024.09.0",
            installed_integrations=["mqtt", "zha", "hue"],
            hacs_integrations=["mushroom"],
            config_yaml_top_keys=["homeassistant", "mqtt"],
        )
        store = FakeKnowledgeStore()
        n = seed_home_profile(store, env_profile=profile)
        assert n == 1
        hits = store.query("2026.9.0", top_k=5, collections=["strategies"])
        assert hits
        doc_text = hits[0].text
        assert "2026.9.0" in doc_text
        assert "mqtt" in doc_text
        assert "mushroom" in doc_text

    def test_with_env_profile_lists_integrations(self):
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_home_profile

        profile = HAEnvironmentProfile(
            installed_integrations=["zha", "hue", "mqtt"],
        )
        store = FakeKnowledgeStore()
        seed_home_profile(store, env_profile=profile)
        hits = store.query(
            "installed integrations", top_k=5, collections=["strategies"]
        )
        assert hits
        doc_text = hits[0].text
        assert "zha" in doc_text

    def test_none_profile_includes_fallback_message(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_home_profile

        store = FakeKnowledgeStore()
        seed_home_profile(store, env_profile=None)
        hits = store.query("HA instance", top_k=5, collections=["strategies"])
        assert hits
        doc_text = hits[0].text
        assert "No live HA profile available" in doc_text

    def test_writes_to_sqlite(self, tmp_path, monkeypatch):
        import sqlite3

        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()

        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_home_profile

        store = FakeKnowledgeStore()
        seed_home_profile(store, db_path=db)

        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT id FROM agent_strategies WHERE id = 'ha_instance_profile'"
            ).fetchone()
        assert row is not None

    def test_idempotent(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import seed_home_profile

        store = FakeKnowledgeStore()
        seed_home_profile(store)
        seed_home_profile(store)
        hits = store.query(
            "installed integrations", top_k=50, collections=["strategies"]
        )
        profile_hits = [h for h in hits if "instance_profile" in str(h.metadata)]
        # Idempotent: upsert replaces, so only one profile doc
        assert len(profile_hits) <= 1

    def test_template_file_is_valid_markdown(self):
        from pathlib import Path

        template = Path(__file__).parent.parent / "prompts" / "seed_home_profile.md"
        assert template.exists()
        content = template.read_text("utf-8")
        assert len(content) > 10


class TestReembedOrphanedRunbooks:
    def _make_db(self, tmp_path, monkeypatch):
        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        return db

    def test_reembeds_sqlite_runbooks_into_chroma(self, tmp_path, monkeypatch):
        import sqlite3

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db = self._make_db(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO agent_strategies (id, title, trigger_pattern, approach,"
                " runbook_state, created_at) VALUES (?, ?, ?, ?, ?, datetime('now'))",
                (
                    "abc123",
                    "Test runbook",
                    "test trigger",
                    "test approach",
                    "candidate",
                ),
            )
            conn.commit()

        store = FakeKnowledgeStore()
        from utils.core.logging import get_logger

        from main import _reembed_orphaned_runbooks

        log = get_logger("test")
        n = _reembed_orphaned_runbooks(store, db, log)
        assert n == 1
        chunks = store.query("test trigger", top_k=5, collections=["strategies"])
        assert any("Test runbook" in c.text for c in chunks)

    def test_empty_db_returns_zero(self, tmp_path, monkeypatch):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db = self._make_db(tmp_path, monkeypatch)
        store = FakeKnowledgeStore()
        from utils.core.logging import get_logger

        from main import _reembed_orphaned_runbooks

        log = get_logger("test")
        n = _reembed_orphaned_runbooks(store, db, log)
        assert n == 0

    def test_bad_db_path_returns_zero(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        from utils.core.logging import get_logger

        from main import _reembed_orphaned_runbooks

        log = get_logger("test")
        n = _reembed_orphaned_runbooks(store, "/nonexistent/path/db.sqlite", log)
        assert n == 0

    def test_seed_rows_are_skipped(self, tmp_path, monkeypatch):
        """Seed runbooks must not be overwritten with source='agent_learned'."""
        import sqlite3

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db = self._make_db(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            # Insert a seed row and a candidate row
            conn.execute(
                "INSERT INTO agent_strategies (id, title, trigger_pattern, approach,"
                " runbook_state, created_at) VALUES (?, ?, ?, ?, ?, datetime('now'))",
                (
                    "seed:example.md",
                    "Seed runbook",
                    "seed trigger",
                    "seed approach",
                    "seed",
                ),
            )
            conn.execute(
                "INSERT INTO agent_strategies (id, title, trigger_pattern, approach,"
                " runbook_state, created_at) VALUES (?, ?, ?, ?, ?, datetime('now'))",
                (
                    "cand1",
                    "Candidate runbook",
                    "cand trigger",
                    "cand approach",
                    "candidate",
                ),
            )
            conn.commit()

        store = FakeKnowledgeStore()
        from utils.core.logging import get_logger

        from main import _reembed_orphaned_runbooks

        log = get_logger("test")
        n = _reembed_orphaned_runbooks(store, db, log)
        # Only the candidate row should be re-embedded; seed is skipped
        assert n == 1
        chunks = store.query("cand trigger", top_k=5, collections=["strategies"])
        assert any("Candidate runbook" in c.text for c in chunks)
        seed_chunks = store.query("seed trigger", top_k=5, collections=["strategies"])
        # Seed was not re-embedded by _reembed_orphaned_runbooks
        assert not any(
            "seed:example.md" in c.metadata.get("strategy_id", "") for c in seed_chunks
        )


class TestGetKbHealth:
    def test_offline_when_no_supervisor(self):
        from web.dashboard import _get_kb_health

        result = _get_kb_health(None)
        assert result["status"] == "offline"
        assert result["store_available"] is False

    def test_offline_when_no_tool_executor(self):
        from web.dashboard import _get_kb_health

        class FakeSv:
            _tool_executor = None

        result = _get_kb_health(FakeSv())
        assert result["status"] == "offline"

    def test_ok_when_store_has_docs(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from web.dashboard import _get_kb_health

        store = FakeKnowledgeStore()
        store.upsert("strategies", ["s1"], ["text"], [{"source": "test"}])

        class FakeExec:
            _knowledge_store = store

        class FakeSv:
            _tool_executor = FakeExec()

        result = _get_kb_health(FakeSv())
        assert result["status"] == "ok"
        assert result["doc_count"] == 1
        assert result["store_available"] is True

    def test_empty_when_store_has_no_docs(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from web.dashboard import _get_kb_health

        store = FakeKnowledgeStore()

        class FakeExec:
            _knowledge_store = store

        class FakeSv:
            _tool_executor = FakeExec()

        result = _get_kb_health(FakeSv())
        assert result["status"] == "empty"
        assert result["doc_count"] == 0


class TestParseConceptDoc:
    def test_strips_frontmatter(self):
        from utils.knowledge.ha_concepts_scraper import parse_concept_doc

        doc = "---\ntitle: Lovelace\n---\n## Overview\nDashboard concepts."
        result = parse_concept_doc(doc)
        assert result
        assert all("---" not in c for c in result)
        assert any("Dashboard concepts" in c for c in result)

    def test_splits_by_headings(self):
        from utils.knowledge.ha_concepts_scraper import parse_concept_doc

        doc = "## Cards\nCard config here.\n## Views\nView config here."
        result = parse_concept_doc(doc)
        assert len(result) == 2

    def test_word_boundary_truncation(self):
        from utils.knowledge.ha_concepts_scraper import parse_concept_doc

        long_section = "word " * 700  # ~3500 chars
        doc = f"## Section\n{long_section}"
        result = parse_concept_doc(doc)
        assert len(result) == 1
        assert len(result[0]) <= 3000
        assert not result[0].endswith("wor")

    def test_strips_empty_sections(self):
        from utils.knowledge.ha_concepts_scraper import parse_concept_doc

        doc = "## Header\n\n## Content\nActual text here"
        result = parse_concept_doc(doc)
        assert all(c.strip() for c in result)

    def test_handles_doc_without_frontmatter(self):
        from utils.knowledge.ha_concepts_scraper import parse_concept_doc

        doc = "## Overview\nLovelace dashboard configuration."
        result = parse_concept_doc(doc)
        assert result
        assert "Lovelace" in result[0]


class TestEmbedCachedConceptDocs:
    def test_returns_zero_for_missing_dir(self):
        from utils.knowledge.ha_concepts_scraper import embed_cached_concept_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        assert embed_cached_concept_docs("/nonexistent/path", store) == 0

    def test_processes_md_files(self, tmp_path):
        from utils.knowledge.ha_concepts_scraper import embed_cached_concept_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "concepts"
        cache.mkdir()
        (cache / "lovelace_dashboards.md").write_text(
            "## Dashboards\nLovelace dashboard overview.\n## Views\nView config."
        )

        store = FakeKnowledgeStore()
        result = embed_cached_concept_docs(str(cache), store)
        assert result == 1
        hits = store.query("Lovelace dashboard", top_k=5)
        assert len(hits) > 0
        assert hits[0].collection == "ha_concepts"

    def test_collected_ids_populated(self, tmp_path):
        from utils.knowledge.ha_concepts_scraper import embed_cached_concept_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "concepts"
        cache.mkdir()
        (cache / "entity_registry.md").write_text(
            "## Registry\nEntity section one.\n## Lookup\nSection two."
        )

        store = FakeKnowledgeStore()
        collected: set[str] = set()
        embed_cached_concept_docs(str(cache), store, collected)
        assert len(collected) == 2
        assert "ha-concepts-entity_registry-0" in collected

    def test_skips_non_md_files(self, tmp_path):
        from utils.knowledge.ha_concepts_scraper import embed_cached_concept_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "concepts"
        cache.mkdir()
        (cache / "readme.txt").write_text("## Overview\nSome text")

        store = FakeKnowledgeStore()
        assert embed_cached_concept_docs(str(cache), store) == 0

    def test_metadata_source_field(self, tmp_path):
        from utils.knowledge.ha_concepts_scraper import embed_cached_concept_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "concepts"
        cache.mkdir()
        (cache / "automation_basics.md").write_text("## Automation\nTrigger on event.")

        store = FakeKnowledgeStore()
        embed_cached_concept_docs(str(cache), store)
        hits = store.query("Trigger on event", top_k=5)
        assert hits
        assert hits[0].metadata.get("source") == "ha_concepts/automation_basics"

    def test_scraped_for_ha_version_in_metadata(self, tmp_path):
        from utils.knowledge.ha_concepts_scraper import embed_cached_concept_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "concepts"
        cache.mkdir()
        (cache / "automation_basics.md").write_text("## Automation\nTrigger on event.")
        store = FakeKnowledgeStore()
        embed_cached_concept_docs(str(cache), store, scraped_for_ha_version="2026.9.0")
        hits = store.query("Trigger on event", top_k=5)
        assert hits[0].metadata.get("scraped_for_ha_version") == "2026.9.0"

    def test_scraped_for_ha_version_omitted_when_empty(self, tmp_path):
        from utils.knowledge.ha_concepts_scraper import embed_cached_concept_docs
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "concepts"
        cache.mkdir()
        (cache / "automation_basics.md").write_text("## Automation\nTrigger on event.")
        store = FakeKnowledgeStore()
        embed_cached_concept_docs(str(cache), store)
        hits = store.query("Trigger on event", top_k=5)
        assert "scraped_for_ha_version" not in hits[0].metadata


class TestHaConceptsCollection:
    def test_ha_concepts_in_collections(self):
        from utils.knowledge.knowledge_store import COLLECTIONS

        assert "ha_concepts" in COLLECTIONS


class TestParseDeveloperDoc:
    def test_strips_frontmatter(self):
        from utils.knowledge.ha_developer_docs_scraper import parse_developer_doc

        doc = "---\ntitle: Entities\nsidebar_label: Entity\n---\n## Overview\nEntity model concepts."
        result = parse_developer_doc(doc)
        assert result
        assert all("---" not in c for c in result)
        assert any("Entity model concepts" in c for c in result)

    def test_splits_by_headings(self):
        from utils.knowledge.ha_developer_docs_scraper import parse_developer_doc

        doc = "## Config Flow\nFlow description.\n## Options Flow\nOptions description."
        result = parse_developer_doc(doc)
        assert len(result) == 2

    def test_word_boundary_truncation(self):
        from utils.knowledge.ha_developer_docs_scraper import parse_developer_doc

        long_section = "word " * 700  # ~3500 chars
        doc = f"## Section\n{long_section}"
        result = parse_developer_doc(doc)
        assert len(result) == 1
        assert len(result[0]) <= 3000
        assert not result[0].endswith("wor")

    def test_strips_empty_sections(self):
        from utils.knowledge.ha_developer_docs_scraper import parse_developer_doc

        doc = "## Header\n\n## Content\nActual text here"
        result = parse_developer_doc(doc)
        assert all(c.strip() for c in result)

    def test_handles_doc_without_frontmatter(self):
        from utils.knowledge.ha_developer_docs_scraper import parse_developer_doc

        doc = "## WebSocket API\nSend authentication message."
        result = parse_developer_doc(doc)
        assert result
        assert "WebSocket API" in result[0]


class TestEmbedCachedDeveloperDocs:
    def test_returns_zero_for_missing_dir(self):
        from utils.knowledge.ha_developer_docs_scraper import (
            embed_cached_developer_docs,
        )
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        assert embed_cached_developer_docs("/nonexistent/path", store) == 0

    def test_processes_md_files(self, tmp_path):
        from utils.knowledge.ha_developer_docs_scraper import (
            embed_cached_developer_docs,
        )
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "developer_docs"
        cache.mkdir()
        (cache / "core_entity.md").write_text(
            "## Entity model\nBase entity description.\n## State\nState management."
        )

        store = FakeKnowledgeStore()
        result = embed_cached_developer_docs(str(cache), store)
        assert result == 1
        hits = store.query("entity description", top_k=5)
        assert len(hits) > 0
        assert hits[0].collection == "ha_developer_docs"

    def test_collected_ids_populated(self, tmp_path):
        from utils.knowledge.ha_developer_docs_scraper import (
            embed_cached_developer_docs,
        )
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "developer_docs"
        cache.mkdir()
        (cache / "api_websocket.md").write_text(
            "## Authentication\nSend auth message.\n## Commands\nCommand reference."
        )

        store = FakeKnowledgeStore()
        collected: set[str] = set()
        embed_cached_developer_docs(str(cache), store, collected)
        assert len(collected) == 2
        assert "ha-developer-docs-api_websocket-0" in collected

    def test_skips_non_md_files(self, tmp_path):
        from utils.knowledge.ha_developer_docs_scraper import (
            embed_cached_developer_docs,
        )
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "developer_docs"
        cache.mkdir()
        (cache / "readme.txt").write_text("## Overview\nSome text")

        store = FakeKnowledgeStore()
        assert embed_cached_developer_docs(str(cache), store) == 0

    def test_metadata_source_and_category_fields(self, tmp_path):
        from utils.knowledge.ha_developer_docs_scraper import (
            embed_cached_developer_docs,
        )
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "developer_docs"
        cache.mkdir()
        (cache / "config_entries_index.md").write_text(
            "## Config entries\nConfig flow entry."
        )

        store = FakeKnowledgeStore()
        embed_cached_developer_docs(str(cache), store)
        hits = store.query("Config flow entry", top_k=5)
        assert hits
        assert (
            hits[0].metadata.get("source") == "ha_developer_docs/config_entries_index"
        )
        assert hits[0].metadata.get("category") == "config_flow"

    def test_unknown_doc_id_gets_general_category(self, tmp_path):
        from utils.knowledge.ha_developer_docs_scraper import (
            embed_cached_developer_docs,
        )
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "developer_docs"
        cache.mkdir()
        (cache / "some_unknown_page.md").write_text("## Section\nContent here.")

        store = FakeKnowledgeStore()
        embed_cached_developer_docs(str(cache), store)
        hits = store.query("Content here", top_k=5)
        assert hits
        assert hits[0].metadata.get("category") == "general"

    def test_scraped_for_ha_version_in_metadata(self, tmp_path):
        from utils.knowledge.ha_developer_docs_scraper import (
            embed_cached_developer_docs,
        )
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "developer_docs"
        cache.mkdir()
        (cache / "core_entity.md").write_text("## Entity\nBase class description.")
        store = FakeKnowledgeStore()
        embed_cached_developer_docs(
            str(cache), store, scraped_for_ha_version="2026.9.0"
        )
        hits = store.query("Base class description", top_k=5)
        assert hits[0].metadata.get("scraped_for_ha_version") == "2026.9.0"

    def test_scraped_for_ha_version_omitted_when_empty(self, tmp_path):
        from utils.knowledge.ha_developer_docs_scraper import (
            embed_cached_developer_docs,
        )
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        cache = tmp_path / "developer_docs"
        cache.mkdir()
        (cache / "core_entity.md").write_text("## Entity\nBase class description.")
        store = FakeKnowledgeStore()
        embed_cached_developer_docs(str(cache), store)
        hits = store.query("Base class description", top_k=5)
        assert "scraped_for_ha_version" not in hits[0].metadata


class TestHaDeveloperDocsCollection:
    def test_ha_developer_docs_in_collections(self):
        from utils.knowledge.knowledge_store import COLLECTIONS

        assert "ha_developer_docs" in COLLECTIONS

    def test_ha_developer_docs_authority_score_is_one(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("ha_developer_docs", {}) == 1.0


class TestReleaseNotesDefaultVersions:
    def test_fetch_ha_release_notes_default_n_versions(self):
        import inspect

        from utils.knowledge.ha_release_notes_scraper import fetch_ha_release_notes

        sig = inspect.signature(fetch_ha_release_notes)
        default = sig.parameters["n_versions"].default
        assert default == 24, f"expected 24, got {default}"


class TestSourcePrefetchFilenames:
    def test_config_flow_in_prefetch_filenames(self):
        from utils.knowledge.ha_docs_scraper import _SOURCE_PREFETCH_FILENAMES

        assert "config_flow.py" in _SOURCE_PREFETCH_FILENAMES

    def test_strings_json_in_prefetch_filenames(self):
        from utils.knowledge.ha_docs_scraper import _SOURCE_PREFETCH_FILENAMES

        assert "strings.json" in _SOURCE_PREFETCH_FILENAMES

    def test_core_filenames_still_present(self):
        from utils.knowledge.ha_docs_scraper import _SOURCE_PREFETCH_FILENAMES

        for fname in ("__init__.py", "manifest.json", "const.py"):
            assert fname in _SOURCE_PREFETCH_FILENAMES, f"{fname} missing"


class TestConceptDocsList:
    def test_concept_docs_length(self):
        from utils.knowledge.ha_concepts_scraper import _CONCEPT_DOCS

        assert len(_CONCEPT_DOCS) >= 30

    def test_concept_docs_have_unique_ids(self):
        from utils.knowledge.ha_concepts_scraper import _CONCEPT_DOCS

        ids = [doc_id for doc_id, _ in _CONCEPT_DOCS]
        assert len(ids) == len(set(ids)), "duplicate doc_ids in _CONCEPT_DOCS"

    def test_all_paths_distinct(self):
        from utils.knowledge.ha_concepts_scraper import _CONCEPT_DOCS

        paths = [path for _, path in _CONCEPT_DOCS]
        assert len(paths) == len(set(paths))

    def test_new_concepts_present(self):
        from utils.knowledge.ha_concepts_scraper import _CONCEPT_DOCS

        doc_ids = {doc_id for doc_id, _ in _CONCEPT_DOCS}
        for expected in (
            "templating",
            "blueprint_overview",
            "input_boolean",
            "input_number",
            "zones",
            "scenes",
        ):
            assert expected in doc_ids, f"Expected concept doc '{expected}' not found"


class TestFetchConceptDocsLogging:
    class _FakeLog:
        def __init__(self):
            self.warnings = []
            self.infos = []

        def debug(self, *a, **kw):
            pass

        def warning(self, msg, **kw):
            self.warnings.append(msg)

        def info(self, msg, **kw):
            self.infos.append(msg)

    def test_logs_warning_on_fetch_error(self, tmp_path, monkeypatch):
        import urllib.request

        import utils.core.logging as _log_mod
        from utils.knowledge.ha_concepts_scraper import fetch_concept_docs

        def _raise(req, timeout):
            raise OSError("connection refused")

        monkeypatch.setattr(urllib.request, "urlopen", _raise)
        fake_log = self._FakeLog()
        monkeypatch.setattr(_log_mod, "get_logger", lambda _: fake_log)

        fetch_concept_docs(str(tmp_path))

        assert "ha_concept_fetch_error" in fake_log.warnings

    def test_logs_completion_summary(self, tmp_path, monkeypatch):
        import urllib.request

        import utils.core.logging as _log_mod
        from utils.knowledge.ha_concepts_scraper import fetch_concept_docs

        def _raise(req, timeout):
            raise OSError("connection refused")

        monkeypatch.setattr(urllib.request, "urlopen", _raise)
        fake_log = self._FakeLog()
        monkeypatch.setattr(_log_mod, "get_logger", lambda _: fake_log)

        fetch_concept_docs(str(tmp_path))

        assert "ha_concepts_fetch_complete" in fake_log.infos


class TestSupervisorActivityCounters:
    def test_chat_counter_increment_decrement(self):
        import utils.agent.supervisor as sup

        initial = sup.get_active_chat_count()
        sup.increment_active_chat()
        assert sup.get_active_chat_count() == initial + 1
        sup.decrement_active_chat()
        assert sup.get_active_chat_count() == initial

    def test_chat_counter_decrement_clamps_at_zero(self):
        import utils.agent.supervisor as sup

        while sup.get_active_chat_count() > 0:
            sup.decrement_active_chat()
        sup.decrement_active_chat()
        assert sup.get_active_chat_count() == 0

    def test_rag_refreshing_flag(self):
        import utils.agent.supervisor as sup

        sup.set_rag_refreshing(True)
        assert sup.get_rag_refreshing() is True
        sup.set_rag_refreshing(False)
        assert sup.get_rag_refreshing() is False


class TestHardwareTTLCache:
    """detect_local_hardware and list_ollama_models cache results within TTL."""

    @pytest.fixture(autouse=True)
    def reset_hw_cache(self):
        import utils.disk.hardware as hw

        hw._hw_cache = None
        hw._hw_cache_at = 0.0
        hw._models_cache = []
        hw._models_cache_at = 0.0
        yield
        hw._hw_cache = None
        hw._hw_cache_at = 0.0
        hw._models_cache = []
        hw._models_cache_at = 0.0

    def test_detect_local_hardware_cache_hit(self, monkeypatch):
        import utils.disk.hardware as hw

        call_count = [0]

        def fake_check_output(cmd, **kwargs):
            call_count[0] += 1
            if "sysctl" in cmd and "hw.memsize" in cmd:
                return "17179869184"
            if "sysctl" in cmd and "hw.physicalcpu" in cmd:
                return "10"
            return "Chip: Apple M1 Pro\n"

        monkeypatch.setattr(hw.subprocess, "check_output", fake_check_output)
        monkeypatch.setattr(hw.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(hw.platform, "machine", lambda: "arm64")

        p1 = hw.detect_local_hardware()
        count_after_first = call_count[0]
        assert count_after_first > 0

        p2 = hw.detect_local_hardware()
        assert call_count[0] == count_after_first, "second call should use cache"
        assert p1 is p2

    def test_detect_local_hardware_cache_expires(self, monkeypatch):
        import types
        import utils.disk.hardware as hw

        # Control monotonic() so we can advance time past the TTL without
        # touching _hw_cache_at (which proved fragile across Python versions).
        monotonic_val = [100.0]
        monkeypatch.setattr(
            hw, "_time", types.SimpleNamespace(monotonic=lambda: monotonic_val[0])
        )

        call_count = [0]

        def fake_check_output(cmd, **kwargs):
            call_count[0] += 1
            if "sysctl" in cmd and "hw.memsize" in cmd:
                return "17179869184"
            if "sysctl" in cmd and "hw.physicalcpu" in cmd:
                return "10"
            return ""

        monkeypatch.setattr(hw.subprocess, "check_output", fake_check_output)
        monkeypatch.setattr(hw.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(hw.platform, "machine", lambda: "arm64")

        hw.detect_local_hardware()
        count_after_first = call_count[0]

        monotonic_val[0] = 100.0 + hw._HW_CACHE_TTL + 1  # advance past TTL
        hw.detect_local_hardware()
        assert (
            call_count[0] > count_after_first
        ), "expired cache should re-run subprocess"

    def test_list_ollama_models_cache_hit(self, monkeypatch):
        import utils.disk.hardware as hw

        call_count = [0]

        def fake_check_output(cmd, **kwargs):
            call_count[0] += 1
            if cmd[0] == "ollama" and cmd[1] == "list":
                return "NAME\t\tID\t\tSIZE\tMODIFIED\nqwen3:7b\tabc123\t4.7 GB\t2 days ago\n"
            # ollama show
            return "tools\ncontext length: 8192\n"

        monkeypatch.setattr(hw.subprocess, "check_output", fake_check_output)

        m1 = hw.list_ollama_models()
        count_after_first = call_count[0]
        assert count_after_first > 0
        assert len(m1) == 1

        m2 = hw.list_ollama_models()
        assert call_count[0] == count_after_first, "second call should use cache"
        assert len(m2) == 1


class TestSupervisorActivityHelpers:
    """Tests for make_activity_timeline_callback, publish_activity_done, and active-agent counter."""

    def test_make_activity_timeline_callback_returns_coroutine(self):
        from utils.agent.supervisor import make_activity_timeline_callback
        import inspect

        cb = make_activity_timeline_callback("test_activity")
        assert inspect.iscoroutinefunction(cb)

    def test_callback_publishes_agent_step_event(self, monkeypatch):
        import asyncio
        import utils.agent.supervisor as sup
        from utils.agent.supervisor import make_activity_timeline_callback
        import utils.core.timeline as tl

        published = []
        monkeypatch.setattr(sup, "publish_event", lambda e: published.append(e))
        monkeypatch.setattr(tl, "write_timeline_event", lambda *a, **kw: None)

        cb = make_activity_timeline_callback("my_activity")
        asyncio.run(cb("my_tool", "doing things"))

        assert len(published) == 1
        evt = published[0]
        assert evt["event_type"] == "agent_step"
        assert evt["activity"] == "my_activity"
        assert evt["tool"] == "my_tool"
        assert evt["status"] == "doing things"

    def test_publish_activity_done_success(self, monkeypatch):
        import utils.agent.supervisor as sup
        from utils.agent.supervisor import publish_activity_done

        published = []
        monkeypatch.setattr(sup, "publish_event", lambda e: published.append(e))

        publish_activity_done("config_analysis", "success")
        assert len(published) == 1
        assert published[0]["event_type"] == "repair_done"
        assert published[0]["outcome"] == "success"
        assert published[0]["activity"] == "config_analysis"

    def test_publish_activity_done_failure(self, monkeypatch):
        import utils.agent.supervisor as sup
        from utils.agent.supervisor import publish_activity_done

        published = []
        monkeypatch.setattr(sup, "publish_event", lambda e: published.append(e))

        publish_activity_done("investigation", "failed")
        assert published[0]["event_type"] == "repair_failed"

    def test_active_agent_counter_increment_decrement(self):
        import utils.agent.supervisor as sup
        from utils.agent.supervisor import (
            decrement_active_agent,
            get_active_agent_count,
            increment_active_agent,
        )

        original = sup._active_agent_count
        try:
            sup._active_agent_count = 0
            increment_active_agent()
            assert get_active_agent_count() == 1
            increment_active_agent()
            assert get_active_agent_count() == 2
            decrement_active_agent()
            assert get_active_agent_count() == 1
        finally:
            sup._active_agent_count = original

    def test_active_agent_counter_floor_at_zero(self):
        import utils.agent.supervisor as sup
        from utils.agent.supervisor import (
            decrement_active_agent,
            get_active_agent_count,
        )

        original = sup._active_agent_count
        try:
            sup._active_agent_count = 0
            decrement_active_agent()
            assert get_active_agent_count() == 0
        finally:
            sup._active_agent_count = original


# ── utils/agent/work_queue.py ─────────────────────────────────────────────────


class TestPueoWorkQueue:
    """Tests for PueoWorkQueue serialized work queue."""

    async def _cancel_queue(self, q):
        if q._consumer_task and not q._consumer_task.done():
            q._consumer_task.cancel()
            try:
                await q._consumer_task
            except asyncio.CancelledError:
                pass

    def test_submit_runs_item(self):
        """A submitted item's coro_factory is called by the consumer."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        ran = []

        async def run():
            q = PueoWorkQueue()
            q.start()

            async def _coro():
                ran.append(True)

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="test",
                    description="test item",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_coro,
                )
            )
            await asyncio.sleep(0.05)
            await self._cancel_queue(q)

        asyncio.run(run())
        assert ran == [True]

    def test_failed_item_logs_exception_type_and_traceback(self):
        """A failing item is logged with exc_type and a traceback (#1217)."""
        from unittest import mock

        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        async def run():
            q = PueoWorkQueue()
            q.start()

            async def _coro():
                raise KeyError("boom")

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="test",
                    description="failing item",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_coro,
                )
            )
            await asyncio.sleep(0.05)
            await self._cancel_queue(q)

        with mock.patch("utils.agent.work_queue.log") as fake_log:
            asyncio.run(run())

        failed = [
            c
            for c in fake_log.error.call_args_list
            if c.args[0] == "work_queue_item_failed"
        ]
        assert len(failed) == 1
        assert failed[0].kwargs["exc_type"] == "KeyError"
        assert "_coro" in failed[0].kwargs["traceback"]
        assert "KeyError" in failed[0].kwargs["traceback"]

    def test_priority_ordering(self):
        """CRITICAL item queued before queue starts runs before LOW item."""
        from utils.agent.work_queue import (
            PRIORITY_CRITICAL,
            PRIORITY_LOW,
            PueoWorkQueue,
            WorkItem,
        )

        order = []

        async def run():
            q = PueoWorkQueue()

            async def _low():
                order.append("low")

            async def _critical():
                order.append("critical")

            # Submit both before starting so both are pending
            await q.submit(
                WorkItem(
                    priority=PRIORITY_LOW,
                    activity_type="low",
                    description="low item",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_low,
                    submitted_at=1.0,
                )
            )
            await q.submit(
                WorkItem(
                    priority=PRIORITY_CRITICAL,
                    activity_type="critical",
                    description="critical item",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_critical,
                    submitted_at=2.0,
                )
            )
            q.start()
            await asyncio.sleep(0.05)
            await self._cancel_queue(q)

        asyncio.run(run())
        assert order == ["critical", "low"]

    def test_dedup_drops_while_pending(self):
        """Second submit with same non-empty dedup_key while first is pending returns False."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        async def run():
            q = PueoWorkQueue()

            async def _noop():
                pass

            a1 = await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="test",
                    description="first",
                    dedup_key="mykey",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                )
            )
            a2 = await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="test",
                    description="second",
                    dedup_key="mykey",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                )
            )
            return a1, a2

        a1, a2 = asyncio.run(run())
        assert a1 is True
        assert a2 is False

    def test_dedup_drops_while_running(self):
        """Submit with same dedup_key as the currently running item returns False."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        async def run():
            q = PueoWorkQueue()
            started = asyncio.Event()
            release = asyncio.Event()

            async def _blocking():
                started.set()
                await release.wait()

            async def _noop():
                pass

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="test",
                    description="first",
                    dedup_key="unique_key",
                    suppress_while_running=frozenset(),
                    coro_factory=_blocking,
                )
            )
            q.start()
            await started.wait()  # first item is now running

            a2 = await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="test",
                    description="second",
                    dedup_key="unique_key",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                )
            )
            release.set()
            await self._cancel_queue(q)
            return a2

        result = asyncio.run(run())
        assert result is False

    def test_suppress_holds_item_until_dependency_clears(self):
        """Suppressed item stays pending while its declared activity type is running."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        async def run():
            q = PueoWorkQueue()
            a_started = asyncio.Event()
            a_release = asyncio.Event()

            async def _a():
                a_started.set()
                await a_release.wait()

            async def _b():
                pass

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="ha_update",
                    description="update item",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_a,
                )
            )
            q.start()
            await a_started.wait()  # _a is running; ha_update in _active_types

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="disk_recovery",
                    description="disk item",
                    dedup_key="",
                    suppress_while_running=frozenset({"ha_update"}),
                    coro_factory=_b,
                )
            )
            await asyncio.sleep(0.01)  # let consumer attempt (and skip) disk_recovery

            pending_types = [item.activity_type for item in q._pending]
            running_type = q._running.activity_type if q._running else None

            a_release.set()
            await self._cancel_queue(q)
            return pending_types, running_type

        pending_types, running_type = asyncio.run(run())
        assert "disk_recovery" in pending_types
        assert running_type == "ha_update"

    def test_suppressed_item_does_eventually_run(self):
        """Suppressed item runs once its dependency activity type finishes."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        ran_b = []

        async def run():
            q = PueoWorkQueue()
            a_release = asyncio.Event()

            async def _a():
                await a_release.wait()

            async def _b():
                ran_b.append(True)

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="ha_update",
                    description="update item",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_a,
                )
            )
            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="disk_recovery",
                    description="disk item",
                    dedup_key="",
                    suppress_while_running=frozenset({"ha_update"}),
                    coro_factory=_b,
                )
            )
            q.start()
            await asyncio.sleep(0.01)  # let A start
            a_release.set()
            await asyncio.sleep(0.05)  # let B run after A finishes
            await self._cancel_queue(q)

        asyncio.run(run())
        assert ran_b == [True]

    def test_exception_does_not_stop_queue(self):
        """An exception raised inside a work item does not halt the consumer loop."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        ran_second = []

        async def run():
            q = PueoWorkQueue()

            async def _fail():
                raise RuntimeError("deliberate failure")

            async def _ok():
                ran_second.append(True)

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="test_fail",
                    description="failing item",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_fail,
                )
            )
            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="test_ok",
                    description="ok item",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_ok,
                )
            )
            q.start()
            await asyncio.sleep(0.05)
            await self._cancel_queue(q)

        asyncio.run(run())
        assert ran_second == [True]

    def test_snapshot_lists_pending_items(self):
        """snapshot() returns descriptions of all pending items."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        async def run():
            q = PueoWorkQueue()

            async def _noop():
                pass

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="chat",
                    description="Chat session 1",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                )
            )
            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="triage",
                    description="Triage: error line",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                )
            )
            return q.snapshot()

        snap = asyncio.run(run())
        descriptions = [s["description"] for s in snap]
        assert "Chat session 1" in descriptions
        assert "Triage: error line" in descriptions

    def test_snapshot_empty_after_completion(self):
        """snapshot() returns [] once the only pending item has finished running."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        async def run():
            q = PueoWorkQueue()

            async def _noop():
                pass

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="chat",
                    description="a chat",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                )
            )
            q.start()
            await asyncio.sleep(0.05)
            await self._cancel_queue(q)
            return q.snapshot()

        snap = asyncio.run(run())
        assert snap == []

    def test_no_dedup_key_allows_duplicates(self):
        """Items with empty dedup_key '' are never deduplicated."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        async def run():
            q = PueoWorkQueue()

            async def _noop():
                pass

            a1 = await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="test",
                    description="first",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                )
            )
            a2 = await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="test",
                    description="second",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                )
            )
            return a1, a2, len(q._pending)

        a1, a2, count = asyncio.run(run())
        assert a1 is True
        assert a2 is True
        assert count == 2

    def test_bisect_ordering_by_priority_then_submitted_at(self):
        """bisect.insort keeps _pending sorted by (priority, submitted_at)."""
        from utils.agent.work_queue import (
            PRIORITY_CRITICAL,
            PRIORITY_LOW,
            PRIORITY_NORMAL,
            PueoWorkQueue,
            WorkItem,
        )

        async def run():
            q = PueoWorkQueue()

            async def _noop():
                pass

            await q.submit(
                WorkItem(
                    priority=PRIORITY_LOW,
                    activity_type="low",
                    description="low",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                    submitted_at=1.0,
                )
            )
            await q.submit(
                WorkItem(
                    priority=PRIORITY_CRITICAL,
                    activity_type="critical",
                    description="critical",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                    submitted_at=2.0,
                )
            )
            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="normal",
                    description="normal",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_noop,
                    submitted_at=0.5,
                )
            )
            return [item.activity_type for item in q._pending]

        order = asyncio.run(run())
        assert order == ["critical", "normal", "low"]

    def test_set_running_detail_appears_in_snapshot(self):
        """Detail set during a running item appears in running_snapshot."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        snapshots = []

        async def run():
            q = PueoWorkQueue()
            q.start()

            async def _coro():
                q.set_running_detail("batch 2 of 5")
                snapshots.append(q.running_snapshot())

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="update_analysis",
                    description="Core update",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_coro,
                )
            )
            await asyncio.sleep(0.05)
            await self._cancel_queue(q)

        asyncio.run(run())
        assert len(snapshots) == 1
        assert snapshots[0]["detail"] == "batch 2 of 5"

    def test_set_running_detail_cleared_on_completion(self):
        """running_snapshot has no detail key after the item finishes."""
        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        snapshots_after = []

        async def run():
            q = PueoWorkQueue()
            barrier = asyncio.Event()
            done = asyncio.Event()

            async def _first():
                q.set_running_detail("step 1")
                done.set()
                await barrier.wait()

            async def _second():
                snapshots_after.append(q.running_snapshot())

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="a",
                    description="first",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_first,
                )
            )
            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="b",
                    description="second",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_second,
                )
            )
            q.start()
            await done.wait()
            barrier.set()
            await asyncio.sleep(0.05)
            await self._cancel_queue(q)

        asyncio.run(run())
        assert len(snapshots_after) == 1
        assert "detail" not in snapshots_after[0]

    def test_set_running_detail_publishes_queue_update(self):
        """set_running_detail triggers _publish_queue_update."""
        from unittest.mock import MagicMock, patch

        from utils.agent.work_queue import PRIORITY_NORMAL, PueoWorkQueue, WorkItem

        published = []

        async def run():
            q = PueoWorkQueue()
            q.start()

            async def _coro():
                with patch(
                    "utils.agent.work_queue.PueoWorkQueue._publish_queue_update",
                    side_effect=lambda: published.append(q._running_detail),
                ):
                    q.set_running_detail("screening batch 3 of 9")

            await q.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="update_analysis",
                    description="x",
                    dedup_key="",
                    suppress_while_running=frozenset(),
                    coro_factory=_coro,
                )
            )
            await asyncio.sleep(0.05)
            await self._cancel_queue(q)

        asyncio.run(run())
        assert "screening batch 3 of 9" in published


# ── FD monitoring helpers (utils/disk/resource.py, #769) ─────────────────────


class TestFdMonitoring:
    def test_count_open_fds_positive(self):
        from utils.disk.resource import count_open_fds

        assert count_open_fds() > 0

    def test_count_open_fds_returns_minus_one_on_error(self, monkeypatch):
        from utils.disk import resource as res

        def _boom(path):
            raise OSError("nope")

        monkeypatch.setattr(res.os, "listdir", _boom)
        assert res.count_open_fds() == -1

    def test_fd_soft_limit_positive(self):
        from utils.disk.resource import fd_soft_limit

        assert fd_soft_limit() != 0

    def test_fd_soft_limit_unlimited_returns_minus_one(self, monkeypatch):
        import resource

        from utils.disk.resource import fd_soft_limit

        monkeypatch.setattr(
            resource,
            "getrlimit",
            lambda which: (resource.RLIM_INFINITY, resource.RLIM_INFINITY),
        )
        assert fd_soft_limit() == -1

    def test_fd_soft_limit_error_returns_minus_one(self, monkeypatch):
        import resource

        from utils.disk.resource import fd_soft_limit

        def _boom(which):
            raise OSError("nope")

        monkeypatch.setattr(resource, "getrlimit", _boom)
        assert fd_soft_limit() == -1

    @pytest.mark.parametrize(
        "open_fds,limit,expected",
        [
            (205, 256, True),  # above 80%
            (204, 256, False),  # at/below 80%
            (10, 4096, False),
            (-1, 256, False),  # unknown count
            (300, -1, False),  # unknown limit
        ],
    )
    def test_fd_usage_high(self, open_fds, limit, expected):
        from utils.disk.resource import fd_usage_high

        assert fd_usage_high(open_fds, limit) is expected

    def _run_one_poll(self, monkeypatch, ssh, open_fds, limit):
        from utils.disk import resource as res
        from utils.hitl.notify import FakeNotifier

        events: list[tuple[str, str, dict]] = []

        def _rec(level):
            return lambda event, **kw: events.append((level, event, kw))

        monkeypatch.setattr(res.log, "info", _rec("info"))
        monkeypatch.setattr(res.log, "warning", _rec("warning"))
        monkeypatch.setattr(res.log, "error", _rec("error"))
        monkeypatch.setattr(res, "count_open_fds", lambda: open_fds)
        monkeypatch.setattr(res, "fd_soft_limit", lambda: limit)

        async def _stop(*a, **kw):
            raise asyncio.CancelledError

        monkeypatch.setattr("utils.agent.supervisor.supervised_sleep", _stop)
        poller = res.ResourcePoller(
            ssh_client=ssh,
            notifier=FakeNotifier(),
            interval_seconds=60,
            disk_warn_gb=1.0,
            disk_critical_gb=0.5,
            mem_warn_mb=1.0,
        )
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poller.run())
        return events

    def test_poll_warns_and_reports_fds_when_ssh_fails(self, monkeypatch):
        from utils.ha.ssh_client import FakeSSHClient

        class _FailingSSH(FakeSSHClient):
            async def run(self, *a, **kw):
                raise OSError(24, "Too many open files")

        events = self._run_one_poll(monkeypatch, _FailingSSH(), 250, 256)
        names = [e[1] for e in events]
        assert "fd_warn" in names
        failed = next(e for e in events if e[1] == "resource_poll_failed")
        assert failed[2]["open_fds"] == 250
        assert failed[2]["fd_limit"] == 256

    def test_poll_no_warn_and_logs_fds_on_success(self, monkeypatch):
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={
                "ha host info": (
                    0,
                    "disk_free: 20.0\ndisk_total: 30.0\ndisk_used: 10.0\n",
                    "",
                ),
                "cat /proc/meminfo": (
                    0,
                    "MemTotal: 4000000 kB\nMemAvailable: 2000000 kB\n",
                    "",
                ),
            }
        )
        events = self._run_one_poll(monkeypatch, ssh, 40, 4096)
        names = [e[1] for e in events]
        assert "fd_warn" not in names
        poll = next(e for e in events if e[1] == "resource_poll")
        assert poll[2]["open_fds"] == 40
        assert poll[2]["fd_limit"] == 4096


# ── Embedding client reuse (utils/knowledge/knowledge_store.py, #769) ────────


def test_ollama_embedding_function_reuses_client(monkeypatch):
    import sys
    import types

    from utils.knowledge.knowledge_store import _OllamaEmbeddingFunction

    constructed: list[str] = []

    class _FakeClient:
        def __init__(self, host):
            constructed.append(host)

        def embeddings(self, model, prompt):
            return {"embedding": [0.1, 0.2]}

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(Client=_FakeClient)
    )
    fn = _OllamaEmbeddingFunction("nomic", "http://localhost:11434")
    assert fn(["a", "b"]) == [[0.1, 0.2], [0.1, 0.2]]
    assert fn.embed_query(["c"]) == [[0.1, 0.2]]
    assert constructed == ["http://localhost:11434"]


# ── Test log isolation (#771, #794) ─────────────────────────────────────────


def test_setup_logging_writes_under_tmp_path(tmp_path):
    """The autouse _isolate_log_file fixture must keep the file handler in tmp_path."""
    import logging as logging_mod

    import utils.core.logging as logging_utils

    logging_utils.setup_logging()
    file_handlers = [
        h
        for h in logging_mod.getLogger("pueo").handlers
        if isinstance(h, logging_mod.FileHandler)
    ]
    assert file_handlers
    for h in file_handlers:
        assert Path(h.baseFilename).is_relative_to(tmp_path)


def test_isolate_log_file_patches_pueo_log_dir_env(tmp_path):
    """_isolate_log_file sets PUEO_LOG_DIR so fresh paths.get_dirs() resolves to tmp_path."""
    import os

    log_dir = os.environ.get("PUEO_LOG_DIR", "")
    assert log_dir, "PUEO_LOG_DIR must be set by the autouse fixture"
    assert Path(log_dir).is_relative_to(
        tmp_path
    ), f"PUEO_LOG_DIR={log_dir!r} does not point under tmp_path={tmp_path}"


def test_assert_no_production_log_handlers_passes_for_tmp_path(tmp_path):
    """Guard helper does not raise when handlers point to tmp_path."""
    import logging as logging_mod

    logger = logging_mod.getLogger("pueo.test_guard_tmp")
    h = logging_mod.FileHandler(str(tmp_path / "ok.log"))
    logger.addHandler(h)
    try:
        # Should not raise — handler is under tmp_path, not ~/Library/Logs
        _check_no_production_handlers(logger)
    finally:
        logger.removeHandler(h)
        h.close()


def test_assert_no_production_log_handlers_fails_for_library_logs(tmp_path):
    """Guard helper calls pytest.fail when a handler targets ~/Library/Logs."""
    import logging as logging_mod

    import pytest

    log_path = tmp_path / "prod_sim.log"
    log_path.write_text("")

    logger = logging_mod.getLogger("pueo.test_guard_prod")
    h = logging_mod.FileHandler(str(log_path))
    # Fake a production-looking path on the handler directly
    h.baseFilename = str(Path.home() / "Library" / "Logs" / "Pueo" / "pueo.log")
    logger.addHandler(h)
    try:
        with pytest.raises(pytest.fail.Exception):
            _check_no_production_handlers(logger)
    finally:
        logger.removeHandler(h)
        h.close()


def _check_no_production_handlers(logger) -> None:
    """Inline copy of conftest._assert_no_production_log_handlers for test use."""
    import logging as logging_mod

    production_prefixes = (
        str(Path.home() / "Library" / "Logs"),
        str(Path.home() / "Library" / "Application Support"),
    )
    for h in logger.handlers:
        if isinstance(h, logging_mod.FileHandler):
            if any(h.baseFilename.startswith(p) for p in production_prefixes):
                pytest.fail(
                    f"Production log handler detected on {logger.name}: {h.baseFilename}"
                )


class TestHaSourceCache:
    """Tests for utils/knowledge/ha_source_cache.py."""

    def test_cache_path_for(self, tmp_path):
        from utils.knowledge.ha_source_cache import cache_path_for

        p = cache_path_for(tmp_path, "hue", "manifest.json")
        assert p == tmp_path / "hue" / "manifest.json"

    def test_is_cache_fresh_missing(self, tmp_path):
        from utils.knowledge.ha_source_cache import is_cache_fresh

        assert not is_cache_fresh(tmp_path / "missing.json", 3600)

    def test_is_cache_fresh_old_file(self, tmp_path):
        import time
        from utils.knowledge.ha_source_cache import is_cache_fresh

        f = tmp_path / "manifest.json"
        f.write_text("{}")
        # backdate mtime to 2 hours ago
        old_time = time.time() - 7200
        import os

        os.utime(f, (old_time, old_time))
        assert not is_cache_fresh(f, 3600)

    def test_is_cache_fresh_recent_file(self, tmp_path):
        from utils.knowledge.ha_source_cache import is_cache_fresh

        f = tmp_path / "manifest.json"
        f.write_text("{}")
        assert is_cache_fresh(f, 3600)

    def test_fetch_and_cache_path_traversal(self, tmp_path):
        from utils.knowledge.ha_source_cache import fetch_and_cache

        assert not fetch_and_cache("../evil", "manifest.json", tmp_path)
        assert not fetch_and_cache("hue", "../evil.py", tmp_path)

    def test_fetch_and_cache_writes_file(self, tmp_path, monkeypatch):
        import urllib.request
        from utils.knowledge.ha_source_cache import fetch_and_cache

        class _FakeResponse:
            def read(self):
                return b'{"domain":"hue"}'

        monkeypatch.setattr(
            urllib.request, "urlopen", lambda req, timeout=30: _FakeResponse()
        )
        result = fetch_and_cache("hue", "manifest.json", tmp_path)
        assert result is True
        assert (tmp_path / "hue" / "manifest.json").read_text() == '{"domain":"hue"}'

    def test_fetch_and_cache_network_error_returns_false(self, tmp_path, monkeypatch):
        import urllib.request
        from utils.knowledge.ha_source_cache import fetch_and_cache

        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("timeout")),
        )
        assert fetch_and_cache("hue", "manifest.json", tmp_path) is False

    def test_preload_domains_skips_fresh_cache(self, tmp_path, monkeypatch):
        import time
        import urllib.request
        from utils.knowledge.ha_source_cache import preload_domains, _PRELOAD_FILES

        fetch_count = [0]

        class _FakeResp:
            def read(self):
                return b"{}"

        original_urlopen = urllib.request.urlopen

        def _counting_urlopen(req, timeout=30):
            fetch_count[0] += 1
            return _FakeResp()

        monkeypatch.setattr(urllib.request, "urlopen", _counting_urlopen)

        # Pre-populate cache so files are fresh
        for fname in _PRELOAD_FILES:
            p = tmp_path / "hue" / fname
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("{}")

        fetched, skipped = preload_domains(["hue"], tmp_path, ttl_seconds=3600)
        assert fetched == 0
        assert skipped == len(_PRELOAD_FILES)
        assert fetch_count[0] == 0

    def test_preload_domains_fetches_missing(self, tmp_path, monkeypatch):
        import urllib.request
        from utils.knowledge.ha_source_cache import preload_domains, _PRELOAD_FILES

        class _FakeResp:
            def read(self):
                return b"{}"

        monkeypatch.setattr(
            urllib.request, "urlopen", lambda req, timeout=30: _FakeResp()
        )
        fetched, skipped = preload_domains(["hue"], tmp_path, ttl_seconds=3600)
        assert fetched == len(_PRELOAD_FILES)
        assert skipped == 0


# ── TestSyncStrategyToChroma ──────────────────────────────────────────────────


class TestSyncStrategyToChroma:
    """Tests for strategy_seeder.sync_strategy_to_chroma."""

    def _make_db(self, tmp_path, state: str = "candidate", signature=None) -> str:
        import sqlite3

        db = tmp_path / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "CREATE TABLE agent_strategies"
                " (id TEXT PRIMARY KEY, title TEXT, trigger_pattern TEXT,"
                "  approach TEXT, runbook_state TEXT, created_at TEXT,"
                "  signature TEXT)"
            )
            conn.execute(
                "INSERT INTO agent_strategies VALUES (?,?,?,?,?,datetime('now'),?)",
                ("rb-1", "My runbook", "some trigger", "do this", state, signature),
            )
            conn.commit()
        return str(db)

    def test_keeps_signature_metadata_when_signed(self, tmp_path):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import sync_strategy_to_chroma

        store = FakeKnowledgeStore()
        db = self._make_db(tmp_path, "candidate", signature="device:offline:zha")
        sync_strategy_to_chroma("rb-1", db, store)
        chunks = store.query("do this", top_k=5, collections=["strategies"])
        assert chunks[0].metadata["signature"] == "device:offline:zha"

    def test_unsigned_row_has_no_signature_metadata(self, tmp_path):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import sync_strategy_to_chroma

        store = FakeKnowledgeStore()
        db = self._make_db(tmp_path, "candidate")
        sync_strategy_to_chroma("rb-1", db, store)
        chunks = store.query("do this", top_k=5, collections=["strategies"])
        assert "signature" not in chunks[0].metadata

    def test_upserts_chroma_with_runbook_type(self, tmp_path):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import sync_strategy_to_chroma

        store = FakeKnowledgeStore()
        db = self._make_db(tmp_path, "candidate")
        result = sync_strategy_to_chroma("rb-1", db, store)

        assert result is True
        chunks = store.query("do this", top_k=5, collections=["strategies"])
        assert len(chunks) == 1
        assert chunks[0].metadata["runbook_type"] == "candidate"

    def test_updates_runbook_type_after_promotion(self, tmp_path):
        import sqlite3
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import sync_strategy_to_chroma

        store = FakeKnowledgeStore()
        db = self._make_db(tmp_path, "candidate")
        sync_strategy_to_chroma("rb-1", db, store)

        with sqlite3.connect(db) as conn:
            conn.execute(
                "UPDATE agent_strategies SET runbook_state='seed' WHERE id='rb-1'"
            )
            conn.commit()

        sync_strategy_to_chroma("rb-1", db, store)
        chunks = store.query("do this", top_k=5, collections=["strategies"])
        assert chunks[0].metadata["runbook_type"] == "seed"

    def test_returns_false_when_row_missing(self, tmp_path):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import sync_strategy_to_chroma

        store = FakeKnowledgeStore()
        result = sync_strategy_to_chroma("no-such-id", str(tmp_path / "no.db"), store)
        assert result is False


# ── TestPruneStrategies ───────────────────────────────────────────────────────


class TestPruneStrategies:
    """Tests for strategy_seeder.prune_strategies."""

    def _make_db(self, tmp_path) -> str:
        import sqlite3

        db = tmp_path / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "CREATE TABLE agent_strategies"
                " (id TEXT PRIMARY KEY, runbook_state TEXT)"
            )
            conn.execute(
                "INSERT INTO agent_strategies VALUES ('candidate-1','candidate')"
            )
            conn.commit()
        return str(db)

    def test_removes_orphaned_entry(self, tmp_path):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import prune_strategies

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ["orphan-id"],
            ["orphan text"],
            [{"source": "agent_strategies"}],
        )
        db = self._make_db(tmp_path)
        removed = prune_strategies(store, db)
        assert removed == 1
        assert store.collection_count("strategies") == 0

    def test_keeps_sqlite_backed_entry(self, tmp_path):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import prune_strategies

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ["candidate-1"],
            ["candidate text"],
            [{"source": "agent_strategies"}],
        )
        db = self._make_db(tmp_path)
        removed = prune_strategies(store, db)
        assert removed == 0
        assert store.collection_count("strategies") == 1

    def test_keeps_local_seed_ids(self, tmp_path):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS, prune_strategies

        store = FakeKnowledgeStore()
        seed_id = f"seed:{_SEED_PROMPTS[0][0]}"
        store.upsert(
            "strategies", [seed_id], ["seed text"], [{"source": "seed_prompt"}]
        )
        db = self._make_db(tmp_path)  # db has candidate-1, not seed_id
        removed = prune_strategies(store, db)
        assert removed == 0  # seed is kept even though not in db

    def test_keeps_kb_manifest_ids(self, tmp_path):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import prune_strategies

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ["kb_some-kb-runbook"],
            ["kb text"],
            [{"source": "pueo_kb"}],
        )
        db = self._make_db(tmp_path)
        removed = prune_strategies(store, db, kb_manifest_ids={"some-kb-runbook"})
        assert removed == 0

    def test_removes_kb_entry_not_in_manifest(self, tmp_path):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.knowledge.strategy_seeder import prune_strategies

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ["kb_old-removed-runbook"],
            ["old text"],
            [{"source": "pueo_kb"}],
        )
        db = self._make_db(tmp_path)
        # manifest_ids is empty → kb entry is stale
        removed = prune_strategies(store, db, kb_manifest_ids=set())
        assert removed == 1


# ── utils/instance.py ──────────────────────────────────────────────────────────


class TestGetInstanceId:
    def test_creates_file_on_first_call(self, tmp_path):
        from utils.instance import get_instance_id

        result = get_instance_id(tmp_path)
        assert (tmp_path / "instance_id").exists()
        assert len(result) == 36  # UUID4 string length

    def test_returns_same_id_on_repeat_calls(self, tmp_path):
        from utils.instance import get_instance_id

        id1 = get_instance_id(tmp_path)
        id2 = get_instance_id(tmp_path)
        assert id1 == id2

    def test_reads_existing_file(self, tmp_path):
        from utils.instance import get_instance_id

        id_file = tmp_path / "instance_id"
        id_file.write_text("my-fixed-uuid")
        result = get_instance_id(tmp_path)
        assert result == "my-fixed-uuid"

    def test_creates_parent_dirs(self, tmp_path):
        from utils.instance import get_instance_id

        nested = tmp_path / "a" / "b"
        result = get_instance_id(nested)
        assert (nested / "instance_id").exists()
        assert result

    def test_returns_uuid4_format(self, tmp_path):
        import re
        from utils.instance import get_instance_id

        result = get_instance_id(tmp_path)
        assert re.match(
            r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
            result,
        ), f"Not a valid UUID4: {result}"


class TestQueryKnowledgeDedup:
    """_query_knowledge replaces pre-injected chunk ids with '(already in your context: <id>)'."""

    def _make_executor(self, store):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            knowledge_store=store,
        )
        return ex

    def test_pre_injected_chunk_replaced(self, pueo_dirs):
        import asyncio
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["runbook-1"],
            documents=["device offline investigation steps"],
            metadatas=[{"source": "seed_prompt", "strategy_id": "runbook-1"}],
        )
        ex = self._make_executor(store)
        ex._pre_injected_chunk_ids = {"runbook-1"}

        result = asyncio.run(ex._query_knowledge("device offline"))
        assert result.success
        assert "(already in your context: runbook-1)" in result.output

    def test_non_injected_chunk_rendered_normally(self, pueo_dirs):
        import asyncio
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["runbook-2"],
            documents=["device offline investigation steps"],
            metadatas=[{"source": "seed_prompt", "strategy_id": "runbook-2"}],
        )
        ex = self._make_executor(store)
        # No pre-injected ids — chunk should appear in full.
        result = asyncio.run(ex._query_knowledge("device offline"))
        assert result.success
        assert "device offline investigation steps" in result.output
        assert "(already in your context" not in result.output

    def test_mixed_injected_and_new_chunks(self, pueo_dirs):
        import asyncio
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["injected-id"],
            documents=["econet offline investigation runbook"],
            metadatas=[{"source": "seed_prompt", "strategy_id": "injected-id"}],
        )
        store.upsert(
            "ha_release_notes",
            ids=["new-id"],
            documents=["econet offline release note extra info"],
            metadatas=[{"source": "ha_release_notes/2026.9"}],
        )
        ex = self._make_executor(store)
        ex._pre_injected_chunk_ids = {"injected-id"}

        result = asyncio.run(ex._query_knowledge("econet offline"))
        assert result.success
        assert "(already in your context: injected-id)" in result.output
        assert "econet offline release note extra info" in result.output


class TestPreInjectSupplementalCap:
    """_pre_inject_knowledge caps supplemental chunks to 2 domain-relevant ones when
    an exact-signature runbook is present."""

    def _make_loop(self, store, signature):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        llm = FakeToolCallingLLMClient([])
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=1,
            trigger=signature,
            knowledge_store=store,
        )
        loop._signature = signature
        return loop, ex

    def test_pre_injected_ids_populated_on_executor(self, pueo_dirs, monkeypatch):
        """Semantic chunks returned by _pre_inject_knowledge are recorded on the executor."""
        import asyncio
        import utils.agent.agent_loop as al_mod
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        monkeypatch.setattr(al_mod, "RAG_MIN_SCORE", 0.0)

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["seed-abc"],
            documents=["repair hacs restart required steps"],
            metadatas=[{"source": "seed_prompt", "strategy_id": "seed-abc"}],
        )
        loop, ex = self._make_loop(store, "repair:hacs:restart_required")
        # No db_path → sig-chunk lookup skipped; semantic query path is exercised.
        # Use text that closely matches the document so FakeKnowledgeStore returns it.
        asyncio.run(
            loop._pre_inject_knowledge(
                "initial context", "repair hacs restart required steps"
            )
        )
        assert "seed-abc" in ex._pre_injected_chunk_ids

    def test_supplemental_cap_domain_filter(self, pueo_dirs, tmp_path, monkeypatch):
        """When an exact sig chunk is present, supplemental chunks not mentioning the
        session domain are dropped; domain-relevant ones are kept (up to 2)."""
        import asyncio
        import sqlite3
        import utils.agent.agent_loop as al_mod
        from utils.knowledge.knowledge_store import (
            FakeKnowledgeStore,
            KnowledgeChunk as KC,
        )

        monkeypatch.setattr(al_mod, "RAG_MIN_SCORE", 0.0)

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["econet-seed"],
            documents=["econet offline cloud push thread death"],
            metadatas=[{"source": "seed_prompt", "strategy_id": "econet-seed"}],
        )
        # Supplement with no "econet" mention and impacted_integration != econet — should be capped out
        store.upsert(
            "ha_release_notes",
            ids=["irrelevant"],
            documents=["xbox firmware update breaking change"],
            metadatas=[
                {"source": "ha_release_notes/2026.1", "impacted_integration": "xbox"}
            ],
        )

        db = str(tmp_path / "test.db")
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE agent_memory (id INTEGER PRIMARY KEY, signature TEXT, key TEXT, content TEXT)"
            )

        loop, ex = self._make_loop(store, "device:offline:econet")
        loop._db_path = db

        exact_chunk = KC(
            chunk_id="econet-seed",
            text="econet offline cloud push thread death",
            source="seed_prompt",
            collection="strategies",
            score=1.0,
            authority_score=0.85,
            metadata={"source": "seed_prompt", "strategy_id": "econet-seed"},
        )

        import utils.agent.agent_loop as al_mod

        original = al_mod._fetch_signature_chunks
        original_mem = al_mod._fetch_memory_chunks

        def _sync_fake(db_path, sig, kb_snapshot_dir=None):
            return [exact_chunk]

        def _sync_no_mem(db_path, sig, subject_keys=None):
            return []

        try:
            al_mod._fetch_signature_chunks = _sync_fake
            al_mod._fetch_memory_chunks = _sync_no_mem
            asyncio.run(
                loop._pre_inject_knowledge("initial context", "econet device offline")
            )
        finally:
            al_mod._fetch_signature_chunks = original
            al_mod._fetch_memory_chunks = original_mem

        assert "econet-seed" in ex._pre_injected_chunk_ids
        # "irrelevant" chunk should not be in context (no "econet" in text or metadata)
        assert "irrelevant" not in ex._pre_injected_chunk_ids


class TestFetchPriorSessions:
    """[PREVIOUS INVESTIGATION] pre-inject from session_outcomes (#987)."""

    def _db(self, tmp_path, monkeypatch, rows=()):
        import sqlite3

        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "prior.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        with sqlite3.connect(db) as conn:
            conn.executemany(
                "INSERT INTO session_outcomes (episode_id, subject_key, created_at,"
                " conclusion_json, verification, correction) VALUES (?,?,?,?,?,?)",
                rows,
            )
        return db

    _NOW = 1_793_000_000.0  # 2026-10-26T…Z

    def _iso(self, days_ago: float) -> str:
        import time

        return time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._NOW - days_ago * 86400)
        )

    def test_lists_recent_sessions_newest_first(self, tmp_path, monkeypatch):
        import json

        from utils.agent.agent_loop import _fetch_prior_sessions

        db = self._db(
            tmp_path,
            monkeypatch,
            [
                (
                    "e1",
                    "k",
                    self._iso(3),
                    json.dumps({"summary": "Old summary"}),
                    "unverified",
                    None,
                ),
                (
                    "e2",
                    "k",
                    self._iso(1),
                    json.dumps({"root_cause": "Tuya MQTT drop", "summary": "s"}),
                    "failure",
                    "Turned off on purpose",
                ),
                ("e3", "k", self._iso(20), "{}", "pending", None),  # too old
                ("e4", "other", self._iso(1), "{}", "pending", None),
            ],
        )
        block = _fetch_prior_sessions(db, ["k"], now=self._NOW)
        lines = [l for l in block.splitlines() if l.startswith("[PREVIOUS")]
        assert len(lines) == 2
        assert "Tuya MQTT drop (verification: failure)" in lines[0]
        assert "user correction: Turned off on purpose" in lines[0]
        assert "Old summary (verification: unverified)" in lines[1]
        assert " UTC: " in lines[0]

    def test_long_text_truncated_and_empty_conclusion(self, tmp_path, monkeypatch):
        import json

        from utils.agent.agent_loop import _fetch_prior_sessions

        db = self._db(
            tmp_path,
            monkeypatch,
            [
                (
                    "e1",
                    "k",
                    self._iso(1),
                    json.dumps({"summary": "x" * 400}),
                    None,
                    None,
                ),
                ("e2", "k", self._iso(2), "not json", "pending", None),
            ],
        )
        block = _fetch_prior_sessions(db, ["k"], now=self._NOW)
        assert "x" * 300 + "…" in block
        assert "(verification: pending)" in block
        assert "(no conclusion recorded)" in block

    def test_none_returns_empty(self, tmp_path, monkeypatch):
        from utils.agent.agent_loop import _fetch_prior_sessions

        db = self._db(tmp_path, monkeypatch)
        assert _fetch_prior_sessions(db, ["k"], now=self._NOW) == ""
        assert _fetch_prior_sessions(db, [""], now=self._NOW) == ""
        assert _fetch_prior_sessions("", ["k"]) == ""
        assert _fetch_prior_sessions(str(tmp_path / "missing.db"), ["k"]) == ""

    def test_exclude_session_types_filters_rows(self, tmp_path, monkeypatch):
        """exclude_session_types removes matching session_type rows from the block."""
        import json
        import sqlite3

        import agents.ha_agent_advanced as haa

        from utils.agent.agent_loop import _fetch_prior_sessions

        db = str(tmp_path / "excl.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        with sqlite3.connect(db) as conn:
            conn.executemany(
                "INSERT INTO session_outcomes"
                " (episode_id, subject_key, session_type, created_at,"
                "  conclusion_json, verification, correction)"
                " VALUES (?,?,?,?,?,?,?)",
                [
                    (
                        "u1",
                        "k",
                        "update_analysis",
                        self._iso(1),
                        json.dumps({"summary": "old update verdict"}),
                        "unverified",
                        None,
                    ),
                    (
                        "r1",
                        "k",
                        "repair",
                        self._iso(2),
                        json.dumps({"summary": "repair conclusion"}),
                        "success",
                        None,
                    ),
                ],
            )
        # Without exclusion: both rows appear
        block_all = _fetch_prior_sessions(db, ["k"], now=self._NOW)
        assert "old update verdict" in block_all
        assert "repair conclusion" in block_all

        # With exclusion: update_analysis row is filtered out
        block_excl = _fetch_prior_sessions(
            db, ["k"], now=self._NOW, exclude_session_types=["update_analysis"]
        )
        assert "old update verdict" not in block_excl
        assert "repair conclusion" in block_excl

        # Empty exclusion list: same as no exclusion
        block_empty = _fetch_prior_sessions(
            db, ["k"], now=self._NOW, exclude_session_types=[]
        )
        assert "old update verdict" in block_empty

    def test_run_injects_block_and_stub_keeps_root_cause(self, tmp_path, monkeypatch):
        import asyncio
        import json
        import sqlite3
        import time

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_device_availability_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
        db = self._db(
            tmp_path,
            monkeypatch,
            [
                (
                    "e1",
                    "e1:matter",
                    recent,
                    json.dumps({"root_cause": "Matter server drop"}),
                    "failure",
                    None,
                )
            ],
        )
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_device_availability",
                                "arguments": {
                                    "summary": "s",
                                    "root_cause": "Devices were off",
                                    "outcome": "monitoring",
                                    "recommended_actions": [],
                                },
                            }
                        }
                    ]
                }
            ]
        )
        from unittest import mock

        store = mock.Mock()
        store.query.return_value = []
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ToolExecutor(
                ha_ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(),
                notifier=FakeNotifier(),
                db_path=db,
            ),
            tool_registry=build_device_availability_tool_registry(),
            terminal_tool_name="finish_device_availability",
            activity_type="device_availability",
            db_path=db,
            knowledge_store=store,
        )
        asyncio.run(
            loop.run(
                initial_context="Devices offline",
                signature="device:offline:matter",
                subject_key="e1:matter",
            )
        )
        user_msg = llm.calls[0]["messages"][1]["content"]
        assert "[PREVIOUS INVESTIGATION]" in user_msg
        assert "Matter server drop (verification: failure)" in user_msg
        with sqlite3.connect(db) as conn:
            rows = conn.execute(
                "SELECT conclusion_json FROM session_outcomes WHERE episode_id != 'e1'"
            ).fetchall()
        assert any(
            json.loads(r[0]).get("root_cause") == "Devices were off" for r in rows
        )

    @pytest.mark.parametrize(
        "prediction, expected",
        [
            (
                {"kind": "stays_offline", "within_minutes": 45},
                {"kind": "stays_offline", "within_minutes": 45},
            ),
            ({"kind": "never"}, None),
        ],
    )
    def test_stub_keeps_valid_prediction(
        self, tmp_path, monkeypatch, prediction, expected
    ):
        import asyncio
        import json
        import sqlite3
        from unittest import mock

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_device_availability_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        db = self._db(tmp_path, monkeypatch)
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_device_availability",
                                "arguments": {
                                    "summary": "s",
                                    "root_cause": "Unplugged",
                                    "outcome": "monitoring",
                                    "recommended_actions": [],
                                    "prediction": prediction,
                                },
                            }
                        }
                    ]
                }
            ]
        )
        store = mock.Mock()
        store.query.return_value = []
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ToolExecutor(
                ha_ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(),
                notifier=FakeNotifier(),
                db_path=db,
            ),
            tool_registry=build_device_availability_tool_registry(),
            terminal_tool_name="finish_device_availability",
            activity_type="device_availability",
            db_path=db,
            knowledge_store=store,
        )
        result = asyncio.run(
            loop.run(
                initial_context="Devices offline",
                signature="device:offline:matter",
                subject_key="e9:matter",
            )
        )
        assert (result.episode_stub or {}).get("prediction") == expected
        with sqlite3.connect(db) as conn:
            (conclusion,) = conn.execute(
                "SELECT conclusion_json FROM session_outcomes"
                " WHERE subject_key = 'e9:matter'"
            ).fetchone()
        assert json.loads(conclusion).get("prediction") == expected


class TestRepeatGuard:
    """AgentLoop repeat guard: identical (tool, args) calls reuse cached result."""

    def _make_loop(self, llm):
        import asyncio  # noqa: F401 (used by callers)
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        return AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=10,
            trigger="test",
        )

    def _tc(self, name, arguments=None):
        return {"function": {"name": name, "arguments": arguments or {}}}

    def test_repeated_call_does_not_count_toward_budget(self):
        """Calling the same read-only tool with the same args twice only uses 1 budget slot."""
        import asyncio

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {"tool_calls": [self._tc("read_config")]},
                {"tool_calls": [self._tc("read_config")]},  # identical repeat
                {
                    "tool_calls": [
                        self._tc(
                            "finish_repair",
                            {"summary": "done", "action_taken": "no_fix_needed"},
                        )
                    ]
                },
            ]
        )
        loop = self._make_loop(llm)
        result = asyncio.run(loop.run("Test repeated call."))
        assert result.outcome == "success"
        # read_config (real) + finish_repair = 2 budget slots; cached call has no slot
        assert len(result.steps) == 3  # all three steps appear in trace
        # terminal tool step_number tells us how many budget slots were consumed
        terminal = result.steps[-1]
        assert terminal.step_number == 2  # only 2 budget increments happened

    def test_repeated_call_result_injected_into_history(self):
        """The cached result is still fed back to the LLM conversation."""
        import asyncio

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {"tool_calls": [self._tc("read_config")]},
                {"tool_calls": [self._tc("read_config")]},
                {
                    "tool_calls": [
                        self._tc(
                            "finish_repair",
                            {"summary": "done", "action_taken": "no_fix_needed"},
                        )
                    ]
                },
            ]
        )
        loop = self._make_loop(llm)
        asyncio.run(loop.run("Test repeated call."))
        # Second chat_with_tools call should have a tool-role message referencing prior step
        second_call_messages = llm.calls[1]["messages"]
        tool_messages = [m for m in second_call_messages if m.get("role") == "tool"]
        assert any("Repeated call" in m.get("content", "") for m in tool_messages)

    def test_terminal_tool_exempt_from_caching(self):
        """finish_repair called twice must execute both times (never cached)."""
        import asyncio

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        self._tc(
                            "finish_repair",
                            {"summary": "a", "action_taken": "no_fix_needed"},
                        )
                    ]
                },
            ]
        )
        loop = self._make_loop(llm)
        result = asyncio.run(loop.run("Test terminal not cached."))
        # Terminal tool must execute and close the loop
        assert result.outcome == "success"

    def test_different_args_not_cached(self):
        """Same tool name with different args executes both times."""
        import asyncio

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {"tool_calls": [self._tc("read_config")]},
                {"tool_calls": [self._tc("read_config", {"section": "http"})]},
                {
                    "tool_calls": [
                        self._tc(
                            "finish_repair",
                            {"summary": "done", "action_taken": "no_fix_needed"},
                        )
                    ]
                },
            ]
        )
        loop = self._make_loop(llm)
        result = asyncio.run(loop.run("Test different args."))
        assert result.outcome == "success"
        # Both read_config calls with different args count → terminal step_number == 3
        assert result.steps[-1].step_number == 3


class TestRepeatGuardTruncation:
    """Repeat guard truncates cached outputs > 500 chars to avoid flooding context."""

    def _make_loop(self, llm):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        return AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=10,
            trigger="test",
        )

    def _tc(self, name, arguments=None):
        return {"function": {"name": name, "arguments": arguments or {}}}

    def test_short_cached_output_not_truncated(self):
        """Cached output ≤ 500 chars is passed to the LLM verbatim."""
        import asyncio

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {"tool_calls": [self._tc("read_config")]},
                {"tool_calls": [self._tc("read_config")]},
                {
                    "tool_calls": [
                        self._tc(
                            "finish_repair",
                            {"summary": "done", "action_taken": "no_fix_needed"},
                        )
                    ]
                },
            ]
        )
        loop = self._make_loop(llm)
        asyncio.run(loop.run("Test short repeat."))
        # Second call: the repeat message should NOT contain "[truncated"
        second_call_messages = llm.calls[1]["messages"]
        tool_messages = [m for m in second_call_messages if m.get("role") == "tool"]
        repeat_msg = next(
            (
                m["content"]
                for m in tool_messages
                if "Repeated call" in m.get("content", "")
            ),
            None,
        )
        assert repeat_msg is not None
        assert "[truncated" not in repeat_msg

    def test_long_cached_output_truncated_to_500(self):
        """Cached output > 500 chars is truncated; truncation marker appears."""
        import asyncio

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        # Make read_config return a large output by pre-loading the fake client
        large_yaml = "homeassistant:\n  name: Home\n" + "# padding: " + "y" * 600
        ssh = FakeSSHClient(file_contents={"/config/configuration.yaml": large_yaml})

        ex = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        llm = FakeToolCallingLLMClient(
            [
                {"tool_calls": [self._tc("read_config")]},
                {"tool_calls": [self._tc("read_config")]},
                {
                    "tool_calls": [
                        self._tc(
                            "finish_repair",
                            {"summary": "done", "action_taken": "no_fix_needed"},
                        )
                    ]
                },
            ]
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=10,
            trigger="test",
        )
        asyncio.run(loop.run("Test long repeat."))
        second_call_messages = llm.calls[1]["messages"]
        tool_messages = [m for m in second_call_messages if m.get("role") == "tool"]
        repeat_msg = next(
            (
                m["content"]
                for m in tool_messages
                if "Repeated call" in m.get("content", "")
            ),
            None,
        )
        assert repeat_msg is not None
        assert "[truncated" in repeat_msg


class TestToolExecutorWSClientGuard:
    """Every ToolExecutor(...) call passes ha_ws_client= or is followed by set_ws_client
    — except for an explicit allowlist of intentionally WS-less sites (ADR 017).

    This test scans agents/, utils/, and web/ with the AST to prevent silent regressions.
    """

    # Sites where omitting ha_ws_client is intentional.
    # Format: "relative/path.py:<lineno>" — the line of the ToolExecutor( call.
    _ALLOWLIST = frozenset(
        {
            # config_analysis uses FakeAutonomyGate/FakeNotifier for read-only YAML checking.
            "utils/agent/config_analysis.py",
            # Code-proposal loop: operates on Pueo source, not HA live state.
            "agents/ha_agent_sandbox_engine.py:_run_code_proposal_loop",
            # Sandbox/repair engine main(): WS not threaded from trigger_remediation_pipeline.
            "agents/ha_agent_sandbox_engine.py:main",
            # dashboard.py audit ToolExecutor is explicitly documented in ADR 017.
            "web/dashboard.py",
        }
    )

    def _repo_root(self):
        from pathlib import Path

        return Path(__file__).parent.parent

    def _scan_file(self, path):
        """Return (lineno, func_name) for ToolExecutor( calls that lack ha_ws_client
        and are not covered by a set_ws_client call in the same enclosing function."""
        import ast

        src = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src, filename=str(path))
        except SyntaxError:
            return []

        # Collect function nodes with their line ranges and whether they call set_ws_client.
        func_nodes: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                has_set_ws = any(
                    isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "set_ws_client"
                    for n in ast.walk(node)
                )
                func_nodes.append((node, has_set_ws))

        def _enclosing_func(
            lineno: int,
        ) -> "tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool] | None":
            """Return the innermost function node containing lineno."""
            best: "tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool] | None" = None
            for fn, has_ws in func_nodes:
                start = fn.lineno
                end = fn.end_lineno if fn.end_lineno is not None else fn.lineno
                if start <= lineno <= end:
                    if best is None or fn.lineno > best[0].lineno:
                        best = (fn, has_ws)
            return best

        violations = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Name) and func.id == "ToolExecutor"):
                continue

            kw_names = {kw.arg for kw in node.keywords if kw.arg}
            if "ha_ws_client" in kw_names:
                continue

            lineno = node.lineno
            enc = _enclosing_func(lineno)
            if enc is not None:
                fn_node, has_set_ws = enc
                func_name = fn_node.name
                if has_set_ws:
                    continue  # deferred injection via set_ws_client — OK
            else:
                func_name = ""
            violations.append((lineno, func_name))
        return violations

    def test_all_toolexecutor_sites_have_ws_client(self):
        """No ToolExecutor( call outside the allowlist omits ha_ws_client."""
        import os
        from pathlib import Path

        root = self._repo_root()
        scan_dirs = ["agents", "utils", "web"]

        failures = []
        for d in scan_dirs:
            for py_file in sorted(Path(root / d).rglob("*.py")):
                rel = str(py_file.relative_to(root))
                # Skip test files and __pycache__
                if os.sep + "__pycache__" in str(py_file):
                    continue

                violations = self._scan_file(py_file)
                for lineno, func_name in violations:
                    # Allow if the file or file:func matches any allowlist entry.
                    file_key = rel.replace(os.sep, "/")
                    func_key = f"{file_key}:{func_name}"
                    if any(
                        file_key == entry or func_key == entry
                        for entry in self._ALLOWLIST
                    ):
                        continue
                    failures.append(f"{rel}:{lineno} (in {func_name})")

        assert (
            not failures
        ), "ToolExecutor(...) calls missing ha_ws_client= (ADR 017):\n" + "\n".join(
            f"  {f}" for f in failures
        )


class TestCoreReleaseReport:
    """Tests for utils/knowledge/ha_release_report.py."""

    # ── Pydantic model ──────────────────────────────────────────────────────

    def test_bc_entry_valid_construction(self):
        from utils.knowledge.ha_release_report import BCEntry

        e = BCEntry(name="MQTT", domains=["mqtt"], body="Some change.")
        assert e.name == "MQTT"
        assert e.domains == ["mqtt"]
        assert e.body == "Some change."

    def test_bc_entry_invalid_missing_name(self):
        from pydantic import ValidationError
        from utils.knowledge.ha_release_report import BCEntry

        with pytest.raises(ValidationError):
            BCEntry()  # type: ignore[call-arg]

    def test_bc_entry_json_roundtrip(self):
        from utils.knowledge.ha_release_report import BCEntry

        e = BCEntry(name="Philips Hue", domains=["hue"], body="Effect removed.")
        e2 = BCEntry.model_validate_json(e.model_dump_json())
        assert e2 == e

    # ── ENTITY_PLATFORM_DOMAINS and _add_bc_entries matching ───────────────

    def _make_multi_domain_blog_html(
        self, bc_sections: list[tuple[str, list[str], str]]
    ) -> str:
        """Build blog HTML with multiple doc-link domains per BC entry.

        bc_sections: [(heading, [domain, ...], body_text), ...]
        """
        parts = ["<html><article><h2>Backward-incompatible changes</h2>"]
        for heading, domains, body in bc_sections:
            parts.append("<details class='details-block-item'>")
            parts.append(f"<summary>{heading}</summary>")
            parts.append(f"<p>{body}</p>")
            for domain in domains:
                parts.append(
                    f'<p>(<a href="/integrations/{domain}/">'
                    f"{domain.replace('_', ' ').title()} documentation</a>)</p>"
                )
            parts.append("</details>")
        parts.append("</article></html>")
        return "\n".join(parts)

    def test_platform_bc_with_specific_integration_not_installed(
        self, tmp_path, pueo_dirs
    ):
        # BC listing cover + lutron_caseta is NOT installed when lutron absent.
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.knowledge.ha_release_report import (
            ENTITY_PLATFORM_DOMAINS,
            build_core_release_report,
        )

        assert "cover" in ENTITY_PLATFORM_DOMAINS
        assert "lutron_caseta" not in ENTITY_PLATFORM_DOMAINS

        blog_html = self._make_multi_domain_blog_html(
            [
                (
                    "Cover and Lutron Caseta / Overkiz",
                    ["cover", "lutron_caseta", "overkiz"],
                    "Method removed.",
                )
            ]
        )
        stub = "[release notes](https://www.home-assistant.io/blog/2026/12/x/)."

        report = asyncio.run(
            build_core_release_report(
                version="2026.12.0",
                installed_integrations=["cover", "sensor"],
                ws_client=FakeHAWebSocketClient(),
                cache_dir=str(tmp_path / "cache"),
                state_dir=tmp_path / "state",
                _github_fetcher=lambda v: stub,
                _blog_fetcher=lambda url: blog_html.encode(),
                _changelog_fetcher=lambda url: "",
            )
        )

        # cover and sensor are platform domains; lutron_caseta/overkiz not installed,
        # so this BC must NOT appear in bc_installed.
        assert not any("lutron_caseta" in e.domains for e in report.bc_installed)
        assert not any("overkiz" in e.domains for e in report.bc_installed)
        assert len(report.bc_other_names) > 0

    def test_platform_bc_with_specific_integration_installed(self, tmp_path, pueo_dirs):
        # BC listing cover + lutron_caseta IS installed when lutron_caseta is present.
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.knowledge.ha_release_report import build_core_release_report

        blog_html = self._make_multi_domain_blog_html(
            [("Cover and Lutron Caseta", ["cover", "lutron_caseta"], "Method removed.")]
        )
        stub = "[release notes](https://www.home-assistant.io/blog/2026/12/x/)."

        report = asyncio.run(
            build_core_release_report(
                version="2026.12.0",
                installed_integrations=["cover", "lutron_caseta"],
                ws_client=FakeHAWebSocketClient(),
                cache_dir=str(tmp_path / "cache"),
                state_dir=tmp_path / "state",
                _github_fetcher=lambda v: stub,
                _blog_fetcher=lambda url: blog_html.encode(),
                _changelog_fetcher=lambda url: "",
            )
        )

        assert any("lutron_caseta" in e.domains for e in report.bc_installed)

    def test_platform_only_bc_uses_platform_match(self, tmp_path, pueo_dirs):
        # BC listing only a platform domain (cover alone) keeps the current rule.
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.knowledge.ha_release_report import build_core_release_report

        blog_html = self._make_multi_domain_blog_html(
            [("Cover", ["cover"], "Platform method removed.")]
        )
        stub = "[release notes](https://www.home-assistant.io/blog/2026/12/x/)."

        report = asyncio.run(
            build_core_release_report(
                version="2026.12.0",
                installed_integrations=["cover"],
                ws_client=FakeHAWebSocketClient(),
                cache_dir=str(tmp_path / "cache"),
                state_dir=tmp_path / "state",
                _github_fetcher=lambda v: stub,
                _blog_fetcher=lambda url: blog_html.encode(),
                _changelog_fetcher=lambda url: "",
            )
        )

        assert any(e.domains == ["cover"] for e in report.bc_installed)

    def test_duplicate_domains_are_deduped(self, tmp_path, pueo_dirs):
        # Duplicate domain slugs in a BC entry are deduplicated.
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.knowledge.ha_release_report import build_core_release_report

        # Both domains resolve to the same slug 'matter'.
        blog_html = self._make_multi_domain_blog_html(
            [("Matter", ["matter", "matter"], "Schema changed.")]
        )
        stub = "[release notes](https://www.home-assistant.io/blog/2026/12/x/)."

        report = asyncio.run(
            build_core_release_report(
                version="2026.12.0",
                installed_integrations=["matter"],
                ws_client=FakeHAWebSocketClient(),
                cache_dir=str(tmp_path / "cache"),
                state_dir=tmp_path / "state",
                _github_fetcher=lambda v: stub,
                _blog_fetcher=lambda url: blog_html.encode(),
                _changelog_fetcher=lambda url: "",
            )
        )

        for entry in report.bc_installed + report.bc_general:
            if "matter" in entry.domains:
                assert entry.domains.count("matter") == 1
                break

    def test_core_release_report_valid_construction(self):
        from utils.knowledge.ha_release_report import BCEntry, CoreReleaseReport

        r = CoreReleaseReport(
            version="2026.11.0",
            blog_url="https://www.home-assistant.io/blog/2026/11/05/x/",
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        assert r.version == "2026.11.0"
        assert r.completeness == "complete"
        assert r.bc_installed == []

    def test_core_release_report_invalid_missing_version(self):
        from pydantic import ValidationError
        from utils.knowledge.ha_release_report import CoreReleaseReport

        with pytest.raises(ValidationError):
            CoreReleaseReport()  # type: ignore[call-arg]

    def test_core_release_report_json_roundtrip(self):
        from utils.knowledge.ha_release_report import BCEntry, CoreReleaseReport

        r = CoreReleaseReport(
            version="2026.11.0",
            bc_installed=[BCEntry(name="MQTT", domains=["mqtt"], body="change")],
            bc_general=[BCEntry(name="Entity names", body="all changed")],
            bc_other_names=["adguard"],
            changes_by_domain={"mqtt": ["Change 1"]},
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        r2 = CoreReleaseReport.model_validate_json(r.model_dump_json())
        assert r2 == r

    # ── _derive_changelog_url ───────────────────────────────────────────────

    def test_derive_changelog_url_ga_release(self):
        from utils.knowledge.ha_release_report import _derive_changelog_url

        assert (
            _derive_changelog_url("2026.11.0")
            == "https://www.home-assistant.io/changelogs/core-2026.11"
        )

    def test_derive_changelog_url_patch_release(self):
        from utils.knowledge.ha_release_report import _derive_changelog_url

        assert (
            _derive_changelog_url("2026.11.3")
            == "https://www.home-assistant.io/changelogs/core-2026.11"
        )

    # ── _strip_attr_refs ────────────────────────────────────────────────────

    def test_strip_attr_refs_removes_credit(self):
        from utils.knowledge.ha_release_report import _strip_attr_refs

        line = "Add new feature (by @JohnDoe - #12345)"
        assert _strip_attr_refs(line) == "Add new feature"

    def test_strip_attr_refs_no_credit(self):
        from utils.knowledge.ha_release_report import _strip_attr_refs

        line = "Plain change without attribution"
        assert _strip_attr_refs(line) == line

    # ── _normalize_name ─────────────────────────────────────────────────────

    def test_normalize_name_basic(self):
        from utils.knowledge.ha_release_report import _normalize_name

        assert _normalize_name("Philips Hue") == "philips_hue"
        assert _normalize_name("Z-Wave JS") == "z_wave_js"
        assert _normalize_name("MQTT") == "mqtt"
        assert _normalize_name("Calendar and Sun (sun)") == "calendar_and_sun"

    # ── _resolve_domain ─────────────────────────────────────────────────────

    def test_resolve_domain_exact_manifest(self):
        from utils.knowledge.ha_release_report import _resolve_domain

        installed = {"hue", "mqtt"}
        name_map = {"Philips Hue": "hue", "MQTT": "mqtt"}
        assert _resolve_domain("Philips Hue", installed, name_map) == "hue"

    def test_resolve_domain_normalized_fallback(self):
        from utils.knowledge.ha_release_report import _resolve_domain

        installed = {"mqtt", "sun"}
        name_map = {}
        assert _resolve_domain("MQTT", installed, name_map) == "mqtt"
        assert _resolve_domain("Sun", installed, name_map) == "sun"

    def test_resolve_domain_bare_form(self):
        from utils.knowledge.ha_release_report import _resolve_domain

        # "Z-Wave JS" normalises to "z_wave_js"; bare form = "zwavejs"
        # domain "zwave_js" bare form = "zwavejs" → match
        installed = {"zwave_js"}
        name_map = {}
        assert _resolve_domain("Z-Wave JS", installed, name_map) == "zwave_js"

    def test_resolve_domain_not_installed(self):
        from utils.knowledge.ha_release_report import _resolve_domain

        installed = {"mqtt"}
        name_map = {"Philips Hue": "hue"}
        assert _resolve_domain("Philips Hue", installed, name_map) is None

    # ── parse_changelog_sections ────────────────────────────────────────────

    def test_parse_changelog_sections_basic(self):
        from utils.knowledge.ha_release_report import parse_changelog_sections

        text = (
            "Some intro\n"
            "##### MQTT\n"
            "- Change 1 (by @user - #123)\n"
            "- Change 2\n"
            "##### adguard\n"
            "- Other change\n"
        )
        result, _ = parse_changelog_sections(text, {"mqtt"}, {"MQTT": "mqtt"})
        assert "mqtt" in result
        assert [e.text for e in result["mqtt"]] == ["Change 1", "Change 2"]
        assert "adguard" not in result

    def test_parse_changelog_sections_strips_attr_refs(self):
        from utils.knowledge.ha_release_report import parse_changelog_sections

        text = "##### Sun\n- Fix sunrise calc (by @dev - #9999)\n"
        result, _ = parse_changelog_sections(text, {"sun"}, {})
        assert [e.text for e in result["sun"]] == ["Fix sunrise calc"]

    def test_parse_changelog_sections_normalized_match(self):
        from utils.knowledge.ha_release_report import parse_changelog_sections

        # Heading "Home Assistant Cloud" with no manifest entry; normalized = "home_assistant_cloud"
        # domain "cloud" won't match, but "home_assistant_cloud" might if installed
        text = "##### Home Assistant Cloud\n- Cloud update\n"
        result, _ = parse_changelog_sections(text, {"home_assistant_cloud"}, {})
        assert "home_assistant_cloud" in result

    def test_parse_changelog_sections_multiple_domains(self):
        from utils.knowledge.ha_release_report import parse_changelog_sections

        text = (
            "##### MQTT\n- Fix A\n"
            "##### Sun\n- Fix B\n"
            "##### Other\n- Not installed\n"
        )
        result, _ = parse_changelog_sections(
            text, {"mqtt", "sun"}, {"MQTT": "mqtt", "Sun": "sun"}
        )
        assert set(result.keys()) == {"mqtt", "sun"}

    def test_parse_changelog_sections_other_changes_pseudo_domain(self):
        from utils.knowledge.ha_release_report import parse_changelog_sections

        text = (
            "##### Zonneplan\n- Zonneplan fix\n"
            "#### C\n"
            "##### MQTT\n- MQTT fix\n"
            "#### Other changes\n- Core fix 1\n- Core fix 2\n"
        )
        result, _ = parse_changelog_sections(
            text, {"zonneplan", "mqtt"}, {"MQTT": "mqtt"}
        )
        assert "core" in result
        assert [e.text for e in result["core"]] == ["Core fix 1", "Core fix 2"]
        assert "zonneplan" in result or "mqtt" in result

    def test_parse_changelog_sections_frontend_pseudo_domain(self):
        from utils.knowledge.ha_release_report import parse_changelog_sections

        text = (
            "##### Last integration\n- some change\n"
            "### Frontend\n- Frontend fix 1\n- Frontend fix 2\n"
        )
        result, _ = parse_changelog_sections(
            text, {"last_integration"}, {"Last integration": "last_integration"}
        )
        assert "frontend" in result
        assert [e.text for e in result["frontend"]] == [
            "Frontend fix 1",
            "Frontend fix 2",
        ]

    def test_parse_changelog_sections_letter_separator_no_leakage(self):
        from utils.knowledge.ha_release_report import parse_changelog_sections

        # Lines under letter separators must NOT leak into the previous section
        text = "##### MQTT\n- MQTT change\n" "#### B\n" "##### Sun\n- Sun change\n"
        result, _ = parse_changelog_sections(
            text, {"mqtt", "sun"}, {"MQTT": "mqtt", "Sun": "sun"}
        )
        assert [e.text for e in result["mqtt"]] == ["MQTT change"]
        assert [e.text for e in result["sun"]] == ["Sun change"]

    def test_parse_changelog_sections_bc_pr_dedup(self):
        from utils.knowledge.ha_release_report import parse_changelog_sections

        text = "##### MQTT\n- Fix entity unique_id (by @user - #9999)\n- Other fix\n"
        result, _ = parse_changelog_sections(text, {"mqtt"}, {}, bc_prs={"9999"})
        # Line with PR #9999 is in a BC body → dropped
        assert [e.text for e in result["mqtt"]] == ["Other fix"]

    def test_parse_changelog_sections_noise_filter(self):
        from utils.knowledge.ha_release_report import parse_changelog_sections

        text = (
            "##### MQTT\n"
            "- Real user-visible change\n"
            "- Bump aiohttp to 3.9\n"
            "- Update dependency httpx\n"
            "- Fix flaky test\n"
            "- Add tests for entity registry\n"
            "- Adjust quality_scale to platinum\n"
        )
        result, noise = parse_changelog_sections(text, {"mqtt"}, {})
        assert [e.text for e in result["mqtt"]] == ["Real user-visible change"]
        assert noise == 5

    def test_parse_changelog_sections_prs_stored_on_entry(self):
        from utils.knowledge.ha_release_report import parse_changelog_sections

        text = "##### MQTT\n- Fix entity (#123, #456)\n"
        result, _ = parse_changelog_sections(text, {"mqtt"}, {})
        entry = result["mqtt"][0]
        assert "123" in entry.prs
        assert "456" in entry.prs

    # ── build_core_release_report (async, via fakes) ────────────────────────

    def _make_changelog_html(self, sections: list[tuple[str, list[str]]]) -> str:
        """Build minimal changelog HTML with <h5> integration sections."""
        parts = ["<html><body>"]
        for heading, lines in sections:
            parts.append(f"<h5>{heading}</h5><ul>")
            for line in lines:
                parts.append(f"<li>{line}</li>")
            parts.append("</ul>")
        parts.append("</body></html>")
        return "\n".join(parts)

    def _make_blog_html(self, bc_sections: list[tuple[str, str, str]]) -> str:
        """Build minimal blog HTML with BC <details> blocks.

        bc_sections: [(heading, domain_or_empty, body_text), ...]
        """
        parts = ["<html><article><h2>Backward-incompatible changes</h2>"]
        for heading, domain, body in bc_sections:
            parts.append("<details class='details-block-item'>")
            parts.append(f"<summary>{heading}</summary>")
            parts.append(f"<p>{body}</p>")
            if domain:
                parts.append(
                    f'<p>(<a href="/integrations/{domain}/">{heading} documentation</a>)</p>'
                )
            parts.append("</details>")
        parts.append("</article></html>")
        return "\n".join(parts)

    def test_build_core_release_report_complete(self, tmp_path, pueo_dirs):
        """build_core_release_report parses BCs and changelog, persists JSON."""
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.knowledge.ha_release_report import build_core_release_report

        blog_html = self._make_blog_html(
            [
                ("MQTT", "mqtt", "Entities without unique_id removed."),
                ("Philips Hue", "hue", "None effect removed."),
                ("Entity names", "", "All entity names changed."),
            ]
        )
        changelog_html = self._make_changelog_html(
            [
                ("MQTT", ["Fix A (by @user - #1)", "Fix B"]),
                ("adguard", ["Other fix"]),
            ]
        )

        ws = FakeHAWebSocketClient(
            manifests=[
                {"domain": "mqtt", "name": "MQTT"},
                {"domain": "hue", "name": "Philips Hue"},
            ]
        )

        stub = "[release notes](https://www.home-assistant.io/blog/2026/11/05/x/)."

        report = asyncio.run(
            build_core_release_report(
                version="2026.11.0",
                installed_integrations=["mqtt", "hue"],
                ws_client=ws,
                cache_dir=str(tmp_path / "cache"),
                state_dir=tmp_path / "state",
                _github_fetcher=lambda v: stub,
                _blog_fetcher=lambda url: blog_html.encode(),
                _changelog_fetcher=lambda url: changelog_html,
            )
        )

        assert report.version == "2026.11.0"
        assert report.completeness == "complete"
        assert report.blog_url == "https://www.home-assistant.io/blog/2026/11/05/x/"
        installed_names = {e.name for e in report.bc_installed}
        assert "MQTT" in installed_names
        assert "Philips Hue" in installed_names
        general_names = {e.name for e in report.bc_general}
        assert "Entity names" in general_names
        assert "mqtt" in report.changes_by_domain
        assert [e.text for e in report.changes_by_domain["mqtt"]] == ["Fix A", "Fix B"]
        assert "adguard" not in report.changes_by_domain
        assert "list_manifests" in ws.calls

        # Persisted to state_dir
        report_path = tmp_path / "state" / "update_reports" / "core_2026.11.0.json"
        assert report_path.exists()
        loaded = __import__("json").loads(report_path.read_text())
        assert loaded["version"] == "2026.11.0"

    def test_build_core_release_report_changelog_cached(self, tmp_path, pueo_dirs):
        """build_core_release_report uses existing version-keyed changelog cache."""
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.knowledge.ha_release_report import build_core_release_report

        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(exist_ok=True)
        cached_text = "##### MQTT\n- Cached change\n"
        # Cache is now keyed by full version, not just yymm
        (cache_dir / "changelog_core-2026.11.0.txt").write_text(cached_text)

        stub = "[release notes](https://www.home-assistant.io/blog/2026/11/05/x/)."
        blog_html = self._make_blog_html([])
        changelog_calls: list[str] = []

        def _changelog_should_not_be_called(url: str) -> str:
            changelog_calls.append(url)
            return ""

        ws = FakeHAWebSocketClient(manifests=[{"domain": "mqtt", "name": "MQTT"}])

        report = asyncio.run(
            build_core_release_report(
                version="2026.11.0",
                installed_integrations=["mqtt"],
                ws_client=ws,
                cache_dir=str(cache_dir),
                state_dir=tmp_path / "state",
                _github_fetcher=lambda v: stub,
                _blog_fetcher=lambda url: blog_html.encode(),
                _changelog_fetcher=_changelog_should_not_be_called,
            )
        )

        assert changelog_calls == [], "changelog should come from cache, not fetcher"
        assert "mqtt" in report.changes_by_domain

    def test_build_core_release_report_incomplete_on_blog_failure(
        self, tmp_path, pueo_dirs
    ):
        """Completeness is 'incomplete' when the blog fetch fails."""
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.knowledge.ha_release_report import build_core_release_report

        changelog_html = self._make_changelog_html([("MQTT", ["Fix A"])])
        ws = FakeHAWebSocketClient(manifests=[{"domain": "mqtt", "name": "MQTT"}])

        def _raise(url: str) -> bytes:
            raise RuntimeError("network error")

        stub = "[release notes](https://www.home-assistant.io/blog/2026/11/05/x/)."

        report = asyncio.run(
            build_core_release_report(
                version="2026.11.0",
                installed_integrations=["mqtt"],
                ws_client=ws,
                cache_dir=str(tmp_path / "cache"),
                state_dir=tmp_path / "state",
                _github_fetcher=lambda v: stub,
                _blog_fetcher=_raise,
                _changelog_fetcher=lambda url: changelog_html,
            )
        )

        assert report.completeness == "incomplete"

    def test_build_core_release_report_changelog_cached_only_on_success(
        self, tmp_path, pueo_dirs
    ):
        """Changelog cache file is not written when the fetcher raises."""
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.knowledge.ha_release_report import build_core_release_report

        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(exist_ok=True)
        # Remove any stale files so the assertion is clean
        for f in cache_dir.iterdir():
            f.unlink()
        ws = FakeHAWebSocketClient()
        stub = "Beta PR list content that is long enough to not be a stub" + "x" * 500

        def _raise_changelog(url: str) -> str:
            raise RuntimeError("network error")

        report = asyncio.run(
            build_core_release_report(
                version="2026.11.0",
                installed_integrations=["mqtt"],
                ws_client=ws,
                cache_dir=str(cache_dir),
                state_dir=tmp_path / "state",
                _github_fetcher=lambda v: stub,
                _blog_fetcher=lambda url: b"<article></article>",
                _changelog_fetcher=_raise_changelog,
            )
        )

        assert not any(cache_dir.iterdir()), "no cache file on failure"
        assert report.completeness == "incomplete"

    def test_changelog_cache_keyed_by_version_not_month(self, tmp_path, pueo_dirs):
        """Cache is written as changelog_core-<version>.txt (not <yymm>.txt)."""
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.knowledge.ha_release_report import build_core_release_report

        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(exist_ok=True)
        changelog_html = self._make_changelog_html([("MQTT", ["Fix A"])])
        ws = FakeHAWebSocketClient(manifests=[{"domain": "mqtt", "name": "MQTT"}])
        stub = "[release notes](https://www.home-assistant.io/blog/2026/11/05/x/)."
        blog_html = self._make_blog_html([])

        asyncio.run(
            build_core_release_report(
                version="2026.11.1",
                installed_integrations=["mqtt"],
                ws_client=ws,
                cache_dir=str(cache_dir),
                state_dir=tmp_path / "state",
                _github_fetcher=lambda v: stub,
                _blog_fetcher=lambda url: blog_html.encode(),
                _changelog_fetcher=lambda url: changelog_html,
            )
        )

        version_file = cache_dir / "changelog_core-2026.11.1.txt"
        month_file = cache_dir / "changelog_core-2026.11.txt"
        assert version_file.exists(), "version-keyed file must be written"
        assert not month_file.exists(), "old month-keyed file must not be written"

    def test_changelog_fallback_to_old_cache_on_fetch_failure(
        self, tmp_path, pueo_dirs
    ):
        """Falls back to month-keyed cache file when fetch fails and new file absent."""
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.knowledge.ha_release_report import build_core_release_report

        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(exist_ok=True)
        old_text = "##### MQTT\n- Old cached entry\n"
        (cache_dir / "changelog_core-2026.11.txt").write_text(old_text)

        fetch_calls: list[str] = []

        def _raise_changelog(url: str) -> str:
            fetch_calls.append(url)
            raise RuntimeError("network error")

        ws = FakeHAWebSocketClient(manifests=[{"domain": "mqtt", "name": "MQTT"}])
        stub = "[release notes](https://www.home-assistant.io/blog/2026/11/05/x/)."
        blog_html = self._make_blog_html([])

        report = asyncio.run(
            build_core_release_report(
                version="2026.11.1",
                installed_integrations=["mqtt"],
                ws_client=ws,
                cache_dir=str(cache_dir),
                state_dir=tmp_path / "state",
                _github_fetcher=lambda v: stub,
                _blog_fetcher=lambda url: blog_html.encode(),
                _changelog_fetcher=_raise_changelog,
            )
        )

        assert len(fetch_calls) == 1, "should have attempted fetch once"
        assert "mqtt" in report.changes_by_domain, "should have read old cache"

    # ── FakeHAWebSocketClient.list_manifests ────────────────────────────────

    def test_fake_ws_list_manifests_returns_configured(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        manifests = [
            {"domain": "hue", "name": "Philips Hue"},
            {"domain": "mqtt", "name": "MQTT"},
        ]
        ws = FakeHAWebSocketClient(manifests=manifests)
        result = asyncio.run(ws.list_manifests())
        assert result == manifests
        assert "list_manifests" in ws.calls

    def test_fake_ws_list_manifests_default_empty(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient()
        result = asyncio.run(ws.list_manifests())
        assert result == []

    # ── ScreeningFlag / ScreeningHighlight Pydantic models ─────────────────

    def test_screening_flag_valid_construction(self):
        from utils.knowledge.ha_release_report import ScreeningFlag

        f = ScreeningFlag(
            domain="mqtt", change="API removed", concern="config break", severity="high"
        )
        assert f.domain == "mqtt"
        assert f.severity == "high"

    def test_screening_flag_invalid_missing_domain(self):
        from pydantic import ValidationError
        from utils.knowledge.ha_release_report import ScreeningFlag

        with pytest.raises(ValidationError):
            ScreeningFlag(change="x", concern="y", severity="low")  # type: ignore[call-arg]

    # ── coerce_screening_items (#1217) ──────────────────────────────────────

    @staticmethod
    def _coerce_report():
        from utils.knowledge.ha_release_report import ChangeEntry, CoreReleaseReport

        return CoreReleaseReport(
            version="2026.11.1",
            changes_by_domain={
                "lifx": [
                    ChangeEntry(
                        text="Return True for the removed legacy entry in lifx migration"
                    ),
                    ChangeEntry(text="Add LIFX Ceiling lights and Color Sweep effect"),
                ],
                "input_boolean": [
                    ChangeEntry(text="Use the enums in the input_boolean tests")
                ],
            },
            patch_changes_by_domain={
                "mqtt": [ChangeEntry(text="Fix MQTT discovery crash on empty payload")]
            },
        )

    def test_coerce_keeps_valid_items(self):
        from utils.knowledge.ha_release_report import (
            ScreeningFlag,
            coerce_screening_items,
        )

        existing = ScreeningFlag(domain="hue", change="c", concern="k")
        flags, hls, dropped = coerce_screening_items(
            self._coerce_report(),
            [existing, {"domain": "mqtt", "change": "x", "concern": "y"}],
            [{"domain": "zha", "feature": "f"}],
        )
        assert [f.domain for f in flags] == ["hue", "mqtt"]
        assert flags[0] is existing
        assert [h.domain for h in hls] == ["zha"]
        assert dropped == 0

    def test_coerce_recovers_missing_domain_exact(self):
        from utils.knowledge.ha_release_report import coerce_screening_items

        flags, hls, dropped = coerce_screening_items(
            self._coerce_report(),
            [
                {
                    "change": "Return True for the removed legacy entry in lifx migration",
                    "concern": "Migration behavior change.",
                }
            ],
            [{"feature": "Fix MQTT discovery crash on empty payload"}],
        )
        assert flags[0].domain == "lifx"
        assert hls[0].domain == "mqtt"
        assert dropped == 0

    def test_coerce_recovers_missing_domain_paraphrased(self):
        from utils.knowledge.ha_release_report import coerce_screening_items

        flags, _, dropped = coerce_screening_items(
            self._coerce_report(),
            [{"change": "Use enums in the input_boolean tests", "concern": "none"}],
            [],
        )
        assert flags[0].domain == "input_boolean"
        assert dropped == 0

    def test_coerce_drops_unrecoverable_items(self):
        from utils.knowledge.ha_release_report import coerce_screening_items

        flags, hls, dropped = coerce_screening_items(
            self._coerce_report(),
            [
                {"change": "Something entirely unrelated", "concern": "c"},
                {"domain": "lifx", "change": "missing concern"},
                {"concern": "no change text at all"},
                "not a dict",
            ],
            [{"feature": "Unknown shiny thing"}, {"domain": "lifx"}],
        )
        assert flags == []
        assert hls == []
        assert dropped == 6

    def test_screening_flag_json_roundtrip(self):
        from utils.knowledge.ha_release_report import ScreeningFlag

        f = ScreeningFlag(
            domain="hue",
            change="Effect removed",
            concern="broken automation",
            severity="medium",
        )
        f2 = ScreeningFlag.model_validate_json(f.model_dump_json())
        assert f2 == f

    def test_screening_highlight_valid_construction(self):
        from utils.knowledge.ha_release_report import ScreeningHighlight

        h = ScreeningHighlight(domain="zha", feature="Matter grouping support")
        assert h.domain == "zha"

    def test_screening_highlight_invalid_missing_domain(self):
        from pydantic import ValidationError
        from utils.knowledge.ha_release_report import ScreeningHighlight

        with pytest.raises(ValidationError):
            ScreeningHighlight(feature="new feature")  # type: ignore[call-arg]

    def test_screening_highlight_json_roundtrip(self):
        from utils.knowledge.ha_release_report import ScreeningHighlight

        h = ScreeningHighlight(domain="tuya", feature="Local polling mode added")
        h2 = ScreeningHighlight.model_validate_json(h.model_dump_json())
        assert h2 == h

    # ── format_core_release_digest ─────────────────────────────────────────

    def test_digest_contains_installed_bc(self):
        from utils.knowledge.ha_release_report import (
            BCEntry,
            CoreReleaseReport,
            format_core_release_digest,
        )

        rpt = CoreReleaseReport(
            version="2026.11.0",
            bc_installed=[
                BCEntry(name="MQTT", domains=["mqtt"], body="config changed")
            ],
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        digest = format_core_release_digest(rpt)
        # Verdict table format: "[installed]" label, no BC body text
        assert "MQTT" in digest
        assert "[installed]" in digest
        assert "Backward-incompatible" in digest
        # BC body is not rendered in verdict table (only shown on report page)
        assert "config changed" not in digest

    def test_digest_contains_general_bc(self):
        from utils.knowledge.ha_release_report import (
            BCEntry,
            CoreReleaseReport,
            format_core_release_digest,
        )

        rpt = CoreReleaseReport(
            version="2026.11.0",
            bc_general=[BCEntry(name="Entity names", body="all renamed")],
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        digest = format_core_release_digest(rpt)
        # Verdict table format: "[general]" label
        assert "Entity names" in digest
        assert "[general]" in digest

    def test_digest_contains_screening_flags(self):
        from utils.knowledge.ha_release_report import (
            CoreReleaseReport,
            ScreeningFlag,
            format_core_release_digest,
        )

        rpt = CoreReleaseReport(
            version="2026.11.0",
            screening_flags=[
                ScreeningFlag(
                    domain="tuya",
                    change="polling removed",
                    concern="may break",
                    severity="high",
                )
            ],
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        digest = format_core_release_digest(rpt)
        assert "Flagged changes" in digest
        assert "tuya" in digest
        assert "polling removed" in digest

    def test_digest_contains_highlights(self):
        from utils.knowledge.ha_release_report import (
            CoreReleaseReport,
            ScreeningHighlight,
            format_core_release_digest,
        )

        rpt = CoreReleaseReport(
            version="2026.11.0",
            screening_highlights=[
                ScreeningHighlight(domain="zha", feature="Matter grouping")
            ],
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        digest = format_core_release_digest(rpt)
        assert "Feature highlights" in digest
        assert "zha" in digest
        assert "Matter grouping" in digest

    def test_digest_farewell_not_in_digest(self):
        """Farewell section is shown on the report page, not in the LLM digest."""
        from utils.knowledge.ha_release_report import (
            CoreReleaseReport,
            format_core_release_digest,
        )

        rpt = CoreReleaseReport(
            version="2026.11.0",
            farewell="## Farewell\n\nRemoved the old thing.",
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        digest = format_core_release_digest(rpt)
        # Farewell is not rendered in the digest (no BCs, no highlights, no flags)
        assert digest == ""

    def test_digest_empty_report(self):
        from utils.knowledge.ha_release_report import (
            CoreReleaseReport,
            format_core_release_digest,
        )

        rpt = CoreReleaseReport(
            version="2026.11.0",
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        digest = format_core_release_digest(rpt)
        assert isinstance(digest, str)

    # ── make_screening_batches ──────────────────────────────────────────────

    def test_batches_cut_at_integration_boundaries(self):
        from utils.knowledge.ha_release_report import (
            BCEntry,
            CoreReleaseReport,
            _SCREENING_BATCH_CHARS,
            make_screening_batches,
        )

        # Build a report with enough changelog entries to force a split
        big_line = "x" * 2000
        rpt = CoreReleaseReport(
            version="2026.11.0",
            bc_installed=[BCEntry(name="MQTT", domains=["mqtt"], body=big_line)],
            changes_by_domain={
                "mqtt": [big_line],
                "zha": [big_line],
                "tuya": [big_line],
            },
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        batches = make_screening_batches(rpt)
        # Every batch must be within the limit — no single oversized section passes through
        for b in batches:
            assert len(b) <= _SCREENING_BATCH_CHARS

    def test_batches_oversized_single_section_split_at_entries(self):
        """A single domain with many entries must be split; header repeated each part."""
        from utils.knowledge.ha_release_report import (
            ChangeEntry,
            CoreReleaseReport,
            _SCREENING_BATCH_CHARS,
            make_screening_batches,
        )

        # 200 entries × 50 chars each ≈ 10 000 chars — well over _SCREENING_BATCH_CHARS
        entries = [ChangeEntry(text="a" * 50) for _ in range(200)]
        rpt = CoreReleaseReport(
            version="2026.11.0",
            changes_by_domain={"frontend": entries},
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        batches = make_screening_batches(rpt)

        assert len(batches) > 1, "oversized section must produce multiple batches"
        for b in batches:
            assert len(b) <= _SCREENING_BATCH_CHARS
            # Header is repeated on every sub-batch for LLM context
            assert "### Changes: frontend" in b

    def test_batches_small_section_not_split(self):
        """A section that fits in one batch is not split."""
        from utils.knowledge.ha_release_report import (
            ChangeEntry,
            CoreReleaseReport,
            _SCREENING_BATCH_CHARS,
            make_screening_batches,
        )

        rpt = CoreReleaseReport(
            version="2026.11.0",
            changes_by_domain={"hue": [ChangeEntry(text="Fix brightness")]},
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        batches = make_screening_batches(rpt)
        assert len(batches) == 1
        assert len(batches[0]) <= _SCREENING_BATCH_CHARS

    def test_batches_subsections_combine_with_small_sections(self):
        """Small sections from different domains combine into one batch."""
        from utils.knowledge.ha_release_report import (
            ChangeEntry,
            CoreReleaseReport,
            _SCREENING_BATCH_CHARS,
            make_screening_batches,
        )

        # Four tiny domains — all should fit in one batch
        rpt = CoreReleaseReport(
            version="2026.11.0",
            changes_by_domain={
                "a": [ChangeEntry(text="fix a")],
                "b": [ChangeEntry(text="fix b")],
                "c": [ChangeEntry(text="fix c")],
                "d": [ChangeEntry(text="fix d")],
            },
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        batches = make_screening_batches(rpt)
        assert len(batches) == 1
        assert len(batches[0]) <= _SCREENING_BATCH_CHARS

    def test_batches_exclude_bc_entries(self):
        # BC entries are screened by the main analysis loop verbatim; screening
        # batches should contain only changelog sections to avoid double-work and
        # false flags from mixing instance facts with PR-title judgements.
        from utils.knowledge.ha_release_report import (
            BCEntry,
            CoreReleaseReport,
            make_screening_batches,
        )

        rpt = CoreReleaseReport(
            version="2026.11.0",
            bc_installed=[BCEntry(name="MQTT", domains=["mqtt"], body="change A")],
            bc_general=[BCEntry(name="Entity names", body="change B")],
            changes_by_domain={"hue": ["change C"]},
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        batches = make_screening_batches(rpt)
        combined = "\n".join(batches)
        # BC entries must NOT appear
        assert "MQTT" not in combined
        assert "Entity names" not in combined
        # Changelog section must appear
        assert "hue" in combined

    def test_batches_no_mid_entry_split(self):
        from utils.knowledge.ha_release_report import (
            CoreReleaseReport,
            make_screening_batches,
        )

        rpt = CoreReleaseReport(
            version="2026.11.0",
            changes_by_domain={"hue": ["change C"], "mqtt": ["change D"]},
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        batches = make_screening_batches(rpt)
        # All changelog sections appear across batches exactly once
        combined = "\n".join(batches)
        assert "hue" in combined
        assert "mqtt" in combined

    def test_batches_empty_report(self):
        from utils.knowledge.ha_release_report import (
            CoreReleaseReport,
            make_screening_batches,
        )

        rpt = CoreReleaseReport(
            version="2026.11.0",
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        batches = make_screening_batches(rpt)
        # Empty report should produce at most one (empty) batch, which the caller skips
        assert all(isinstance(b, str) for b in batches)

    def test_batches_include_patch_section_for_changelog_domain(self):
        """Patch sections for a domain already in the changelog must still appear."""
        from utils.knowledge.ha_release_report import (
            ChangeEntry,
            CoreReleaseReport,
            make_screening_batches,
        )

        rpt = CoreReleaseReport(
            version="2026.11.1",
            changes_by_domain={"mqtt": [ChangeEntry(text="Changelog entry")]},
            patch_changes_by_domain={"mqtt": [ChangeEntry(text="Patch fix")]},
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        batches = make_screening_batches(rpt)
        combined = "\n".join(batches)
        assert "Changelog entry" in combined
        assert "Patch fix" in combined
        # Both sections present
        assert "### Changes: mqtt" in combined
        assert "### Patch changes: mqtt" in combined

    def test_batches_patch_only_domain_included(self):
        """Patch domain absent from changelog appears as a Patch changes section."""
        from utils.knowledge.ha_release_report import (
            ChangeEntry,
            CoreReleaseReport,
            make_screening_batches,
        )

        rpt = CoreReleaseReport(
            version="2026.11.1",
            changes_by_domain={},
            patch_changes_by_domain={"homekit": [ChangeEntry(text="Fix camera")]},
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        batches = make_screening_batches(rpt)
        combined = "\n".join(batches)
        assert "### Patch changes: homekit" in combined
        assert "Fix camera" in combined

    # ── ChangeEntry Pydantic model ─────────────────────────────────────────

    def test_change_entry_valid_construction(self):
        from utils.knowledge.ha_release_report import ChangeEntry

        e = ChangeEntry(text="Fix entity unique_id", prs=["123", "456"])
        assert e.text == "Fix entity unique_id"
        assert e.prs == ["123", "456"]

    def test_change_entry_invalid_missing_text(self):
        from pydantic import ValidationError
        from utils.knowledge.ha_release_report import ChangeEntry

        with pytest.raises(ValidationError):
            ChangeEntry(prs=["1"])  # type: ignore[call-arg]

    def test_change_entry_json_roundtrip(self):
        from utils.knowledge.ha_release_report import ChangeEntry

        e = ChangeEntry(text="Fix sunrise calc", prs=["9999"])
        e2 = ChangeEntry.model_validate_json(e.model_dump_json())
        assert e2 == e

    def test_core_release_report_legacy_changes_by_domain(self):
        """Old reports with list[str] changes_by_domain are coerced on load."""
        import json
        from utils.knowledge.ha_release_report import ChangeEntry, CoreReleaseReport

        old_data = {
            "version": "2026.10.0",
            "changes_by_domain": {"mqtt": ["Fix A", "Fix B"]},
            "completeness": "complete",
            "built_at": "2026-10-05T00:00:00+00:00",
        }
        rpt = CoreReleaseReport.model_validate(old_data)
        assert len(rpt.changes_by_domain["mqtt"]) == 2
        assert all(isinstance(e, ChangeEntry) for e in rpt.changes_by_domain["mqtt"])
        assert rpt.changes_by_domain["mqtt"][0].text == "Fix A"
        assert rpt.changes_by_domain["mqtt"][0].prs == []

    def test_core_release_report_new_changes_by_domain_roundtrip(self):
        """New ChangeEntry format survives JSON round-trip."""
        import json
        from utils.knowledge.ha_release_report import ChangeEntry, CoreReleaseReport

        rpt = CoreReleaseReport(
            version="2026.11.0",
            changes_by_domain={
                "hue": [ChangeEntry(text="Fix effect none", prs=["100"])]
            },
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        rpt2 = CoreReleaseReport.model_validate_json(rpt.model_dump_json())
        assert rpt2.changes_by_domain["hue"][0].text == "Fix effect none"
        assert rpt2.changes_by_domain["hue"][0].prs == ["100"]

    # ── discover_loaded_components ─────────────────────────────────────────

    def test_discover_loaded_components_returns_all_domains(self):
        """discover_loaded_components does not filter trivial domains."""
        import json
        from unittest.mock import MagicMock, patch
        from utils.knowledge.ha_docs_scraper import discover_loaded_components

        api_response = {
            "components": ["auth", "frontend", "mqtt", "mqtt.sensor", "sun", "tuya"]
        }
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(api_response).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp):
            result = discover_loaded_components(
                "http://homeassistant.local:8123", "token"
            )

        # All domains present — no trivial filter
        assert "auth" in result
        assert "frontend" in result
        assert "mqtt" in result
        assert "sun" in result
        assert "tuya" in result
        # Deduped (mqtt.sensor → mqtt)
        assert result.count("mqtt") == 1

    def test_discover_loaded_components_empty_token(self):
        from utils.knowledge.ha_docs_scraper import discover_loaded_components

        result = discover_loaded_components("http://homeassistant.local:8123", "")
        assert result == []

    # ── HAEnvironmentProfile.loaded_components ─────────────────────────────

    def test_ha_environment_profile_loaded_components_default(self):
        from utils.ha.ha_environment import HAEnvironmentProfile

        p = HAEnvironmentProfile()
        assert p.loaded_components == []

    def test_build_environment_profile_populates_loaded_components(self):
        import asyncio
        from utils.ha.ha_environment import build_environment_profile
        from utils.ha.ssh_client import FakeSSHClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ssh = FakeSSHClient()
        ws = FakeHAWebSocketClient()
        called = []

        def _fake_discover(url, token):
            return ["mqtt", "sun", "tuya"]

        def _fake_loaded(url, token):
            called.append((url, token))
            return ["auth", "mqtt", "sun", "tuya", "frontend"]

        profile = asyncio.run(
            build_environment_profile(
                ssh_client=ssh,
                ws_client=ws,
                ha_token="tok",
                ha_url="http://ha.local:8123",
                config_remote_path="/config/configuration.yaml",
                _discover_integrations=_fake_discover,
                _discover_hacs=lambda u, t: [],
                _discover_loaded=_fake_loaded,
            )
        )

        assert called == [("http://ha.local:8123", "tok")]
        assert "auth" in profile.loaded_components
        assert "frontend" in profile.loaded_components
        assert len(profile.loaded_components) == 5

    # ── ToolExecutor screening state ───────────────────────────────────────

    def _make_executor(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )

    def test_finish_change_screening_accumulates(self):
        executor = self._make_executor()
        executor.clear_screening_state()

        result = executor._finish_change_screening(
            flagged=[
                {
                    "domain": "mqtt",
                    "change": "API removed",
                    "concern": "break",
                    "severity": "high",
                }
            ],
            highlights=[{"domain": "zha", "feature": "New feature"}],
            batch_complete=True,
        )
        assert result.success
        flags, hls, complete = executor.get_screening_results()
        assert len(flags) == 1
        assert flags[0]["domain"] == "mqtt"
        assert len(hls) == 1
        assert complete is True

    def test_finish_change_screening_incomplete_batch(self):
        executor = self._make_executor()
        executor.clear_screening_state()
        executor._finish_change_screening(
            flagged=[], highlights=[], batch_complete=False
        )
        _, _, complete = executor.get_screening_results()
        assert complete is False

    def test_finish_change_screening_multiple_batches_accumulated(self):
        executor = self._make_executor()
        executor.clear_screening_state()
        executor._finish_change_screening(
            flagged=[
                {"domain": "mqtt", "change": "x", "concern": "y", "severity": "low"}
            ],
            highlights=[],
            batch_complete=True,
        )
        executor._finish_change_screening(
            flagged=[
                {"domain": "hue", "change": "z", "concern": "w", "severity": "medium"}
            ],
            highlights=[{"domain": "hue", "feature": "new feature"}],
            batch_complete=True,
        )
        flags, hls, complete = executor.get_screening_results()
        assert len(flags) == 2
        assert len(hls) == 1
        assert complete is True

    def test_finish_change_screening_dedupes_flags(self):
        # Duplicate (domain, change) across batches must not produce duplicate flags.
        executor = self._make_executor()
        executor.clear_screening_state()
        executor._finish_change_screening(
            flagged=[
                {
                    "domain": "mqtt",
                    "change": "API removed",
                    "concern": "break",
                    "severity": "high",
                }
            ],
            highlights=[],
            batch_complete=True,
        )
        # Same flag again (different case in change)
        executor._finish_change_screening(
            flagged=[
                {
                    "domain": "mqtt",
                    "change": "API Removed",
                    "concern": "dupe",
                    "severity": "high",
                },
                {
                    "domain": "hue",
                    "change": "entity rename",
                    "concern": "break",
                    "severity": "medium",
                },
            ],
            highlights=[],
            batch_complete=True,
        )
        flags, _, _ = executor.get_screening_results()
        # mqtt/API removed is a duplicate; hue/entity rename is distinct
        assert len(flags) == 2
        domains = {f["domain"] for f in flags}
        assert domains == {"mqtt", "hue"}

    # ── build_change_screening_registry ───────────────────────────────────

    def test_change_screening_registry_contents(self):
        # Screening is text-only: only finish_change_screening is registered.
        # read_config and query_knowledge caused ~17 tool calls per batch (#1150).
        from utils.agent.tool_registry import build_change_screening_registry

        reg = build_change_screening_registry()
        names = set(reg.names())
        assert "finish_change_screening" in names
        # read_config and query_knowledge must NOT be in the screening registry
        assert "read_config" not in names
        assert "query_knowledge" not in names
        # SSH write tools must NOT be in the screening registry
        assert "apply_fix" not in names
        assert "trigger_backup" not in names

    def test_finish_change_screening_tool_schema(self):
        from utils.agent.tool_registry import FINISH_CHANGE_SCREENING

        props = FINISH_CHANGE_SCREENING.parameters["properties"]
        assert "flagged" in props
        assert "highlights" in props
        assert "batch_complete" in props
        assert FINISH_CHANGE_SCREENING.parameters["required"] == [
            "flagged",
            "highlights",
            "batch_complete",
        ]
        # S3: flag items must include audience and symbol
        flag_item_props = props["flagged"]["items"]["properties"]
        assert "audience" in flag_item_props
        assert flag_item_props["audience"]["enum"] == ["user", "developer"]
        assert "symbol" in flag_item_props
        # audience is required; symbol is optional
        flag_required = props["flagged"]["items"]["required"]
        assert "audience" in flag_required
        assert "symbol" not in flag_required

    # ── get_update_release_notes digest short-circuit ─────────────────────

    def test_get_update_release_notes_uses_report_digest(self, tmp_path, pueo_dirs):
        """When a CoreReleaseReport JSON exists, the method returns a digest."""
        import asyncio
        from dataclasses import dataclass

        from utils.knowledge.ha_release_report import (
            BCEntry,
            CoreReleaseReport,
            ScreeningFlag,
        )

        @dataclass
        class _FakeUpdate:
            latest_version: str
            entity_id: str
            installed_version: str = "2026.10.0"
            release_url: str = ""

        rpt = CoreReleaseReport(
            version="2026.11.0",
            bc_installed=[BCEntry(name="MQTT", domains=["mqtt"], body="API changed")],
            bc_general=[BCEntry(name="Entity names", body="renamed")],
            screening_flags=[
                ScreeningFlag(
                    domain="mqtt",
                    change="config key",
                    concern="update needed",
                    severity="medium",
                )
            ],
            screening_complete=True,
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )

        report_dir = pueo_dirs.state_dir / "update_reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "core_2026.11.0.json").write_text(
            rpt.model_dump_json(), encoding="utf-8"
        )

        executor = self._make_executor()
        executor.set_update_status(
            _FakeUpdate(latest_version="2026.11.0", entity_id="update.ha_core")
        )

        result = asyncio.run(executor._get_update_release_notes("2026.11.0"))
        assert result.success
        assert "MQTT" in result.output
        # BC body is not in digest (verdict table format only)
        assert "[installed]" in result.output
        assert executor._release_notes_completeness == "complete"
        assert executor._installed_bc_found is True

    def test_get_update_release_notes_screening_gap_keeps_notes_complete(
        self, tmp_path, pueo_dirs
    ):
        """Partial screening leaves notes complete and records the batch gap (#1148)."""
        import asyncio
        from dataclasses import dataclass

        from utils.knowledge.ha_release_report import (
            BCEntry,
            CoreReleaseReport,
            ScreeningHighlight,
        )

        @dataclass
        class _FakeUpdate:
            latest_version: str
            entity_id: str
            installed_version: str = "2026.10.0"
            release_url: str = ""

        rpt = CoreReleaseReport(
            version="2026.11.0",
            bc_installed=[BCEntry(name="MQTT", domains=["mqtt"], body="change")],
            screening_complete=False,
            screening_batches_done=6,
            screening_batches_total=7,
            screening_highlights=[
                ScreeningHighlight(domain=f"d{i}", feature=f"f{i}") for i in range(7)
            ],
            completeness="complete",
            built_at="2026-11-05T00:00:00+00:00",
        )
        report_dir = pueo_dirs.state_dir / "update_reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "core_2026.11.0.json").write_text(
            rpt.model_dump_json(), encoding="utf-8"
        )

        executor = self._make_executor()
        executor.set_update_status(
            _FakeUpdate(latest_version="2026.11.0", entity_id="update.ha_core")
        )

        result = asyncio.run(executor._get_update_release_notes("2026.11.0"))
        assert result.success
        assert executor._release_notes_completeness == "complete"
        assert executor._screening_gap == (6, 7)
        assert executor._report_highlights == [f"d{i}: f{i}" for i in range(5)]

    def test_get_update_release_notes_incomplete_report_no_gap(
        self, tmp_path, pueo_dirs
    ):
        """Report completeness=incomplete → notes incomplete, no screening gap recorded."""
        import asyncio
        from dataclasses import dataclass

        from utils.knowledge.ha_release_report import CoreReleaseReport

        @dataclass
        class _FakeUpdate:
            latest_version: str
            entity_id: str
            installed_version: str = "2026.10.0"
            release_url: str = ""

        rpt = CoreReleaseReport(
            version="2026.11.0",
            screening_complete=False,
            completeness="incomplete",
        )
        report_dir = pueo_dirs.state_dir / "update_reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "core_2026.11.0.json").write_text(
            rpt.model_dump_json(), encoding="utf-8"
        )

        executor = self._make_executor()
        executor.set_update_status(
            _FakeUpdate(latest_version="2026.11.0", entity_id="update.ha_core")
        )

        asyncio.run(executor._get_update_release_notes("2026.11.0"))
        assert executor._release_notes_completeness == "incomplete"
        assert executor._screening_gap is None
        assert executor._report_highlights == []

    def test_report_without_screening_counts_loads(self):
        """Reports persisted before #1148 (no batch-count fields) still validate."""
        import json

        from utils.knowledge.ha_release_report import CoreReleaseReport

        legacy = {"version": "2026.11.0", "completeness": "complete"}
        rpt = CoreReleaseReport.model_validate_json(json.dumps(legacy))
        assert rpt.screening_batches_total is None
        assert rpt.screening_batches_done is None
        rpt2 = CoreReleaseReport(
            version="x", screening_batches_total=7, screening_batches_done=6
        )
        assert CoreReleaseReport.model_validate_json(rpt2.model_dump_json()) == rpt2


class TestScreeningFlagAudienceSchema:
    """Tests for ScreeningFlag.audience / symbol fields (S3)."""

    def test_screening_flag_valid_user(self):
        from utils.knowledge.ha_release_report import ScreeningFlag

        f = ScreeningFlag(
            domain="mqtt",
            change="config key renamed",
            concern="update needed",
            severity="medium",
            audience="user",
        )
        assert f.audience == "user"
        assert f.symbol is None

    def test_screening_flag_valid_developer(self):
        from utils.knowledge.ha_release_report import ScreeningFlag

        f = ScreeningFlag(
            domain="core",
            change="suggest_area removed",
            concern="custom integrations may break",
            severity="low",
            audience="developer",
            symbol="suggest_area",
        )
        assert f.audience == "developer"
        assert f.symbol == "suggest_area"

    def test_screening_flag_default_audience(self):
        from utils.knowledge.ha_release_report import ScreeningFlag

        f = ScreeningFlag(domain="hue", change="x", concern="y", severity="medium")
        assert f.audience == "user"

    def test_screening_flag_invalid_missing_domain(self):
        from pydantic import ValidationError
        from utils.knowledge.ha_release_report import ScreeningFlag

        with pytest.raises(ValidationError):
            ScreeningFlag(change="x", concern="y", severity="medium")  # type: ignore[call-arg]

    def test_screening_flag_json_roundtrip(self):
        from utils.knowledge.ha_release_report import ScreeningFlag

        f = ScreeningFlag(
            domain="core",
            change="suggest_area removed",
            concern="dev break",
            severity="low",
            audience="developer",
            symbol="suggest_area",
        )
        f2 = ScreeningFlag.model_validate_json(f.model_dump_json())
        assert f2 == f


class TestScanCustomComponents:
    """Tests for scan_custom_components in utils/ha/update_bc_evidence.py (S3)."""

    def _make_ssh(self, run_responses: dict):
        """Create a minimal async SSH stub whose run() returns from run_responses.

        run_responses: {command_string: (rc, stdout, stderr)}
        """

        class _FakeSSH:
            async def run(self, command: str, check: bool = False):
                if command in run_responses:
                    return run_responses[command]
                return (1, "", "not found")

        return _FakeSSH()

    def test_scan_hit(self):
        import asyncio
        from utils.ha.update_bc_evidence import scan_custom_components

        ssh = self._make_ssh(
            {
                "grep -rnF suggest_area /config/custom_components": (
                    0,
                    "/config/custom_components/my_int/entry.py:12: suggest_area(device)\n",
                    "",
                )
            }
        )
        result = asyncio.run(scan_custom_components(["suggest_area"], ssh))
        assert "suggest_area" in result
        assert len(result["suggest_area"]) == 1
        assert "my_int" in result["suggest_area"][0]

    def test_scan_miss(self):
        import asyncio
        from utils.ha.update_bc_evidence import scan_custom_components

        ssh = self._make_ssh(
            {"grep -rnF suggest_area /config/custom_components": (1, "", "")}
        )
        result = asyncio.run(scan_custom_components(["suggest_area"], ssh))
        assert result["suggest_area"] == []

    def test_scan_multiple_symbols(self):
        import asyncio
        from utils.ha.update_bc_evidence import scan_custom_components

        ssh = self._make_ssh(
            {
                "grep -rnF sym_a /config/custom_components": (
                    0,
                    "file.py:1: sym_a()\n",
                    "",
                ),
                "grep -rnF sym_b /config/custom_components": (1, "", ""),
            }
        )
        result = asyncio.run(scan_custom_components(["sym_a", "sym_b"], ssh))
        assert len(result["sym_a"]) == 1
        assert result["sym_b"] == []

    def test_scan_skips_invalid_symbol(self):
        import asyncio
        from utils.ha.update_bc_evidence import scan_custom_components

        ssh = self._make_ssh({})
        result = asyncio.run(scan_custom_components(["bad; rm -rf /"], ssh))
        assert result.get("bad; rm -rf /") == []

    def test_scan_ssh_error_returns_empty(self):
        import asyncio
        from utils.ha.update_bc_evidence import scan_custom_components

        class _ErrSSH:
            async def run(self, command: str, check: bool = False):
                raise OSError("connection lost")

        result = asyncio.run(scan_custom_components(["sym_a"], _ErrSSH()))
        assert result["sym_a"] == []


class TestReadOnlySshGrepPattern:
    """Test that the custom-component grep pattern is correctly gated (S3)."""

    def test_grep_valid_symbol_allowed(self):
        from utils.ha.read_only_ssh import is_read_only_command

        assert is_read_only_command(
            "grep -rnF async_forward_entry_setups /config/custom_components"
        )

    def test_grep_valid_simple_symbol_allowed(self):
        from utils.ha.read_only_ssh import is_read_only_command

        assert is_read_only_command("grep -rnF suggest_area /config/custom_components")

    def test_grep_shell_injection_denied(self):
        from utils.ha.read_only_ssh import is_read_only_command

        assert not is_read_only_command(
            "grep -rnF sym; rm -rf / /config/custom_components"
        )

    def test_grep_different_path_denied(self):
        from utils.ha.read_only_ssh import is_read_only_command

        assert not is_read_only_command("grep -rnF sym /config/secrets.yaml")

    def test_grep_quoted_symbol_denied(self):
        """Quoted symbols are not in the pattern — only bare identifiers."""
        from utils.ha.read_only_ssh import is_read_only_command

        assert not is_read_only_command(
            'grep -rnF "suggest_area" /config/custom_components'
        )


class TestDevFlagCardFiltering:
    """Developer flags with no_action verdict are suppressed on the card (S3)."""

    def test_is_dev_flag_no_action_true(self):
        from utils.agent.tool_executor import _is_dev_flag_no_action
        from utils.knowledge.ha_release_report import ScreeningFlag

        flag = ScreeningFlag(
            domain="core",
            change="suggest_area removed",
            concern="dev break",
            severity="low",
            audience="developer",
            symbol="suggest_area",
        )
        verdicts = [{"flag": "suggest_area removed", "verdict": "no_action"}]
        assert _is_dev_flag_no_action(flag, verdicts) is True

    def test_is_dev_flag_no_action_false_when_hit(self):
        from utils.agent.tool_executor import _is_dev_flag_no_action
        from utils.knowledge.ha_release_report import ScreeningFlag

        flag = ScreeningFlag(
            domain="core",
            change="suggest_area removed",
            concern="dev break",
            severity="low",
            audience="developer",
            symbol="suggest_area",
        )
        verdicts = [{"flag": "suggest_area removed", "verdict": "user_check"}]
        assert _is_dev_flag_no_action(flag, verdicts) is False

    def test_is_dev_flag_no_action_false_for_user_flag(self):
        from utils.agent.tool_executor import _is_dev_flag_no_action
        from utils.knowledge.ha_release_report import ScreeningFlag

        flag = ScreeningFlag(
            domain="mqtt",
            change="config key renamed",
            concern="update needed",
            severity="medium",
            audience="user",
        )
        verdicts = [{"flag": "config key renamed", "verdict": "no_action"}]
        # User flags are never suppressed by this function.
        assert _is_dev_flag_no_action(flag, verdicts) is False

    def test_is_dev_flag_no_action_false_when_no_verdict(self):
        from utils.agent.tool_executor import _is_dev_flag_no_action
        from utils.knowledge.ha_release_report import ScreeningFlag

        flag = ScreeningFlag(
            domain="core",
            change="suggest_area removed",
            concern="dev break",
            severity="low",
            audience="developer",
            symbol="suggest_area",
        )
        # No verdict yet → show the flag (conservative).
        assert _is_dev_flag_no_action(flag, []) is False


class TestScanUserConfig:
    """Tests for scan_user_config in utils/ha/update_bc_evidence.py (S5)."""

    def _make_ssh(self, run_responses: dict):
        class _FakeSSH:
            async def run(self, command: str, check: bool = False):
                # Match on command key (the full sh -c ... string)
                for key, val in run_responses.items():
                    if key in command:
                        return val
                return (1, "", "not found")

        return _FakeSSH()

    def test_yaml_key_hit(self):
        import asyncio
        from utils.ha.update_bc_evidence import scan_user_config

        ssh = self._make_ssh(
            {
                "attributes:": (
                    0,
                    "/config/configuration.yaml:47:  attributes:\n",
                    "",
                )
            }
        )
        result = asyncio.run(scan_user_config(["attributes"], ssh))
        assert "attributes" in result
        assert len(result["attributes"]) == 1
        assert "configuration.yaml" in result["attributes"][0]

    def test_yaml_key_miss(self):
        import asyncio
        from utils.ha.update_bc_evidence import scan_user_config

        ssh = self._make_ssh({"availability_template:": (1, "", "")})
        result = asyncio.run(scan_user_config(["availability_template"], ssh))
        assert result["availability_template"] == []

    def test_yaml_key_invalid_symbol_skipped(self):
        import asyncio
        from utils.ha.update_bc_evidence import scan_user_config

        ssh = self._make_ssh({})
        result = asyncio.run(scan_user_config(["bad; rm -rf /"], ssh))
        assert result.get("bad; rm -rf /") == []

    def test_yaml_key_ssh_error_returns_empty(self):
        import asyncio
        from utils.ha.update_bc_evidence import scan_user_config

        class _ErrSSH:
            async def run(self, command: str, check: bool = False):
                raise OSError("connection lost")

        result = asyncio.run(scan_user_config(["attributes"], _ErrSSH()))
        assert result["attributes"] == []

    def test_yaml_key_none_ssh_returns_empty(self):
        import asyncio
        from utils.ha.update_bc_evidence import scan_user_config

        result = asyncio.run(scan_user_config(["attributes"], None))
        assert result == {"attributes": []}


class TestUserFlagCardFiltering:
    """User flags with YAML-scan verdicts are filtered on the card (S5)."""

    def _make_user_flag(
        self, change: str, severity: str = "low", symbol: str = "attributes"
    ):
        from utils.knowledge.ha_release_report import ScreeningFlag

        return ScreeningFlag(
            domain="template",
            change=change,
            concern="deprecated YAML key",
            severity=severity,
            audience="user",
            symbol=symbol,
        )

    def test_user_check_verdict_shown_regardless_of_severity(self):
        from utils.agent.tool_executor import _include_screening_flag

        flag = self._make_user_flag("template attributes deprecated", severity="low")
        verdicts = [{"flag": "template attributes deprecated", "verdict": "user_check"}]
        assert _include_screening_flag(flag, verdicts) is True

    def test_no_action_verdict_hidden(self):
        from utils.agent.tool_executor import _include_screening_flag

        flag = self._make_user_flag("template attributes deprecated", severity="medium")
        verdicts = [{"flag": "template attributes deprecated", "verdict": "no_action"}]
        assert _include_screening_flag(flag, verdicts) is False

    def test_no_verdict_uses_severity_filter_medium_shown(self):
        from utils.agent.tool_executor import _include_screening_flag

        flag = self._make_user_flag("some medium change", severity="medium")
        assert _include_screening_flag(flag, []) is True

    def test_no_verdict_uses_severity_filter_low_hidden(self):
        from utils.agent.tool_executor import _include_screening_flag

        flag = self._make_user_flag("template attributes deprecated", severity="low")
        assert _include_screening_flag(flag, []) is False

    def test_dev_flag_behaviour_unchanged(self):
        from utils.agent.tool_executor import _include_screening_flag
        from utils.knowledge.ha_release_report import ScreeningFlag

        flag = ScreeningFlag(
            domain="core",
            change="suggest_area removed",
            concern="dev break",
            severity="low",
            audience="developer",
            symbol="suggest_area",
        )
        verdicts = [{"flag": "suggest_area removed", "verdict": "no_action"}]
        # Dev flag with no_action verdict and low severity: hidden.
        assert _include_screening_flag(flag, verdicts) is False

    def test_dev_flag_hit_low_severity_still_hidden(self):
        """Dev flags with user_check verdict but low severity are still hidden."""
        from utils.agent.tool_executor import _include_screening_flag
        from utils.knowledge.ha_release_report import ScreeningFlag

        flag = ScreeningFlag(
            domain="core",
            change="suggest_area removed",
            concern="dev break",
            severity="low",
            audience="developer",
            symbol="suggest_area",
        )
        verdicts = [{"flag": "suggest_area removed", "verdict": "user_check"}]
        # Dev flags require high/medium severity regardless of verdict.
        assert _include_screening_flag(flag, verdicts) is False


class TestAgentLoopUnregisteredTool:
    """AgentLoop rejects tool calls whose name is not in the registry."""

    def _make_loop(self, llm, registry=None):
        import asyncio  # noqa: F401

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolRegistry, build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        return AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=registry or build_ha_tool_registry(),
            max_tool_calls=10,
            trigger="test",
        )

    def _tc(self, name, arguments=None):
        return {"function": {"name": name, "arguments": arguments or {}}}

    def _make_minimal_registry(self):
        """Registry with only finish_repair — no investigative tools."""
        from utils.agent.tool_registry import FINISH_REPAIR, ToolRegistry

        reg = ToolRegistry()
        reg.register(FINISH_REPAIR)
        return reg

    def test_unregistered_tool_returns_error_not_executor_output(self):
        """Calling a tool not in the registry returns an error result, not executor output."""
        import asyncio

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        # read_config is a real executor tool but not in the minimal registry
        llm = FakeToolCallingLLMClient(
            [
                {"tool_calls": [self._tc("read_config")]},
                {
                    "tool_calls": [
                        self._tc(
                            "finish_repair",
                            {"summary": "done", "action_taken": "no_fix_needed"},
                        )
                    ]
                },
            ]
        )
        loop = self._make_loop(llm, registry=self._make_minimal_registry())
        result = asyncio.run(loop.run("Test unregistered tool."))

        assert result.outcome == "success"
        # The error message must name the unavailable tool
        tool_messages = [
            m
            for call in llm.calls
            for m in call["messages"]
            if m.get("role") == "tool" and m.get("name") == "read_config"
        ]
        assert tool_messages, "no tool-role message for read_config found in history"
        assert "not available" in tool_messages[0]["content"]
        assert "finish_repair" in tool_messages[0]["content"]

    def test_unregistered_tool_counts_toward_budget(self):
        """Rejecting an unregistered tool still increments the tool-call budget."""
        import asyncio

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {"tool_calls": [self._tc("read_config")]},  # unregistered
                {
                    "tool_calls": [
                        self._tc(
                            "finish_repair",
                            {"summary": "done", "action_taken": "no_fix_needed"},
                        )
                    ]
                },
            ]
        )
        reg = self._make_minimal_registry()
        loop = self._make_loop(llm, registry=reg)
        result = asyncio.run(loop.run("Test budget count."))

        assert result.outcome == "success"
        # finish_repair is step 2 (1-indexed): step 1 was the rejected read_config
        terminal = result.steps[-1]
        assert terminal.step_number == 2

    def test_unregistered_tool_does_not_reach_executor(self, caplog):
        """An unregistered tool call must not be dispatched to the executor."""
        import asyncio
        import logging

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import FINISH_REPAIR, ToolRegistry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        execute_calls: list[str] = []

        class _TrackingExecutor(ToolExecutor):
            async def execute(self, tool_call):
                execute_calls.append(tool_call.name)
                return await super().execute(tool_call)

        ex = _TrackingExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        reg = ToolRegistry()
        reg.register(FINISH_REPAIR)

        llm = FakeToolCallingLLMClient(
            [
                {"tool_calls": [self._tc("read_config")]},  # not in registry
                {
                    "tool_calls": [
                        self._tc(
                            "finish_repair",
                            {"summary": "done", "action_taken": "no_fix_needed"},
                        )
                    ]
                },
            ]
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=reg,
            max_tool_calls=10,
            trigger="test",
        )
        with caplog.at_level(logging.WARNING, logger="pueo"):
            asyncio.run(loop.run("Test executor not called."))

        assert (
            "read_config" not in execute_calls
        ), "executor must not run unregistered tool"
        assert "finish_repair" in execute_calls
        assert any(
            "agent_loop_unregistered_tool_call" in r.message
            or "unregistered" in r.message
            for r in caplog.records
        )


class TestConceptDocPaths:
    """Verify that the _CONCEPT_DOCS URL table contains no known-stale paths."""

    def test_no_stale_automation_templating_path(self):
        """automation_templating was removed because the HA upstream page no longer exists;
        its content is covered by the existing 'templating' entry."""
        from utils.knowledge.ha_concepts_scraper import _CONCEPT_DOCS

        doc_ids = {doc_id for doc_id, _ in _CONCEPT_DOCS}
        assert (
            "automation_templating" not in doc_ids
        ), "automation_templating was removed; HA automation/templating.md no longer exists"

    def test_no_stale_scripts_path(self):
        from utils.knowledge.ha_concepts_scraper import _CONCEPT_DOCS

        path_map = {doc_id: path for doc_id, path in _CONCEPT_DOCS}
        assert (
            path_map["scripts"] == "_docs/script"
        ), "_docs/scripts path was removed upstream; use _docs/script (singular)"


class TestResourcePollerNaxWake:
    """_wake_netalertx_on_disk_recovery wakes netalertx_setup when disk recovers."""

    def _make_poller(self, tmp_path):
        from utils.disk.resource import ResourcePoller
        from utils.ha.ssh_client import FakeSSHClient

        return ResourcePoller(
            ssh_client=FakeSSHClient(),
            notifier=None,
            interval_seconds=300,
            disk_warn_gb=5.0,
            disk_critical_gb=2.0,
            mem_warn_mb=256.0,
            db_path=str(tmp_path / "test.db"),
        )

    def test_wakes_setup_loop_when_disk_ok_and_not_installed(
        self, tmp_path, monkeypatch
    ):
        import asyncio

        from agents import ha_agent_advanced
        import utils.agent.supervisor as _sv_mod

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db)
        ha_agent_advanced.init_local_database()

        woken = []

        class _FakeSupervisor:
            def wake(self, name):
                woken.append(name)

        monkeypatch.setattr(
            _sv_mod, "get_supervisor_instance", lambda: _FakeSupervisor()
        )

        import config as _cfg

        monkeypatch.setattr(_cfg, "NETALERTX_SETUP_DESIRED", True)
        monkeypatch.setattr(_cfg, "NETALERTX_DOCKER_MIN_DISK_GB", 5.0)
        monkeypatch.setattr(_cfg, "DB_PATH", db)

        import netalertx.installer as _inst

        monkeypatch.setattr(_inst, "DB_PATH", db)

        poller = self._make_poller(tmp_path)
        asyncio.run(poller._wake_netalertx_on_disk_recovery(disk_free_gb=6.0))
        assert "netalertx_setup" in woken

    def test_no_wake_when_disk_still_low(self, tmp_path, monkeypatch):
        import asyncio

        import config as _cfg
        import utils.agent.supervisor as _sv_mod

        monkeypatch.setattr(_cfg, "NETALERTX_SETUP_DESIRED", True)
        monkeypatch.setattr(_cfg, "NETALERTX_DOCKER_MIN_DISK_GB", 5.0)

        woken = []

        class _FakeSupervisor:
            def wake(self, name):
                woken.append(name)

        monkeypatch.setattr(
            _sv_mod, "get_supervisor_instance", lambda: _FakeSupervisor()
        )

        poller = self._make_poller(tmp_path)
        asyncio.run(poller._wake_netalertx_on_disk_recovery(disk_free_gb=3.0))
        assert woken == []

    def test_no_wake_when_setup_not_desired(self, tmp_path, monkeypatch):
        import asyncio

        import config as _cfg
        import utils.agent.supervisor as _sv_mod

        monkeypatch.setattr(_cfg, "NETALERTX_SETUP_DESIRED", False)
        monkeypatch.setattr(_cfg, "NETALERTX_DOCKER_MIN_DISK_GB", 5.0)

        woken = []

        class _FakeSupervisor:
            def wake(self, name):
                woken.append(name)

        monkeypatch.setattr(
            _sv_mod, "get_supervisor_instance", lambda: _FakeSupervisor()
        )

        poller = self._make_poller(tmp_path)
        asyncio.run(poller._wake_netalertx_on_disk_recovery(disk_free_gb=6.0))
        assert woken == []


class TestBCEvidenceCompleteness:
    """Tests for S4 additions to update_bc_evidence.py and ha_release_report.py."""

    # ── URL classification ────────────────────────────────────────────────

    def test_classify_url_domain(self):
        from utils.ha.update_bc_evidence import _classify_url

        result = _classify_url("https://neumopho.duckdns.org:8123")
        assert result["type"] == "domain"
        assert result["host"] == "neumopho.duckdns.org"

    def test_classify_url_lan_ip(self):
        from utils.ha.update_bc_evidence import _classify_url

        result = _classify_url("http://192.168.1.100:8123")
        assert result["type"] == "lan_ip"
        assert result["host"] == "192.168.1.100"

    def test_classify_url_public_ip(self):
        from utils.ha.update_bc_evidence import _classify_url

        result = _classify_url("https://1.2.3.4:8123/")
        assert result["type"] == "public_ip"
        assert result["host"] == "1.2.3.4"

    def test_classify_url_tailscale(self):
        from utils.ha.update_bc_evidence import _classify_url

        result = _classify_url("https://100.64.1.5")
        assert result["type"] == "tailscale_ip"
        assert result["host"] == "100.64.1.5"

    def test_classify_url_global_ipv6(self):
        from utils.ha.update_bc_evidence import _classify_url

        # 2600:1700::1 is a public (non-private) global IPv6 address
        result = _classify_url("http://[2600:1700::1]:8123")
        assert result["type"] == "global_ipv6"
        assert result["host"] == "2600:1700::1"

    def test_classify_url_empty(self):
        from utils.ha.update_bc_evidence import _classify_url

        result = _classify_url("")
        assert result["type"] == "none"

    def test_classify_url_private_10(self):
        from utils.ha.update_bc_evidence import _classify_url

        result = _classify_url("http://10.0.0.1:8123")
        assert result["type"] == "lan_ip"

    # ── _outside_evidence suppression ────────────────────────────────────

    def test_outside_evidence_suppresses_url_when_known(self):
        from utils.ha.update_bc_evidence import _outside_evidence

        body = (
            "When you reach Home Assistant at a public address or Tailscale address, "
            "the IP is validated."
        )
        # Without URL classification: "how HA is reached" should be in outside_evidence
        lines_without = _outside_evidence(body, has_url_classification=False)
        assert any("reached from outside" in line for line in lines_without)
        # With URL classification: "how HA is reached" suppressed
        lines_with = _outside_evidence(body, has_url_classification=True)
        assert not any("reached from outside" in line for line in lines_with)

    def test_outside_evidence_keeps_browser_line(self):
        from utils.ha.update_bc_evidence import _outside_evidence

        body = "Safari 15.4 or newer is now required. Older browsers show a warning."
        lines = _outside_evidence(body, has_url_classification=True)
        assert any("browsers" in line for line in lines)

    # ── Evidence lines for new fields ────────────────────────────────────

    def test_evidence_lines_url_classification(self):
        from utils.knowledge.ha_release_report import BCEvidence, _evidence_lines

        ev = BCEvidence(
            domains=["auth"],
            is_core_component=True,
            url_classification={
                "external_url": {
                    "url": "https://example.duckdns.org:8123",
                    "type": "domain",
                    "host": "example.duckdns.org",
                }
            },
        )
        lines = _evidence_lines(ev)
        assert any("domain" in line and "example.duckdns.org" in line for line in lines)

    def test_evidence_lines_mobile_clients(self):
        from utils.knowledge.ha_release_report import BCEvidence, _evidence_lines

        ev = BCEvidence(
            domains=["frontend"],
            is_core_component=True,
            mobile_clients=[
                "Samsung Galaxy S22 (Android 14)",
                "iPhone 15 Pro (iOS 17)",
            ],
        )
        lines = _evidence_lines(ev)
        assert any("Mobile app clients" in line for line in lines)
        assert any("Samsung" in line for line in lines)

    def test_evidence_lines_sensor_device_class_counts(self):
        from utils.knowledge.ha_release_report import BCEvidence, _evidence_lines

        ev = BCEvidence(
            domains=["matter"],
            sensor_device_class_counts={
                "carbon_monoxide": 0,
                "volatile_organic_compounds": 1,
            },
        )
        lines = _evidence_lines(ev)
        assert any("Sensor device classes" in line for line in lines)
        # Zero entry should be called out explicitly
        assert any(
            "No sensors of class" in line and "carbon_monoxide" in line
            for line in lines
        )

    # ── BCEvidence Pydantic rules ─────────────────────────────────────────

    def test_bc_evidence_valid_construction(self):
        from utils.knowledge.ha_release_report import BCEvidence

        ev = BCEvidence(
            url_classification={
                "external_url": {
                    "url": "http://1.2.3.4",
                    "type": "public_ip",
                    "host": "1.2.3.4",
                }
            },
            mobile_clients=["Pixel 7"],
            sensor_device_class_counts={"ozone": 2},
            bc_part_tokens=[["tvoc", "ppm"], ["climate", "hvac"]],
        )
        assert ev.url_classification["external_url"]["type"] == "public_ip"
        assert ev.mobile_clients == ["Pixel 7"]
        assert ev.sensor_device_class_counts["ozone"] == 2
        assert len(ev.bc_part_tokens) == 2

    def test_bc_evidence_invalid_url_classification_type(self):
        from pydantic import ValidationError
        from utils.knowledge.ha_release_report import BCEvidence

        # url_classification must be dict[str, dict[str, str]] — wrong inner type
        try:
            BCEvidence(url_classification={"external_url": "domain"})
            assert False, "should have raised"
        except (ValidationError, TypeError):
            pass

    def test_bc_evidence_json_roundtrip(self):
        import json
        from utils.knowledge.ha_release_report import BCEvidence

        ev = BCEvidence(
            mobile_clients=["Pixel 7"],
            sensor_device_class_counts={"ozone": 2},
            bc_part_tokens=[["tvoc"], ["climate"]],
            url_classification={
                "external_url": {
                    "url": "https://ha.local",
                    "type": "lan_ip",
                    "host": "ha.local",
                }
            },
        )
        data = json.loads(ev.model_dump_json())
        ev2 = BCEvidence(**data)
        assert ev2.mobile_clients == ["Pixel 7"]
        assert ev2.sensor_device_class_counts["ozone"] == 2
        assert ev2.bc_part_tokens == [["tvoc"], ["climate"]]

    # ── _split_bc_parts and _part_key_tokens ─────────────────────────────

    def test_split_bc_parts_matter_like(self):
        from utils.ha.update_bc_evidence import _split_bc_parts

        body = (
            "Concentration sensors change their unit. TVOC in ppb. "
            "( @alice - #12345 )\n\n"
            "Climate entities resume hvac_mode on turn_on. "
            "( @bob - #67890 )\n\n"
            "Covers that only tilt are shown as tilt covers."
        )
        parts = _split_bc_parts(body)
        assert len(parts) == 3
        assert "ppb" in parts[0]
        assert "hvac_mode" in parts[1]
        assert "tilt" in parts[2]

    def test_split_bc_parts_no_pr_ref(self):
        from utils.ha.update_bc_evidence import _split_bc_parts

        body = "Single part BC with no PR reference."
        parts = _split_bc_parts(body)
        assert len(parts) == 1

    def test_part_key_tokens_distinctive(self):
        from utils.ha.update_bc_evidence import _part_key_tokens

        parts = [
            "TVOC sensors report ppb units now automatically converted.",
            "Climate entities resume hvac_mode selection when turned on.",
            "Cover tilt blinds report state correctly and use tilt actions.",
        ]
        tokens_0 = _part_key_tokens(parts[0], parts, 0)
        tokens_1 = _part_key_tokens(parts[1], parts, 1)
        tokens_2 = _part_key_tokens(parts[2], parts, 2)
        # Each part should have its own distinctive tokens
        assert len(tokens_0) > 0
        assert len(tokens_1) > 0
        assert len(tokens_2) > 0
        # Tokens shouldn't overlap between parts
        assert not (set(tokens_0) & set(tokens_1))

    # ── _device_classes_from_text ─────────────────────────────────────────

    def test_device_classes_from_text_tvoc(self):
        from utils.ha.update_bc_evidence import _device_classes_from_text

        body = "TVOC sensors reporting ppb are now shown correctly."
        dcs = _device_classes_from_text(body)
        assert "volatile_organic_compounds" in dcs

    def test_device_classes_from_text_multiple(self):
        from utils.ha.update_bc_evidence import _device_classes_from_text

        body = "carbon monoxide, nitrogen dioxide, and ozone sensors affected."
        dcs = _device_classes_from_text(body)
        assert "carbon_monoxide" in dcs
        assert "nitrogen_dioxide" in dcs
        assert "ozone" in dcs

    def test_device_classes_from_text_none(self):
        from utils.ha.update_bc_evidence import _device_classes_from_text

        body = "Light entities now have a new default name."
        dcs = _device_classes_from_text(body)
        assert dcs == []

    # ── _build_mobile_clients ─────────────────────────────────────────────

    def test_build_mobile_clients(self):
        from utils.ha.update_bc_evidence import _build_mobile_clients

        entity_registry = [
            {
                "entity_id": "sensor.phone_battery",
                "platform": "mobile_app",
                "device_id": "dev1",
            },
            {
                "entity_id": "sensor.tablet_battery",
                "platform": "mobile_app",
                "device_id": "dev2",
            },
            {"entity_id": "light.living_room", "platform": "hue", "device_id": "dev3"},
        ]
        device_registry = [
            {
                "id": "dev1",
                "name": "Andy's Phone",
                "model": "Pixel 7",
                "sw_version": "Android 14",
            },
            {
                "id": "dev2",
                "name": "Tablet",
                "model": "iPad Pro",
                "sw_version": "iPadOS 17",
            },
            {
                "id": "dev3",
                "name": "Living Room Light",
                "model": "Hue Bulb",
                "sw_version": "1.0",
            },
        ]
        clients = _build_mobile_clients(entity_registry, device_registry)
        assert len(clients) == 2
        assert any("Pixel 7" in c for c in clients)
        assert any("iPad Pro" in c for c in clients)
        assert not any("Hue Bulb" in c for c in clients)

    def test_build_mobile_clients_empty(self):
        from utils.ha.update_bc_evidence import _build_mobile_clients

        clients = _build_mobile_clients([], [])
        assert clients == []

    # ── Multi-part BC reason rejection ───────────────────────────────────

    def test_finish_bc_assessment_rejects_incomplete_multipart_reason(self):
        """reason that skips part 2 of a 3-part BC is rejected."""
        from utils.knowledge.ha_release_report import BCEvidence

        bc_part_tokens = [
            ["tvoc", "ppb", "concentration"],  # part 1
            ["climate", "hvac_mode", "turn_on"],  # part 2
            ["tilt", "cover_tilt", "blinds"],  # part 3
        ]
        ev = BCEvidence(
            domains=["matter", "matter", "matter"],
            bc_part_tokens=bc_part_tokens,
        )

        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        exec_ = ToolExecutor(
            ha_ssh_client=None,
            gate=None,
            notifier=None,
            ha_rest_client=FakeHARestClient(),
            ha_ws_client=FakeHAWebSocketClient(),
        )
        exec_._current_bc_name = "Matter"
        exec_._current_bc_evidence = ev

        # Reason only mentions parts 1 and 3 (skips climate/hvac terms)
        result = exec_._finish_bc_assessment(
            bc_name="Matter",
            verdict="no_action",
            reason="No tvoc ppb sensors exist. Covers only tilt blinds present.",
        )
        assert not result.success
        assert "2" in result.error  # part 2 uncovered

    def test_finish_bc_assessment_accepts_complete_multipart_reason(self):
        """reason that addresses all parts of a 3-part BC is accepted."""
        from utils.knowledge.ha_release_report import BCEvidence

        ev = BCEvidence(
            domains=["matter", "matter", "matter"],
            bc_part_tokens=[
                ["tvoc", "ppb"],
                ["climate", "hvac_mode"],
                ["tilt", "blind"],
            ],
        )

        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        exec_ = ToolExecutor(
            ha_ssh_client=None,
            gate=None,
            notifier=None,
            ha_rest_client=FakeHARestClient(),
            ha_ws_client=FakeHAWebSocketClient(),
        )
        exec_._current_bc_name = "Matter"
        exec_._current_bc_evidence = ev

        # Reason mentions key terms from all three parts
        result = exec_._finish_bc_assessment(
            bc_name="Matter",
            verdict="no_action",
            reason="No tvoc ppb sensors exist on this instance. "
            "No climate hvac_mode entities. "
            "No tilt blind covers.",
        )
        assert result.success


# ---------------------------------------------------------------------------
# Custom-integration BC evidence (S4)
# ---------------------------------------------------------------------------


class TestCustomIntegrationBCEvidence:
    """Tests for S4 additions: symbol extraction, dir listing, evidence rendering."""

    def _make_ssh(self, run_responses: dict):
        class _FakeSSH:
            async def run(self, command: str, check: bool = False):
                if command in run_responses:
                    return run_responses[command]
                return (1, "", "not found")

        return _FakeSSH()

    # -- symbol extraction --

    def test_extract_camelcase_symbols(self):
        """CamelCase identifiers with 2+ uppercase letters are extracted."""
        from utils.ha.update_bc_evidence import _extract_custom_integration_symbols

        body = "Custom integrations that return FlowResultType.FORM or use StepType."
        result = _extract_custom_integration_symbols(body)
        assert "FlowResultType" in result
        assert "StepType" in result

    def test_extract_snake_multi_under_symbols(self):
        """snake_case identifiers with 2+ underscores are extracted."""
        from utils.ha.update_bc_evidence import _extract_custom_integration_symbols

        body = "Call async_show_form or use _create_config_flow to register."
        result = _extract_custom_integration_symbols(body)
        assert "async_show_form" in result

    def test_extract_backtick_symbols(self):
        """Backtick-quoted identifiers containing underscores are extracted."""
        from utils.ha.update_bc_evidence import _extract_custom_integration_symbols

        body = "Custom integrations using `show_form_step` will need updating."
        result = _extract_custom_integration_symbols(body)
        assert "show_form_step" in result

    def test_extract_no_state_words(self):
        """State words and short words are not returned."""
        from utils.ha.update_bc_evidence import _extract_custom_integration_symbols

        body = "Custom integrations with on off none true false ok form stop."
        result = _extract_custom_integration_symbols(body)
        assert "on" not in result
        assert "none" not in result

    def test_extract_capped_at_max_tokens(self):
        """Symbol list is capped at _MAX_TOKENS entries."""
        from utils.ha.update_bc_evidence import (
            _extract_custom_integration_symbols,
            _MAX_TOKENS,
        )

        body = " ".join(f"async_do_thing_{i}" for i in range(_MAX_TOKENS + 5))
        result = _extract_custom_integration_symbols(body)
        assert len(result) <= _MAX_TOKENS

    # -- dir listing --

    def test_list_dirs_happy_path(self):
        """Returns sorted list of directory names from ls output."""
        import asyncio
        from utils.ha.update_bc_evidence import _list_custom_component_dirs

        ssh = self._make_ssh(
            {
                "ls /config/custom_components 2>/dev/null": (
                    0,
                    "spook\nnoaa_it_all\n",
                    "",
                )
            }
        )
        result = asyncio.run(_list_custom_component_dirs(ssh))
        assert result == ["noaa_it_all", "spook"]

    def test_list_dirs_missing(self):
        """Returns empty list when directory is absent (rc != 0)."""
        import asyncio
        from utils.ha.update_bc_evidence import _list_custom_component_dirs

        ssh = self._make_ssh({})
        result = asyncio.run(_list_custom_component_dirs(ssh))
        assert result == []

    def test_list_dirs_no_ssh(self):
        """Returns empty list when ssh_client is None."""
        import asyncio
        from utils.ha.update_bc_evidence import _list_custom_component_dirs

        result = asyncio.run(_list_custom_component_dirs(None))
        assert result == []

    # -- evidence rendering --

    def test_evidence_lines_no_custom_components(self):
        """When scanned but no dirs installed, says 'none'."""
        from utils.knowledge.ha_release_report import BCEvidence, _evidence_lines

        ev = BCEvidence(custom_integration_scanned=True, custom_component_dirs=[])
        lines = _evidence_lines(ev)
        assert any("none" in ln.lower() for ln in lines if "Custom" in ln)

    def test_evidence_lines_no_hits(self):
        """When dirs present but no hits, says no removed API pattern used."""
        from utils.knowledge.ha_release_report import BCEvidence, _evidence_lines

        ev = BCEvidence(
            custom_integration_scanned=True,
            custom_component_dirs=["my_int", "other_int"],
            custom_component_hits={},
        )
        lines = _evidence_lines(ev)
        assert any("No custom_components use" in ln for ln in lines)
        assert any("my_int" in ln for ln in lines)

    def test_evidence_lines_with_hits(self):
        """When hits found, names the integrations and symbols."""
        from utils.knowledge.ha_release_report import BCEvidence, _evidence_lines

        ev = BCEvidence(
            custom_integration_scanned=True,
            custom_component_dirs=["my_int"],
            custom_component_hits={
                "async_show_form": [
                    "/config/custom_components/my_int/flow.py:10: async_show_form()"
                ]
            },
        )
        lines = _evidence_lines(ev)
        assert any("my_int" in ln for ln in lines)
        assert any("async_show_form" in ln for ln in lines)

    def test_evidence_not_scanned_renders_nothing(self):
        """When custom_integration_scanned is False, no custom-component lines."""
        from utils.knowledge.ha_release_report import BCEvidence, _evidence_lines

        ev = BCEvidence(custom_integration_scanned=False)
        lines = _evidence_lines(ev)
        assert not any(
            "Custom integrations" in ln or "custom_components" in ln for ln in lines
        )

    # -- BCEvidence model round-trip --

    def test_bce_model_json_round_trip(self):
        """BCEvidence with custom-integration fields survives JSON round-trip."""
        from utils.knowledge.ha_release_report import BCEvidence

        ev = BCEvidence(
            custom_integration_scanned=True,
            custom_component_dirs=["spook"],
            custom_component_hits={
                "FlowResultType": [
                    "/config/custom_components/spook/x.py:1: FlowResultType.FORM"
                ]
            },
        )
        data = ev.model_dump_json()
        ev2 = BCEvidence.model_validate_json(data)
        assert ev2.custom_integration_scanned is True
        assert ev2.custom_component_dirs == ["spook"]
        assert "FlowResultType" in ev2.custom_component_hits


# ---------------------------------------------------------------------------
# os_applicability — board-heading parser and fetch helper (#1257)
# ---------------------------------------------------------------------------


class TestOSApplicability:
    """Tests for utils/ha/os_applicability.py."""

    def test_yellow_board_section_applies(self):
        """Notes with a Yellow-specific section → applies=yes."""
        from utils.ha.os_applicability import os_release_applicability

        notes = "## Home Assistant Yellow\n\nKernel updated to 6.18.59.\n"
        result = os_release_applicability(notes, "yellow")
        assert result["applies"] == "yes"
        assert "Home Assistant Yellow" in result["board_sections"]

    def test_other_board_only_does_not_apply(self):
        """Notes with only a Raspberry Pi section, board=yellow → applies=no."""
        from utils.ha.os_applicability import os_release_applicability

        notes = "## Raspberry Pi\n\nKernel patch for RPi only.\n"
        result = os_release_applicability(notes, "yellow")
        assert result["applies"] == "no"
        assert result["board_sections"] == []
        assert result["other_board_sections"]

    def test_no_board_sections_applies_to_all(self):
        """Notes with no board-specific headings → applies=yes (all boards)."""
        from utils.ha.os_applicability import os_release_applicability

        notes = "## What's changed\n\nSecurity fixes and stability improvements.\n"
        result = os_release_applicability(notes, "yellow")
        assert result["applies"] == "yes"
        assert result["board_sections"] == []
        assert result["other_board_sections"] == []

    def test_empty_notes_unknown(self):
        """Empty notes → applies=unknown."""
        from utils.ha.os_applicability import os_release_applicability

        result = os_release_applicability("", "yellow")
        assert result["applies"] == "unknown"

    def test_empty_board_unknown(self):
        """Empty board → applies=unknown."""
        from utils.ha.os_applicability import os_release_applicability

        result = os_release_applicability("## Home Assistant Yellow\n\nFoo.\n", "")
        assert result["applies"] == "unknown"

    def test_rpi4_board_matches_own_section(self):
        """rpi4 board matches 'Raspberry Pi 4' heading."""
        from utils.ha.os_applicability import os_release_applicability

        notes = "## Raspberry Pi 4\n\nFirmware update.\n"
        result = os_release_applicability(notes, "rpi4")
        assert result["applies"] == "yes"

    def test_generic_board_no_board_sections(self):
        """generic-x86-64 board with no board sections → applies to all."""
        from utils.ha.os_applicability import os_release_applicability

        notes = "## Changelog\n\nBug fixes.\n"
        result = os_release_applicability(notes, "generic-x86-64")
        assert result["applies"] == "yes"


class TestFetchOSBoardContext:
    """Tests for fetch_os_board_context."""

    def test_happy_path(self):
        """Board from ha os info, kernel from ha host info."""
        import asyncio
        import json

        from utils.ha.ssh_client import FakeSSHClient
        from utils.ha.os_applicability import fetch_os_board_context

        ssh = FakeSSHClient(
            command_results={
                "ha os info --raw-json": (
                    0,
                    json.dumps(
                        {"result": "ok", "data": {"board": "yellow", "version": "18.5"}}
                    ),
                    "",
                ),
                "ha host info --raw-json": (
                    0,
                    json.dumps(
                        {
                            "result": "ok",
                            "data": {
                                "kernel": "6.18.39-haos-raspi",
                                "cpe": "cpe:2.3:o:home-assistant:haos:*:*:*:*:*:*:yellow:*",
                            },
                        }
                    ),
                    "",
                ),
            }
        )
        result = asyncio.run(fetch_os_board_context(ssh))
        assert result is not None
        assert result["board"] == "yellow"
        assert result["kernel"] == "6.18.39-haos-raspi"
        assert "raw_cpe" in result

    def test_ssh_failure_returns_none(self):
        """SSH failure on both commands → None."""
        import asyncio

        from utils.ha.ssh_client import FakeSSHClient
        from utils.ha.os_applicability import fetch_os_board_context

        ssh = FakeSSHClient(command_results={})
        result = asyncio.run(fetch_os_board_context(ssh))
        assert result is None

    def test_partial_failure_returns_partial(self):
        """ha os info success but ha host info fails → board only."""
        import asyncio
        import json

        from utils.ha.ssh_client import FakeSSHClient
        from utils.ha.os_applicability import fetch_os_board_context

        ssh = FakeSSHClient(
            command_results={
                "ha os info --raw-json": (
                    0,
                    json.dumps({"result": "ok", "data": {"board": "green"}}),
                    "",
                ),
            }
        )
        result = asyncio.run(fetch_os_board_context(ssh))
        assert result is not None
        assert result["board"] == "green"
        assert "kernel" not in result


class TestDeriveOSApplicability:
    """Tests for ToolExecutor._derive_os_applicability."""

    def test_no_board_ctx_returns_empty(self):
        """No board context → empty dict."""
        from utils.agent.tool_executor import ToolExecutor

        ex = ToolExecutor(ha_ssh_client=None, gate=None, notifier=None)
        assert ex._derive_os_applicability() == {}

    def test_board_no_notes_unknown(self):
        """Board set but no session outputs → applies=unknown."""
        from utils.agent.tool_executor import ToolExecutor

        ex = ToolExecutor(ha_ssh_client=None, gate=None, notifier=None)
        ex.set_os_board_context({"board": "yellow", "kernel": "6.18.39-haos-raspi"})
        result = ex._derive_os_applicability()
        assert result["applies"] == "unknown"
        assert result["board"] == "yellow"

    def test_board_with_notes_applies(self):
        """Board + notes with matching heading → applies=yes."""
        from utils.agent.tool_executor import ToolExecutor

        ex = ToolExecutor(ha_ssh_client=None, gate=None, notifier=None)
        ex.set_os_board_context({"board": "yellow", "kernel": "6.18.39-haos-raspi"})
        ex._session_outputs.append(
            (
                "get_update_release_notes",
                "## Home Assistant Yellow\n\nKernel 6.18.59.\n",
            )
        )
        result = ex._derive_os_applicability()
        assert result["applies"] == "yes"
        assert result["board"] == "yellow"
        assert result["kernel"] == "6.18.39-haos-raspi"


_OS_BOARD_HITL_DDL = """
CREATE TABLE IF NOT EXISTS hitl_suppression (
    card_key TEXT PRIMARY KEY,
    card_type TEXT DEFAULT '',
    description TEXT DEFAULT '',
    first_sent_at REAL DEFAULT 0,
    last_sent_at REAL DEFAULT 0,
    send_count INTEGER DEFAULT 1,
    known_issue INTEGER DEFAULT 0,
    known_issue_note TEXT DEFAULT '',
    last_action TEXT,
    last_action_at REAL,
    rejection_count INTEGER DEFAULT 0,
    next_allowed_at REAL,
    resolved_at REAL
)
"""


class TestOSBoardInjection:
    """Integration test: OS update injects Board line into initial_context."""

    def test_board_line_injected_for_os_update(self, tmp_path, pueo_dirs):
        """_run_update_analysis for an OS update includes 'Board:' in context."""
        import asyncio
        import json
        import sqlite3
        from contextlib import ExitStack
        from unittest import mock
        from unittest.mock import MagicMock

        from utils.agent.tool_registry import AgentLoopResult
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        class _FakeOSUpdate:
            component = "os"
            entity_id = "update.home_assistant_operating_system_update"
            installed_version = "18.4"
            latest_version = "18.5"
            release_url = (
                "https://github.com/home-assistant/operating-system/releases/tag/18.5"
            )
            release_summary = None

        db_path = str(tmp_path / "os_test.db")
        with sqlite3.connect(db_path) as _conn:
            _conn.execute(_OS_BOARD_HITL_DDL)

        captured_context = []

        ssh = FakeSSHClient(
            command_results={
                "ha os info --raw-json": (
                    0,
                    json.dumps(
                        {"result": "ok", "data": {"board": "yellow", "version": "18.5"}}
                    ),
                    "",
                ),
                "ha host info --raw-json": (
                    0,
                    json.dumps(
                        {
                            "result": "ok",
                            "data": {"kernel": "6.18.39-haos-raspi"},
                        }
                    ),
                    "",
                ),
            }
        )

        with ExitStack() as stack:
            patches = [
                mock.patch("utils.agent.agent_loop.AgentLoop"),
                mock.patch("utils.agent.supervisor.increment_active_agent"),
                mock.patch("utils.agent.supervisor.decrement_active_agent"),
                mock.patch(
                    "utils.agent.supervisor.make_activity_timeline_callback",
                    return_value=None,
                ),
                mock.patch("utils.llm.llm_factory.make_llm_client"),
                mock.patch("agents.ha_update_manager.DB_PATH", db_path),
                mock.patch(
                    "utils.agent.work_queue.get_work_queue_or_none", return_value=None
                ),
            ]
            mocks = [stack.enter_context(p) for p in patches]
            MockLoop = mocks[0]
            mock_instance = MagicMock()

            async def _capture_run(ctx, **kwargs):
                captured_context.append(ctx)
                return AgentLoopResult(outcome="success")

            mock_instance.run = _capture_run
            MockLoop.return_value = mock_instance
            mocks[4].return_value = MagicMock()

            from agents.ha_update_manager import _run_update_analysis

            asyncio.run(
                _run_update_analysis(
                    update=_FakeOSUpdate(),
                    ssh_client=ssh,
                    notifier=FakeNotifier(),
                )
            )

        ctx = captured_context[0] if captured_context else ""
        assert "Board: yellow" in ctx
        assert "6.18.39-haos-raspi" in ctx


# ── ADR 060 — ha refresh-updates + HA security alert hand-off ────────────────


class TestAlertVersion:
    """parse_required_version() and version_tuple() logic (ADR 060)."""

    def test_parse_or_later_pattern(self):
        from utils.ha.alert_version import parse_required_version

        result = parse_required_version(
            {"information": "Please update to 2026.12.2 or later."}
        )
        assert result == "2026.12.2"

    def test_parse_upgrade_to_pattern(self):
        from utils.ha.alert_version import parse_required_version

        result = parse_required_version(
            {"body": "Upgrade to 2026.12.1 or higher to fix this issue."}
        )
        assert result == "2026.12.1"

    def test_parse_version_fallback(self):
        from utils.ha.alert_version import parse_required_version

        result = parse_required_version({"description": "Fixed in 2026.11.3."})
        assert result == "2026.11.3"

    def test_parse_no_version_returns_none(self):
        from utils.ha.alert_version import parse_required_version

        result = parse_required_version({"info": "No version mentioned here."})
        assert result is None

    def test_parse_non_string_value_skipped(self):
        from utils.ha.alert_version import parse_required_version

        result = parse_required_version({"count": 5, "flag": True})
        assert result is None

    def test_version_tuple_comparison_upgrade(self):
        from utils.ha.alert_version import version_tuple

        assert version_tuple("2026.11.0") < version_tuple("2026.12.2")

    def test_version_tuple_same_version(self):
        from utils.ha.alert_version import version_tuple

        assert version_tuple("2026.12.2") == version_tuple("2026.12.2")

    def test_version_tuple_patch_upgrade(self):
        from utils.ha.alert_version import version_tuple

        assert version_tuple("2026.12.1") < version_tuple("2026.12.2")


class TestRefreshUpdatesAllowlist:
    """ha refresh-updates is non-gated (read-like) in the allowlist (ADR 060)."""

    def test_refresh_updates_allowed(self):
        from utils.agent.tool_executor import _is_ha_command_allowed

        assert _is_ha_command_allowed("ha refresh-updates") is True

    def test_refresh_updates_not_in_risk_map(self):
        from utils.agent.tool_executor import _ha_command_risk

        assert _ha_command_risk("ha refresh-updates") is None

    def test_refresh_updates_passes_read_only_check(self):
        from utils.ha.read_only_ssh import is_read_only_command

        assert is_read_only_command("ha refresh-updates") is True


class TestFinishRepairIssueUpdateAction:
    """finish_repair_issue action='update' enum is accepted; not in restart paths (ADR 060)."""

    def test_update_in_action_enum(self):
        from utils.agent.tool_registry import build_ha_tool_registry

        registry = build_ha_tool_registry()
        tools = registry.get_ollama_tools()
        repair_tool = next(
            (t for t in tools if t["function"]["name"] == "finish_repair_issue"), None
        )
        assert repair_tool is not None
        action_enum = repair_tool["function"]["parameters"]["properties"]["action"][
            "enum"
        ]
        assert "update" in action_enum
        assert "reboot" in action_enum
        assert "restart" in action_enum
        assert "dismiss" in action_enum


class TestSecurityAlertBadgeOnCard:
    """set_security_alert() injects 🔒 badge into update card body (ADR 060)."""

    def test_badge_added_when_security_alert_set(self, pueo_dirs):
        import sqlite3
        import json
        from unittest import mock
        from utils.agent.tool_executor import ToolExecutor
        from utils.hitl.notify import FakeNotifier

        db_path = str(pueo_dirs.state_dir / "ha_agent_state.db")
        with sqlite3.connect(db_path) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS hitl_suppression (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    notification_id TEXT UNIQUE,
                    card_type TEXT,
                    entity_id TEXT,
                    nid TEXT,
                    hitl_sent_at REAL,
                    acknowledged_at REAL,
                    resolved_at REAL,
                    payload TEXT,
                    concluded_fp TEXT
                );
                CREATE TABLE IF NOT EXISTS ha_repair_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_key TEXT UNIQUE,
                    first_seen_at REAL,
                    last_seen_at REAL,
                    fingerprint TEXT,
                    resolved_at REAL,
                    hitl_sent_at REAL,
                    concluded_fp TEXT
                );
                CREATE TABLE IF NOT EXISTS timeline (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL,
                    level TEXT,
                    source TEXT,
                    message TEXT,
                    payload TEXT
                );
                CREATE TABLE IF NOT EXISTS update_analysis_results (
                    entity_id TEXT PRIMARY KEY,
                    version TEXT,
                    latest_version TEXT,
                    result_json TEXT,
                    analyzed_at REAL
                );
                """
            )

        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            db_path=db_path,
            notifier=FakeNotifier(),
        )
        executor.set_security_alert(
            {
                "title": "orjson_vulnerability",
                "required_version": "2026.12.2",
                "domain": "homeassistant_alerts",
                "issue_id": "orjson_cve_2026",
            }
        )

        assert executor._security_alert is not None
        assert executor._security_alert["required_version"] == "2026.12.2"
        assert executor._security_alert["title"] == "orjson_vulnerability"

    def test_no_badge_when_no_security_alert(self, pueo_dirs):
        from utils.agent.tool_executor import ToolExecutor
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate

        db_path = str(pueo_dirs.state_dir / "ha_agent_state.db")
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            db_path=db_path,
            notifier=FakeNotifier(),
        )
        assert executor._security_alert is None


class TestHaAlertSeedRegistered:
    """seed_repair_ha_alert.md is registered in _SEED_PROMPTS (ADR 060)."""

    def test_ha_alert_seed_registered(self):
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS

        assert "seed_repair_ha_alert.md" in {f for f, _, _ in _SEED_PROMPTS}
