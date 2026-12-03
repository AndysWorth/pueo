"""Tests for OllamaClient debug logging — no real Ollama connection required."""

import asyncio
import logging
import unittest.mock

import pytest


class TestOllamaClientChatLogging:
    """OllamaClient.chat() emits llm_request/llm_response DEBUG events."""

    def _make_client(self, monkeypatch):
        """Return an OllamaClient with the underlying ollama.AsyncClient stubbed out."""
        import ollama

        monkeypatch.setattr(
            ollama, "AsyncClient", lambda host: unittest.mock.MagicMock()
        )
        # Re-import after patching so __init__ picks up the mock
        import importlib
        import utils.llm.ollama_client as mod

        importlib.reload(mod)
        client = mod.OllamaClient()
        fake_resp = unittest.mock.MagicMock()
        fake_resp.message.content = '{"field": "val"}'
        client._client.chat = unittest.mock.AsyncMock(return_value=fake_resp)
        return client

    def test_chat_emits_llm_request_and_response(self, monkeypatch, caplog):
        """chat() emits both llm_request and llm_response at DEBUG level."""
        client = self._make_client(monkeypatch)
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)

        with caplog.at_level(logging.DEBUG, logger="pueo.llm.ollama"):
            asyncio.run(
                client.chat(
                    model="test-model",
                    messages=[{"role": "user", "content": "hi"}],
                    options={},
                    format={},
                )
            )

        events = [r.msg for r in caplog.records]
        assert "llm_request" in events
        assert "llm_response" in events

    def test_chat_llm_request_has_call_type_chat(self, monkeypatch, caplog):
        """llm_request from chat() carries call_type='chat'."""
        client = self._make_client(monkeypatch)
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)

        with caplog.at_level(logging.DEBUG, logger="pueo.llm.ollama"):
            asyncio.run(
                client.chat(
                    model="test-model",
                    messages=[{"role": "user", "content": "hi"}],
                    options={},
                    format={},
                )
            )

        req = next(r for r in caplog.records if r.msg == "llm_request")
        assert req.call_type == "chat"  # type: ignore[attr-defined]

    def test_chat_llm_request_has_messages_summary(self, monkeypatch, caplog):
        """llm_request includes messages_summary with role and preview per message."""
        client = self._make_client(monkeypatch)
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)

        with caplog.at_level(logging.DEBUG, logger="pueo.llm.ollama"):
            asyncio.run(
                client.chat(
                    model="test-model",
                    messages=[{"role": "user", "content": "hello world"}],
                    options={},
                    format={},
                )
            )

        req = next(r for r in caplog.records if r.msg == "llm_request")
        summary = req.messages_summary  # type: ignore[attr-defined]
        assert summary == [{"role": "user", "preview": "hello world"}]

    def test_chat_llm_response_has_content_preview_and_duration(
        self, monkeypatch, caplog
    ):
        """llm_response includes content_preview and a non-negative duration_ms."""
        client = self._make_client(monkeypatch)
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)

        with caplog.at_level(logging.DEBUG, logger="pueo.llm.ollama"):
            asyncio.run(
                client.chat(
                    model="test-model",
                    messages=[{"role": "user", "content": "hi"}],
                    options={},
                    format={},
                )
            )

        resp = next(r for r in caplog.records if r.msg == "llm_response")
        assert resp.call_type == "chat"  # type: ignore[attr-defined]
        assert hasattr(resp, "content_preview")
        assert resp.duration_ms >= 0  # type: ignore[attr-defined]

    def test_chat_emits_llm_request_full_at_debug(self, monkeypatch, caplog):
        """chat() emits llm_request_full with full messages at DEBUG level."""
        client = self._make_client(monkeypatch)
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        msgs = [{"role": "user", "content": "full content here"}]

        with caplog.at_level(logging.DEBUG, logger="pueo.llm.ollama"):
            asyncio.run(client.chat(model="m", messages=msgs, options={}, format={}))

        req_full = next(r for r in caplog.records if r.msg == "llm_request_full")
        assert req_full.messages == msgs  # type: ignore[attr-defined]

    def test_chat_emits_llm_response_full_at_debug(self, monkeypatch, caplog):
        """chat() emits llm_response_full with untruncated content at DEBUG level."""
        client = self._make_client(monkeypatch)
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        long_content = "x" * 1000
        client._client.chat.return_value.message.content = long_content

        with caplog.at_level(logging.DEBUG, logger="pueo.llm.ollama"):
            asyncio.run(
                client.chat(
                    model="m",
                    messages=[{"role": "user", "content": "hi"}],
                    options={},
                    format={},
                )
            )

        resp_full = next(r for r in caplog.records if r.msg == "llm_response_full")
        assert resp_full.content == long_content  # type: ignore[attr-defined]
        assert len(resp_full.content) == 1000  # type: ignore[attr-defined]

    def test_chat_no_full_events_at_info(self, monkeypatch, caplog):
        """chat() does NOT emit llm_request_full or llm_response_full at INFO level."""
        client = self._make_client(monkeypatch)
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)

        with caplog.at_level(logging.INFO, logger="pueo.llm.ollama"):
            asyncio.run(
                client.chat(
                    model="m",
                    messages=[{"role": "user", "content": "hi"}],
                    options={},
                    format={},
                )
            )

        events = [r.msg for r in caplog.records]
        assert "llm_request_full" not in events
        assert "llm_response_full" not in events


class TestOllamaClientChatWithToolsLogging:
    """OllamaClient.chat_with_tools() full-payload DEBUG events."""

    def _make_client(self, monkeypatch):
        import ollama

        monkeypatch.setattr(
            ollama, "AsyncClient", lambda host: unittest.mock.MagicMock()
        )
        import importlib
        import utils.llm.ollama_client as mod

        importlib.reload(mod)
        client = mod.OllamaClient()
        fake_resp = unittest.mock.MagicMock()
        fake_resp.message.content = "text response"
        fake_tc = unittest.mock.MagicMock()
        fake_tc.function.name = "run_ha_command"
        fake_tc.function.arguments = {"command": "df -h"}
        fake_resp.message.tool_calls = [fake_tc]
        fake_resp.eval_duration = None
        fake_resp.load_duration = None
        client._client.chat = unittest.mock.AsyncMock(return_value=fake_resp)
        return client

    def test_chat_with_tools_emits_request_full(self, monkeypatch, caplog):
        """chat_with_tools() emits llm_request_full with tool names list."""
        client = self._make_client(monkeypatch)
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        msgs = [{"role": "user", "content": "check disk"}]
        tools = [{"function": {"name": "run_ha_command", "parameters": {}}}]

        with caplog.at_level(logging.DEBUG, logger="pueo.llm.ollama"):
            asyncio.run(client.chat_with_tools(model="m", messages=msgs, tools=tools))

        req_full = next(r for r in caplog.records if r.msg == "llm_request_full")
        assert req_full.messages == msgs  # type: ignore[attr-defined]
        assert "run_ha_command" in req_full.tools  # type: ignore[attr-defined]

    def test_chat_with_tools_emits_response_full_with_tool_args(
        self, monkeypatch, caplog
    ):
        """chat_with_tools() emits llm_response_full with full tool call arguments."""
        client = self._make_client(monkeypatch)
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        msgs = [{"role": "user", "content": "check disk"}]
        tools = [{"function": {"name": "run_ha_command", "parameters": {}}}]

        with caplog.at_level(logging.DEBUG, logger="pueo.llm.ollama"):
            asyncio.run(client.chat_with_tools(model="m", messages=msgs, tools=tools))

        resp_full = next(r for r in caplog.records if r.msg == "llm_response_full")
        tc_list = resp_full.tool_calls  # type: ignore[attr-defined]
        assert len(tc_list) == 1
        assert tc_list[0]["name"] == "run_ha_command"
        assert tc_list[0]["arguments"] == {"command": "df -h"}

    def test_chat_with_tools_no_full_events_at_info(self, monkeypatch, caplog):
        """chat_with_tools() does NOT emit full events at INFO level."""
        client = self._make_client(monkeypatch)
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)

        with caplog.at_level(logging.INFO, logger="pueo.llm.ollama"):
            asyncio.run(
                client.chat_with_tools(
                    model="m",
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                )
            )

        events = [r.msg for r in caplog.records]
        assert "llm_request_full" not in events
        assert "llm_response_full" not in events


class TestOllamaClientChatThink:
    """OllamaClient.chat() passes think when set, omits it when None."""

    def _make_client(self, monkeypatch):
        import ollama

        monkeypatch.setattr(
            ollama, "AsyncClient", lambda host: unittest.mock.MagicMock()
        )
        import importlib
        import utils.llm.ollama_client as mod

        importlib.reload(mod)
        client = mod.OllamaClient()
        fake_resp = unittest.mock.MagicMock()
        fake_resp.message.content = '{"ok": true}'
        fake_resp.done_reason = "stop"
        client._client.chat = unittest.mock.AsyncMock(return_value=fake_resp)
        return client

    def test_think_false_passed_to_ollama(self, monkeypatch):
        """chat() passes think=False when specified."""
        client = self._make_client(monkeypatch)
        asyncio.run(
            client.chat(
                model="qwen3:8b",
                messages=[{"role": "user", "content": "hi"}],
                options={"temperature": 0.0},
                format={},
                think=False,
            )
        )
        call_kwargs = client._client.chat.call_args[1]
        assert call_kwargs.get("think") is False

    def test_think_none_not_passed_to_ollama(self, monkeypatch):
        """chat() omits think entirely when think=None."""
        client = self._make_client(monkeypatch)
        asyncio.run(
            client.chat(
                model="llama3:8b",
                messages=[{"role": "user", "content": "hi"}],
                options={"temperature": 0.0},
                format={},
                think=None,
            )
        )
        call_kwargs = client._client.chat.call_args[1]
        assert "think" not in call_kwargs

    def test_truncation_logs_one_shot_truncated(self, monkeypatch, caplog):
        """chat() logs one_shot_truncated at WARNING when done_reason='length'."""
        import ollama

        monkeypatch.setattr(
            ollama, "AsyncClient", lambda host: unittest.mock.MagicMock()
        )
        import importlib
        import utils.llm.ollama_client as mod

        importlib.reload(mod)
        client = mod.OllamaClient()
        fake_resp = unittest.mock.MagicMock()
        fake_resp.message.content = ""
        fake_resp.message.thinking = "lots of thinking..."
        fake_resp.done_reason = "length"
        fake_resp.eval_count = 1024
        client._client.chat = unittest.mock.AsyncMock(return_value=fake_resp)

        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        with caplog.at_level(logging.WARNING, logger="pueo.llm.ollama"):
            asyncio.run(
                client.chat(
                    model="qwen3:8b",
                    messages=[{"role": "user", "content": "hi"}],
                    options={"temperature": 0.0, "num_predict": 1024},
                    format={},
                    think=False,
                )
            )

        events = [r.msg for r in caplog.records]
        assert "one_shot_truncated" in events
        trunc = next(r for r in caplog.records if r.msg == "one_shot_truncated")
        assert trunc.eval_count == 1024  # type: ignore[attr-defined]
        assert trunc.num_predict == 1024  # type: ignore[attr-defined]


class TestFakeLLMClientChat:
    """FakeLLMClient.chat() records think in calls list."""

    def test_think_false_recorded(self):
        """FakeLLMClient records think=False when passed."""
        from utils.llm.ollama_client import FakeLLMClient

        client = FakeLLMClient('{"is_valid": true}')
        asyncio.run(
            client.chat(
                model="qwen3:8b",
                messages=[{"role": "user", "content": "hi"}],
                options={},
                format={},
                think=False,
            )
        )
        assert client.calls[0]["think"] is False

    def test_think_none_recorded(self):
        """FakeLLMClient records think=None when omitted (non-thinking model)."""
        from utils.llm.ollama_client import FakeLLMClient

        client = FakeLLMClient('{"is_valid": true}')
        asyncio.run(
            client.chat(
                model="llama3:8b",
                messages=[{"role": "user", "content": "hi"}],
                options={},
                format={},
                think=None,
            )
        )
        assert client.calls[0]["think"] is None


class TestOllamaClientTokenCounts:
    """OllamaClient.chat_with_tools() exposes token counts in _ollama_timing."""

    def _make_client_with_token_counts(self, monkeypatch, input_tokens, output_tokens):
        import ollama

        monkeypatch.setattr(
            ollama, "AsyncClient", lambda host: unittest.mock.MagicMock()
        )
        import importlib
        import utils.llm.ollama_client as mod

        importlib.reload(mod)
        client = mod.OllamaClient()
        fake_resp = unittest.mock.MagicMock()
        fake_resp.message.content = "answer"
        fake_resp.message.tool_calls = []
        fake_resp.eval_duration = None
        fake_resp.load_duration = None
        fake_resp.prompt_eval_count = input_tokens
        fake_resp.eval_count = output_tokens
        client._client.chat = unittest.mock.AsyncMock(return_value=fake_resp)
        return client

    def test_token_counts_present_in_ollama_timing(self, monkeypatch):
        """chat_with_tools() returns _ollama_timing with input_tokens and output_tokens."""
        client = self._make_client_with_token_counts(monkeypatch, 123, 45)
        result = asyncio.run(
            client.chat_with_tools(
                model="m",
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
            )
        )
        timing = result.get("_ollama_timing", {})
        assert timing.get("input_tokens") == 123
        assert timing.get("output_tokens") == 45

    def test_token_counts_none_when_missing(self, monkeypatch):
        """When Ollama does not return token counts, _ollama_timing values are None."""
        import ollama

        monkeypatch.setattr(
            ollama, "AsyncClient", lambda host: unittest.mock.MagicMock()
        )
        import importlib
        import utils.llm.ollama_client as mod

        importlib.reload(mod)
        client = mod.OllamaClient()
        fake_resp = unittest.mock.MagicMock(spec=[])
        fake_resp.message = unittest.mock.MagicMock()
        fake_resp.message.content = "answer"
        fake_resp.message.tool_calls = []
        client._client.chat = unittest.mock.AsyncMock(return_value=fake_resp)
        result = asyncio.run(
            client.chat_with_tools(
                model="m",
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
            )
        )
        timing = result.get("_ollama_timing", {})
        assert timing.get("input_tokens") is None
        assert timing.get("output_tokens") is None


class TestOllamaClientChatWithToolsTruncation:
    """OllamaClient.chat_with_tools() exposes done_reason and logs tool_call_truncated."""

    def _make_client(self, monkeypatch, done_reason="stop"):
        import ollama

        monkeypatch.setattr(
            ollama, "AsyncClient", lambda host: unittest.mock.MagicMock()
        )
        import importlib
        import utils.llm.ollama_client as mod

        importlib.reload(mod)
        client = mod.OllamaClient()
        fake_resp = unittest.mock.MagicMock()
        fake_resp.message.content = ""
        fake_resp.message.tool_calls = []
        fake_resp.message.thinking = None
        fake_resp.done_reason = done_reason
        fake_resp.eval_count = 1024
        fake_resp.eval_duration = None
        fake_resp.load_duration = None
        fake_resp.prompt_eval_count = None
        client._client.chat = unittest.mock.AsyncMock(return_value=fake_resp)
        return client

    def test_done_reason_included_in_result(self, monkeypatch):
        """chat_with_tools() returns _done_reason when present."""
        client = self._make_client(monkeypatch, done_reason="stop")
        result = asyncio.run(
            client.chat_with_tools(
                model="m",
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
            )
        )
        assert result.get("_done_reason") == "stop"

    def test_done_reason_absent_when_none(self, monkeypatch):
        """chat_with_tools() omits _done_reason when done_reason is falsy."""
        import ollama

        monkeypatch.setattr(
            ollama, "AsyncClient", lambda host: unittest.mock.MagicMock()
        )
        import importlib
        import utils.llm.ollama_client as mod

        importlib.reload(mod)
        client = mod.OllamaClient()
        fake_resp = unittest.mock.MagicMock(spec=[])
        fake_resp.message = unittest.mock.MagicMock()
        fake_resp.message.content = "answer"
        fake_resp.message.tool_calls = []
        # spec=[] means getattr returns AttributeError, so done_reason is not set
        client._client.chat = unittest.mock.AsyncMock(return_value=fake_resp)
        result = asyncio.run(
            client.chat_with_tools(
                model="m",
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
            )
        )
        assert "_done_reason" not in result

    def test_truncation_logs_tool_call_truncated(self, monkeypatch, caplog):
        """chat_with_tools() logs tool_call_truncated at WARNING when done_reason='length'."""
        client = self._make_client(monkeypatch, done_reason="length")
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        with caplog.at_level(logging.WARNING, logger="pueo.llm.ollama"):
            asyncio.run(
                client.chat_with_tools(
                    model="qwen3:8b",
                    messages=[{"role": "user", "content": "hi"}],
                    tools=[],
                    options={"temperature": 0.0, "num_predict": 1024},
                )
            )
        events = [r.msg for r in caplog.records]
        assert "tool_call_truncated" in events
        trunc = next(r for r in caplog.records if r.msg == "tool_call_truncated")
        assert trunc.eval_count == 1024  # type: ignore[attr-defined]
        assert trunc.num_predict == 1024  # type: ignore[attr-defined]
        assert trunc.thinking_len == 0  # type: ignore[attr-defined]
