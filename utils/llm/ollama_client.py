"""LLM client implementations: real (Ollama) and fake (for tests)."""

from __future__ import annotations

import logging
import time
from typing import Any, Literal, Union

import ollama

from config import OLLAMA_ENDPOINT
from utils.core.logging import get_logger

log = get_logger("llm.ollama")


def _resolve_think(model: str, think: Any) -> Any:
    """Return the effective think value for *model*.

    When ``think is False`` and the model's probe result is a level string
    (e.g. ``"minimal"``), substitutes that level so the caller never passes
    ``False`` to a model that ignores it.
    """
    if think is not False:
        return think
    from utils.disk.hardware import get_think_off_resolved

    resolved = get_think_off_resolved(model)
    if resolved is False:
        return False
    # resolved is a level string — substitute it.
    log.debug("think_off_substituted", model=model, resolved=resolved)
    return resolved


def _scale_num_predict(
    options: dict | None, requested_think: Any, effective_think: Any
) -> dict | None:
    """Double ``num_predict`` when think was substituted from False to a level.

    A model that needs explicit thinking tokens requires roughly 2× the
    ``num_predict`` budget to produce the same visible output.
    """
    if requested_think is not False:
        return options
    if effective_think is False or effective_think is None:
        return options
    if not options or options.get("num_predict") is None:
        return options
    return {**options, "num_predict": options["num_predict"] * 2}


class OllamaClient:
    """Wraps ollama.chat behind the LLMClientProtocol interface."""

    def __init__(self) -> None:
        self._client = ollama.AsyncClient(host=OLLAMA_ENDPOINT)

    async def chat(
        self,
        model: str,
        messages: list[dict],
        options: dict,
        format: dict,
        think: Union[
            bool, Literal["minimal", "none", "low", "medium", "high"], None
        ] = None,
    ) -> Any:
        t0 = time.monotonic()
        log.debug(
            "llm_request",
            model=model,
            call_type="chat",
            messages_count=len(messages),
            think=think,
            last_user_msg=(
                str(messages[-1].get("content", ""))[:300] if messages else ""
            ),
            messages_summary=[
                {"role": m["role"], "preview": str(m.get("content", ""))[:200]}
                for m in messages
            ],
        )
        if log._logger.isEnabledFor(logging.DEBUG):
            log.debug("llm_request_full", messages=messages, tools=[])
        effective_think = _resolve_think(model, think)
        effective_options = _scale_num_predict(options, think, effective_think)
        call_kwargs: dict = dict(
            model=model, messages=messages, options=effective_options, format=format
        )
        if effective_think is not None:
            call_kwargs["think"] = effective_think
        resp = await self._client.chat(**call_kwargs)
        content = str(getattr(getattr(resp, "message", None), "content", "") or "")
        duration_ms = round((time.monotonic() - t0) * 1000)
        log.debug(
            "llm_response",
            model=model,
            call_type="chat",
            content_preview=content[:300],
            duration_ms=duration_ms,
        )
        done_reason = getattr(resp, "done_reason", None)
        if done_reason == "length":
            thinking_raw = getattr(getattr(resp, "message", None), "thinking", None)
            log.warning(
                "one_shot_truncated",
                model=model,
                eval_count=getattr(resp, "eval_count", None),
                num_predict=options.get("num_predict") if options else None,
                content_len=len(content),
                thinking_len=len(thinking_raw) if thinking_raw else 0,
            )
        if log._logger.isEnabledFor(logging.DEBUG):
            thinking = getattr(getattr(resp, "message", None), "thinking", None)
            if thinking is None and "<think>" in content:
                import re as _re

                m = _re.search(r"<think>(.*?)</think>", content, _re.DOTALL)
                thinking = m.group(1).strip() if m else None
            log.debug(
                "llm_response_full",
                content=content,
                thinking=thinking,
                tool_calls=[],
                duration_ms=duration_ms,
            )
        return resp

    async def chat_with_tools(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict],
        options: dict | None = None,
        think: Union[
            bool, Literal["minimal", "none", "low", "medium", "high"], None
        ] = None,
        keep_alive: int | str | None = None,
    ) -> dict:
        t0 = time.monotonic()
        log.debug(
            "llm_request",
            model=model,
            messages_count=len(messages),
            tools_count=len(tools) if tools else 0,
            think=think,
            last_user_msg=(
                str(messages[-1].get("content", ""))[:300] if messages else ""
            ),
            messages_summary=[
                {"role": m["role"], "preview": str(m.get("content", ""))[:200]}
                for m in messages
            ],
        )
        if log._logger.isEnabledFor(logging.DEBUG):
            log.debug(
                "llm_request_full",
                messages=messages,
                tools=[t["function"]["name"] for t in (tools or [])],
            )
        effective_think = _resolve_think(model, think)
        effective_options = _scale_num_predict(
            options or {"temperature": 0.0}, think, effective_think
        )
        call_kwargs: dict[str, Any] = dict(
            model=model,
            messages=messages,
            tools=tools,
            options=effective_options,
        )
        if effective_think is not None:
            call_kwargs["think"] = effective_think
        if keep_alive is not None:
            call_kwargs["keep_alive"] = keep_alive
        resp = await self._client.chat(**call_kwargs)
        msg = resp.message
        result: dict = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            result["tool_calls"] = [
                {
                    "function": {
                        "name": tc.function.name,
                        "arguments": (
                            dict(tc.function.arguments) if tc.function.arguments else {}
                        ),
                    }
                }
                for tc in msg.tool_calls
            ]
        # Expose Ollama-native timings (nanoseconds → milliseconds).
        # eval_duration: pure generation; load_duration: model load.
        # Stored separately so load spikes don't inflate latency expectations.
        eval_ns = getattr(resp, "eval_duration", None)
        load_ns = getattr(resp, "load_duration", None)
        result["_ollama_timing"] = {
            "eval_ms": eval_ns / 1_000_000 if eval_ns else None,
            "load_ms": load_ns / 1_000_000 if load_ns else None,
            "input_tokens": getattr(resp, "prompt_eval_count", None),
            "output_tokens": getattr(resp, "eval_count", None),
        }
        # Extract thinking text for SQLite persistence.
        _thinking_raw = getattr(msg, "thinking", None)
        if _thinking_raw is None:
            _content_str = result.get("content", "") or ""
            if "<think>" in _content_str:
                import re as _re

                _m = _re.search(r"<think>(.*?)</think>", _content_str, _re.DOTALL)
                _thinking_raw = _m.group(1).strip() if _m else None
        if _thinking_raw:
            result["_thinking"] = _thinking_raw
        _done_reason = getattr(resp, "done_reason", None)
        if _done_reason:
            result["_done_reason"] = _done_reason
        if _done_reason == "length":
            log.warning(
                "tool_call_truncated",
                model=model,
                eval_count=getattr(resp, "eval_count", None),
                num_predict=options.get("num_predict") if options else None,
                thinking_len=len(_thinking_raw) if _thinking_raw else 0,
            )
        tool_calls = result.get("tool_calls", [])
        duration_ms = round((time.monotonic() - t0) * 1000)
        log.debug(
            "llm_response",
            model=model,
            tool_calls=[tc["function"]["name"] for tc in tool_calls],
            content_preview=str(result.get("content", ""))[:300],
            duration_ms=duration_ms,
        )
        if log._logger.isEnabledFor(logging.DEBUG):
            content = result.get("content", "")
            thinking = getattr(msg, "thinking", None)
            if thinking is None and "<think>" in str(content):
                import re as _re

                m = _re.search(r"<think>(.*?)</think>", str(content), _re.DOTALL)
                thinking = m.group(1).strip() if m else None
            log.debug(
                "llm_response_full",
                content=content,
                thinking=thinking,
                tool_calls=[
                    {
                        "name": tc["function"]["name"],
                        "arguments": tc["function"]["arguments"],
                    }
                    for tc in tool_calls
                ],
                eval_ms=result["_ollama_timing"].get("eval_ms"),
                prompt_eval_ms=result["_ollama_timing"].get("load_ms"),
                duration_ms=duration_ms,
            )
        return result


class FakeLLMClient:
    """Returns a pre-configured JSON response for tests — no Ollama required."""

    def __init__(self, response_json: str) -> None:
        self._response_json = response_json
        self.calls: list[dict] = []

    async def chat(
        self,
        model: str,
        messages: list[dict],
        options: dict,
        format: dict,
        think: Union[
            bool, Literal["minimal", "none", "low", "medium", "high"], None
        ] = None,
    ) -> dict:
        self.calls.append({"model": model, "messages": messages, "think": think})
        return {"message": {"content": self._response_json}}

    async def chat_with_tools(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict],
        options: dict | None = None,
        think: Union[
            bool, Literal["minimal", "none", "low", "medium", "high"], None
        ] = None,
        keep_alive: int | str | None = None,
    ) -> dict:
        self.calls.append({"model": model, "messages": messages, "think": think})
        return {"role": "assistant", "content": ""}


class FakeToolCallingLLMClient:
    """Simulates tool-call sequences for AgentLoop tests — no Ollama required.

    call_sequence: list of response dicts. Each dict is either:
    - {"tool_calls": [{"function": {"name": "...", "arguments": {...}}}]}
      The loop will execute those tools and continue.
    - {"content": "some text"}
      The loop treats this as a natural termination (no tool calls).
    When the sequence is exhausted, returns an empty-content message.
    """

    def __init__(self, call_sequence: list[dict]) -> None:
        self._sequence = call_sequence
        self._index = 0
        self.calls: list[dict] = []

    async def chat(
        self,
        model: str,
        messages: list[dict],
        options: dict,
        format: dict,
        think: Union[
            bool, Literal["minimal", "none", "low", "medium", "high"], None
        ] = None,
    ) -> dict:
        self.calls.append({"model": model, "messages": messages, "think": think})
        return {"message": {"content": "{}"}}

    async def chat_with_tools(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict],
        options: dict | None = None,
        think: Union[
            bool, Literal["minimal", "none", "low", "medium", "high"], None
        ] = None,
        keep_alive: int | str | None = None,
    ) -> dict:
        self.calls.append(
            {"model": model, "messages": messages, "think": think, "options": options}
        )
        if self._index >= len(self._sequence):
            return {"role": "assistant", "content": ""}
        resp = dict(self._sequence[self._index])
        self._index += 1
        return {"role": "assistant", **resp}
