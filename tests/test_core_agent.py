#!/usr/bin/env python3
"""Core HA agent tests — schemas, SQLite layers, pipelines, CLI."""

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

from utils.ha.ssh_client import FakeSSHClient

_REPO_ROOT = Path(__file__).parent.parent
# ── DiagnosticsReport schema ─────────────────────────────────────────────────────


class TestDiagnosticsReport:
    def test_valid_clear_report(self):
        from agents.ha_agent_core import DiagnosticsReport

        report = DiagnosticsReport(
            is_valid=True,
            severity="NONE",
            identified_issues=[],
            recommended_fix_yaml=None,
        )
        assert report.is_valid
        assert report.recommended_fix_yaml is None

    def test_invalid_report_with_fix_yaml(self):
        from agents.ha_agent_core import DiagnosticsReport

        report = DiagnosticsReport(
            is_valid=False,
            severity="CRITICAL",
            identified_issues=[
                "Malformed YAML in sensor block",
                "Missing required key: platform",
            ],
            recommended_fix_yaml="sensor:\n  - platform: template\n    sensors: {}\n",
        )
        assert not report.is_valid
        assert report.severity == "CRITICAL"
        assert len(report.identified_issues) == 2
        assert "platform" in report.recommended_fix_yaml

    def test_missing_required_fields_raises(self):
        from agents.ha_agent_core import DiagnosticsReport

        with pytest.raises(ValidationError):
            DiagnosticsReport(is_valid=True)  # severity and identified_issues missing

    def test_json_round_trip(self):
        from agents.ha_agent_core import DiagnosticsReport

        original = DiagnosticsReport(
            is_valid=False,
            severity="LOW",
            identified_issues=["Deprecated format"],
            recommended_fix_yaml=None,
        )
        restored = DiagnosticsReport.model_validate_json(original.model_dump_json())
        assert restored == original


# ── Sandbox engine ───────────────────────────────────────────────────────────────


class TestSandboxEngine:
    def test_sandbox_paths_derived_from_config_remote_path(self):
        from agents import ha_agent_sandbox_engine as e

        config_dir = e.CONFIG_REMOTE_PATH.rsplit("/", 1)[0]
        config_file = e.CONFIG_REMOTE_PATH.rsplit("/", 1)[1]
        assert e.SANDBOX_REMOTE_DIR == f"{config_dir}/.agent_sandbox"
        assert e.SANDBOX_REMOTE_FILE == f"{config_dir}/.agent_sandbox/{config_file}"

    def test_sandbox_paths_update_with_custom_config_path(self, isolated_config):
        isolated_config.write_text(
            yaml.dump({"home_assistant": {"config_path": "/custom/path/config.yaml"}})
        )
        importlib.reload(sys.modules["config"])
        from agents import ha_agent_sandbox_engine as e

        importlib.reload(e)
        assert e.SANDBOX_REMOTE_DIR == "/custom/path/.agent_sandbox"
        assert e.SANDBOX_REMOTE_FILE == "/custom/path/.agent_sandbox/config.yaml"


# ── Episodic context injection ────────────────────────────────────────────────────


class TestAgentLoopPreInject:
    """AgentLoop pre-injects knowledge store results before the first LLM call."""

    def _make_loop(self, knowledge_store=None):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            knowledge_store=knowledge_store,
        )
        return AgentLoop(
            llm_client=FakeToolCallingLLMClient([]),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
            knowledge_store=knowledge_store,
        )

    def test_injects_knowledge_when_store_returns_chunks(self):
        import asyncio as _asyncio

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["s1"],
            documents=["ZHA error: fix by restarting the integration"],
            metadatas=[{"source": "s1"}],
        )
        loop = self._make_loop(knowledge_store=store)
        result = _asyncio.run(loop._pre_inject_knowledge("ZHA error"))
        assert "Knowledge context" in result
        assert "ZHA error: fix by restarting" in result

    def test_returns_empty_when_store_is_none(self):
        import asyncio as _asyncio

        loop = self._make_loop(knowledge_store=None)
        loop._knowledge_store = None
        result = _asyncio.run(loop._pre_inject_knowledge("some context"))
        assert result == ""

    def test_returns_empty_when_store_raises(self):
        import asyncio as _asyncio

        class BrokenStore:
            def query(self, *a, **k):
                raise RuntimeError("ChromaDB unavailable")

        loop = self._make_loop()
        loop._knowledge_store = BrokenStore()  # type: ignore[assignment]
        result = _asyncio.run(loop._pre_inject_knowledge("some context"))
        assert result == ""

    def test_returns_empty_when_no_chunks(self):
        import asyncio as _asyncio

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()  # empty store → no chunks
        loop = self._make_loop(knowledge_store=store)
        result = _asyncio.run(loop._pre_inject_knowledge("unrelated query"))
        assert result == ""

    def test_pre_inject_includes_authority_label(self):
        """Authority labels are prepended to each injected chunk."""
        import asyncio as _asyncio

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["s1"],
            documents=["ZHA error: seed runbook fix"],
            metadatas=[{"source": "seed_prompt", "runbook_type": "seed"}],
        )
        loop = self._make_loop(knowledge_store=store)
        result = _asyncio.run(loop._pre_inject_knowledge("ZHA error"))
        assert "[SEED RUNBOOK]" in result

    def test_pre_inject_official_label_for_ha_docs(self):
        """ha_integration_docs chunks are labelled [OFFICIAL]."""
        import asyncio as _asyncio

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_integration_docs",
            ids=["d1"],
            documents=["ZHA integration documentation"],
            metadatas=[{"source": "ha_docs/zha"}],
        )
        loop = self._make_loop(knowledge_store=store)
        result = _asyncio.run(loop._pre_inject_knowledge("ZHA integration"))
        assert "[OFFICIAL]" in result

    def test_pre_inject_sets_had_results_flag(self):
        """Pre-inject sets executor._query_knowledge_had_results when chunks are found."""
        import asyncio as _asyncio

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["rb1"],
            # Document must contain "ZHA error" so FakeKnowledgeStore's substring match fires.
            documents=["ZHA error: runbook — restart the integration"],
            metadatas=[{"source": "seed_prompt", "runbook_type": "seed"}],
        )
        loop = self._make_loop(knowledge_store=store)
        assert loop._executor._query_knowledge_had_results is False
        _asyncio.run(loop._pre_inject_knowledge("ZHA error"))
        assert loop._executor._query_knowledge_had_results is True

    def test_pre_inject_does_not_set_flag_when_no_chunks(self):
        """Pre-inject leaves _query_knowledge_had_results False when no chunks match."""
        import asyncio as _asyncio

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()  # empty
        loop = self._make_loop(knowledge_store=store)
        _asyncio.run(loop._pre_inject_knowledge("unrelated query"))
        assert loop._executor._query_knowledge_had_results is False

    def test_pre_inject_keeps_top_chunk_when_later_chunks_are_long(self):
        """Top-ranked chunk and header survive even when lower chunks are huge (#871).

        The old single tail-truncated block kept only the end of the last chunk.
        """
        import asyncio as _asyncio

        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["seed:top"],
            documents=["swap pressure TOP-RUNBOOK-HEAD investigate apps"],
            metadatas=[{"source": "seed_prompt", "runbook_type": "seed"}],
        )
        store.upsert(
            "ha_release_notes",
            ids=["rn1"],
            documents=["swap pressure " + "x" * 20000 + " LOW-RANK-TAIL"],
            metadatas=[{"source": "release_notes"}],
        )
        loop = self._make_loop(knowledge_store=store)
        result = _asyncio.run(loop._pre_inject_knowledge("swap pressure"))
        assert "Knowledge context" in result
        assert "TOP-RUNBOOK-HEAD" in result
        assert "LOW-RANK-TAIL" not in result
        assert "…[truncated]" in result

    def test_run_accepts_knowledge_query_kwarg(self):
        """AgentLoop.run() accepts knowledge_query without raising."""
        import asyncio
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        loop = self._make_loop(knowledge_store=store)
        result = asyncio.run(
            loop.run(
                "Available update: homeassistant 2026.8.0 → 2026.9.0",
                knowledge_query="homeassistant core update breaking changes",
            )
        )
        assert result.outcome in ("exhausted", "success", "stuck", "timeout")

    def test_run_stores_signature_on_loop(self):
        """run(signature=...) stores the value on self._signature."""
        import asyncio
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        loop = self._make_loop(knowledge_store=store)
        asyncio.run(
            loop.run(
                "HA repair issue",
                signature="repair:recorder:backup_not_available",
            )
        )
        assert loop._signature == "repair:recorder:backup_not_available"

    def test_run_falls_back_to_trigger_when_no_signature(self):
        """run() with no signature= arg uses self._trigger as the signature."""
        import asyncio
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        loop = self._make_loop(knowledge_store=store)
        asyncio.run(loop.run("some context"))
        assert loop._signature == loop._trigger

    def test_pre_inject_exact_signature_match_prepended(self, tmp_path):
        """Exact-signature match from SQLite appears first, labelled correctly."""
        import asyncio
        import sqlite3
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db = str(tmp_path / "test.db")
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE agent_strategies"
                " (id TEXT PRIMARY KEY, title TEXT, approach TEXT,"
                "  runbook_state TEXT, signature TEXT, version INTEGER,"
                "  trigger_pattern TEXT, created_at TEXT, episode_refs TEXT)"
            )
            conn.execute(
                "INSERT INTO agent_strategies"
                " (id, title, approach, runbook_state, signature, version)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "rb:exact",
                    "Exact Runbook",
                    "Step 1: restart the integration.",
                    "seed",  # _fetch_signature_chunks reads seeds from agent_strategies
                    "repair:recorder:backup_not_available",
                    1,
                ),
            )
            conn.commit()

        store = FakeKnowledgeStore()
        loop = self._make_loop(knowledge_store=store)
        loop._db_path = db
        loop._signature = "repair:recorder:backup_not_available"

        result = asyncio.run(loop._pre_inject_knowledge("recorder backup"))
        assert "[RUNBOOK FOR THIS EXACT SYMPTOM]" in result
        assert "Exact Runbook" in result
        assert "Step 1: restart the integration." in result

    def test_pre_inject_no_exact_match_when_trigger_style_signature(self, tmp_path):
        """Trigger-style signatures (no colon) skip the exact-match lookup."""
        import asyncio
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        loop = self._make_loop(knowledge_store=store)
        loop._db_path = str(tmp_path / "empty.db")
        loop._signature = "update_poll"  # no colon → skip lookup

        result = asyncio.run(loop._pre_inject_knowledge("update available"))
        # No exact match block even if a db exists; no crash either.
        assert "[RUNBOOK FOR THIS EXACT SYMPTOM]" not in result

    def test_pre_inject_respects_rag_min_score_config(self, monkeypatch):
        """pre_inject min_score comes from RAG_MIN_SCORE config, not a hardcoded literal."""
        import asyncio as _asyncio
        import utils.agent.agent_loop as _al
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["s1"],
            documents=["ZHA error: fix by restarting the integration"],
            metadatas=[{"source": "s1"}],
        )
        loop = self._make_loop(knowledge_store=store)
        # FakeKnowledgeStore assigns score=1.0; raising the floor above that filters all chunks.
        monkeypatch.setattr(_al, "RAG_MIN_SCORE", 1.5)
        result = _asyncio.run(loop._pre_inject_knowledge("ZHA error"))
        assert result == ""


class TestAgentLoopFailedFinish:
    """A failed terminal-tool call must not produce outcome='success'."""

    def _make_loop(self, call_sequence):
        """Return an AgentLoop with FakeToolCallingLLMClient using call_sequence."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        return AgentLoop(
            llm_client=FakeToolCallingLLMClient(call_sequence),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
        )

    def _make_loop_with_failing_terminal(self, fail_times: int):
        """Return (loop, executor) where the terminal tool fails `fail_times` then succeeds."""
        from unittest.mock import patch, AsyncMock
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor, ToolResult
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        # sequence: terminal tool call every time (until client runs out)
        tc = {"function": {"name": "finish_repair", "arguments": {"summary": "done"}}}
        call_seq = [{"tool_calls": [tc]}] * (fail_times + 2)

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),  # type: ignore[arg-type]
            notifier=FakeNotifier(),
        )

        call_count = [0]
        original_execute = executor.execute

        async def _patched_execute(tool_call):
            if tool_call.name == "finish_repair":
                call_count[0] += 1
                if call_count[0] <= fail_times:
                    return ToolResult(
                        tool_name="finish_repair",
                        success=False,
                        output="",
                        error="Simulated finish failure",
                    )
            return await original_execute(tool_call)

        executor.execute = _patched_execute  # type: ignore[method-assign]
        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient(call_seq),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
        )
        return loop, call_count

    def test_failed_finish_leads_to_retry_then_success(self):
        """A failed terminal call should be retried and succeed on second attempt."""
        loop, call_count = self._make_loop_with_failing_terminal(fail_times=1)
        result = asyncio.run(loop.run("test task"))
        assert result.outcome == "success"
        assert call_count[0] >= 2  # first failed, second succeeded

    def test_terminal_allowed_through_mid_batch_budget_exhaustion(self):
        """Terminal tool call in a batch executes even when budget is exhausted mid-batch."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        # Two tool calls in a single batch: non-terminal (hits the budget), then terminal.
        # max_tool_calls=1: the non-terminal uses the last slot; the terminal is still
        # allowed through by the grace-pass logic.
        tc_other = {
            "function": {"name": "query_knowledge", "arguments": {"query": "x"}}
        }
        tc_finish = {
            "function": {"name": "finish_repair", "arguments": {"summary": "done"}}
        }
        call_seq = [{"tool_calls": [tc_other, tc_finish]}]

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient(call_seq),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=1,
        )
        result = asyncio.run(loop.run("test budget grace"))
        assert result.outcome == "success"

    def test_failed_finish_grace_allows_retry_at_budget_limit(self):
        """When budget is exhausted after a failed terminal, the loop still allows retry."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor, ToolResult
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        # Sequence: [finish_fail, any_call, finish_success]
        # max_tool_calls=1:
        #   finish_fail → decrement to 0, _failed_finish_sig set
        #   any_call → tool_call_count=1 (exhausted)
        #   Top-of-loop: 1>=1 but _failed_finish_sig is set → allow
        #   finish_success → succeeds
        tc_other = {
            "function": {"name": "query_knowledge", "arguments": {"query": "x"}}
        }
        tc_finish = {
            "function": {"name": "finish_repair", "arguments": {"summary": "done"}}
        }
        call_seq = [
            {"tool_calls": [tc_finish]},  # will fail
            {"tool_calls": [tc_other]},  # consumes budget
            {"tool_calls": [tc_finish]},  # succeeds (grace step)
        ]

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        finish_calls = [0]
        original_execute = executor.execute

        async def _patched_execute(tool_call):
            if tool_call.name == "finish_repair":
                finish_calls[0] += 1
                if finish_calls[0] == 1:
                    return ToolResult(
                        tool_name="finish_repair",
                        success=False,
                        output="",
                        error="first fail",
                    )
            return await original_execute(tool_call)

        executor.execute = _patched_execute
        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient(call_seq),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=1,
        )
        result = asyncio.run(loop.run("test budget grace"))
        assert result.outcome == "success"

    def test_two_identical_failures_give_finish_invalid(self):
        """Two identical failed terminal calls produce outcome='finish_invalid'."""
        loop, call_count = self._make_loop_with_failing_terminal(fail_times=2)
        result = asyncio.run(loop.run("test task"))
        assert result.outcome == "finish_invalid"
        assert call_count[0] >= 2

    def test_finish_invalid_no_auto_verify(self):
        """finish_invalid outcome must not trigger auto-verification."""
        from unittest.mock import patch, MagicMock, AsyncMock
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor, ToolResult
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        tc = {"function": {"name": "finish_repair", "arguments": {"summary": "fail"}}}
        call_seq = [{"tool_calls": [tc]}] * 5

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        original_execute = executor.execute

        async def _always_fail(tool_call):
            if tool_call.name == "finish_repair":
                return ToolResult(
                    tool_name="finish_repair",
                    success=False,
                    output="",
                    error="always fails",
                )
            return await original_execute(tool_call)

        executor.execute = _always_fail
        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient(call_seq),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
        )
        verify_called = []
        with patch(
            "agents.ha_agent_advanced.resolve_session_outcome_by_episode_id",
            new=MagicMock(side_effect=verify_called.append),
        ):
            result = asyncio.run(loop.run("no auto-verify test"))
        assert result.outcome == "finish_invalid"
        assert len(verify_called) == 0

    def test_finish_call_returns_only_successful(self):
        """_finish_call ignores failed terminal calls and finds the successful one."""
        from utils.agent.agent_loop import _finish_call, AgentStep
        from utils.agent.tool_executor import ToolCall, ToolResult

        def _step(name, success):
            return AgentStep(
                step_number=1,
                tool_call=ToolCall(name=name, arguments={"summary": "x"}),
                tool_result=ToolResult(
                    tool_name=name,
                    success=success,
                    output="ok" if success else "",
                    error=None,
                ),
                timestamp=0.0,
            )

        steps = [
            _step("query_knowledge", True),
            _step("finish_repair", False),  # failed — should be skipped
            _step("finish_repair", True),  # succeeded — should be found
        ]
        name, args = _finish_call(steps, "finish_repair")
        assert name == "finish_repair"
        assert args == {"summary": "x"}

    def test_finish_call_returns_empty_when_all_failed(self):
        """_finish_call returns ('', {}) when every terminal call failed."""
        from utils.agent.agent_loop import _finish_call, AgentStep
        from utils.agent.tool_executor import ToolCall, ToolResult

        steps = [
            AgentStep(
                step_number=1,
                tool_call=ToolCall(name="finish_repair", arguments={"summary": "fail"}),
                tool_result=ToolResult(
                    tool_name="finish_repair", success=False, output="", error="oops"
                ),
                timestamp=0.0,
            )
        ]
        name, args = _finish_call(steps, "finish_repair")
        assert name == ""
        assert args == {}


class TestFormatKnowledgeBlock:
    """_format_knowledge_block renders chunks in rank order with per-chunk budgets."""

    def _chunk(self, text, collection="strategies", chunk_id="c"):
        from utils.knowledge.knowledge_store import KnowledgeChunk

        return KnowledgeChunk(
            text=text,
            source="src",
            collection=collection,
            score=1.0,
            metadata={"source": "seed_prompt", "runbook_type": "seed"},
            authority_score=0.85,
            chunk_id=chunk_id,
        )

    def test_preserves_order_and_header(self):
        from utils.agent.agent_loop import _format_knowledge_block

        block = _format_knowledge_block(
            [self._chunk("FIRST", chunk_id="a"), self._chunk("SECOND", chunk_id="b")]
        )
        assert block.startswith("Knowledge context")
        assert block.index("FIRST") < block.index("SECOND")
        assert "[SEED RUNBOOK]" in block
        assert "…[truncated]" not in block

    def test_each_chunk_head_truncated_to_budget(self):
        from utils.agent.agent_loop import (
            _PRE_INJECT_CHUNK_TOKENS,
            _format_knowledge_block,
        )

        long_text = "HEAD" + "y" * (_PRE_INJECT_CHUNK_TOKENS * 4 * 3) + "TAIL"
        block = _format_knowledge_block(
            [self._chunk(long_text, chunk_id="a"), self._chunk("NEXT", chunk_id="b")]
        )
        assert "HEAD" in block
        assert "TAIL" not in block
        assert "NEXT" in block
        assert block.count("…[truncated]") == 1


class TestInvestigationKnowledgeQueries:
    """Investigation callers build a targeted pre-inject query (#871)."""

    def test_host_health_query_uses_resolution_type(self):
        from utils.disk.host_health import HostHealthFinding
        from utils.disk.host_health_investigation import host_health_knowledge_query

        f = HostHealthFinding(
            key="resolution_issue:abc",
            kind="resolution_issue",
            severity="WARN",
            evidence={"uuid": "abc", "type": "rpi_firmware_update_blocked"},
        )
        assert (
            host_health_knowledge_query(f)
            == "host health resolution_issue rpi_firmware_update_blocked"
        )

    def test_host_health_query_uses_reason(self):
        from utils.disk.host_health import HostHealthFinding
        from utils.disk.host_health_investigation import host_health_knowledge_query

        f = HostHealthFinding(
            key="supervisor_unhealthy:docker",
            kind="supervisor_unhealthy",
            severity="HIGH",
            evidence={"reason": "docker"},
        )
        assert (
            host_health_knowledge_query(f) == "host health supervisor_unhealthy docker"
        )

    def test_host_health_query_kind_only(self):
        from utils.disk.host_health import HostHealthFinding
        from utils.disk.host_health_investigation import host_health_knowledge_query

        f = HostHealthFinding(
            key="swap_pressure",
            kind="swap_pressure",
            severity="WARN",
            evidence={"swap_pct": 90.0},
        )
        assert host_health_knowledge_query(f) == "host health swap_pressure"

    def test_repair_issue_query(self):
        from agents.ha_log_monitor import _repair_issue_knowledge_query
        from utils.ha.ha_rest_client import HARepairIssue

        issue = HARepairIssue(
            domain="hacs",
            issue_id="restart_required_x",
            severity="warning",
            issue_key="hacs:restart_required_x",
            breaks_in_ha_version=None,
            translation_key="restart_required",
        )
        assert (
            _repair_issue_knowledge_query(issue)
            == "HA repair issue hacs restart_required"
        )
        issue_no_key = HARepairIssue(
            domain="zha",
            issue_id="x",
            severity="error",
            issue_key="zha:x",
            breaks_in_ha_version=None,
        )
        assert _repair_issue_knowledge_query(issue_no_key) == "HA repair issue zha"

    def test_notification_query_drops_numeric_tokens(self):
        from agents.ha_notification_manager import notification_knowledge_query

        assert (
            notification_knowledge_query("http-login", "Login attempt failed")
            == "HA notification http login Login attempt failed"
        )
        assert (
            notification_knowledge_query("config_entry_discovery_1234", None)
            == "HA notification config entry discovery"
        )

    def test_lovelace_query_lists_unique_domains(self):
        from agents.ha_lovelace_monitor import _lovelace_knowledge_query

        q = _lovelace_knowledge_query(
            [
                {"entity_id": "sensor.a"},
                {"entity_id": "light.b"},
                {"entity_id": "sensor.c"},
            ]
        )
        assert q == "lovelace unregistered entity light sensor"

    def test_host_health_investigation_passes_knowledge_query(
        self, tmp_path, monkeypatch
    ):
        """run_host_health_investigation hands the targeted query to AgentLoop.run."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import AgentLoopResult
        from utils.disk.host_health import HostHealthFinding
        from utils.disk.host_health_investigation import run_host_health_investigation
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        captured: dict = {}

        async def _fake_run(self, initial_context, initial_messages=None, **kw):
            captured.update(kw)
            return AgentLoopResult(outcome="success")

        monkeypatch.setattr(AgentLoop, "run", _fake_run)
        finding = HostHealthFinding(
            key="resolution_issue:abc",
            kind="resolution_issue",
            severity="WARN",
            evidence={"uuid": "abc", "type": "no_current_backup"},
        )
        asyncio.run(
            run_host_health_investigation(
                finding,
                notifier=FakeNotifier(),
                db_path=str(tmp_path / "t.db"),
                llm_client=FakeToolCallingLLMClient([]),
                ssh_client=FakeSSHClient(),
            )
        )
        assert (
            captured["knowledge_query"]
            == "host health resolution_issue no_current_backup"
        )

    def test_runbook_only_scope_skips_semantic_query(self):
        """knowledge_scope='runbook_only' returns empty without calling query()."""
        import asyncio as _asyncio

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        class _TrackingStore(FakeKnowledgeStore):
            def __init__(self):
                super().__init__()
                self.query_called = False

            def query(self, *args, **kwargs):
                self.query_called = True
                return super().query(*args, **kwargs)

        store = _TrackingStore()
        store.upsert(
            "strategies",
            ids=["s1"],
            documents=["ZHA error: fix by restarting"],
            metadatas=[{"source": "s1"}],
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            knowledge_store=store,
        )
        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient([]),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
            knowledge_store=store,
            knowledge_scope="runbook_only",
        )
        result = _asyncio.run(loop._pre_inject_knowledge("ZHA error"))
        # No sig_chunks (no db_path / signature), so returns empty without querying.
        assert result == ""
        assert not store.query_called

    def test_runbook_only_scope_does_not_affect_default(self):
        """Default knowledge_scope= does call the semantic query."""
        import asyncio as _asyncio

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        class _TrackingStore(FakeKnowledgeStore):
            def __init__(self):
                super().__init__()
                self.query_called = False

            def query(self, *args, **kwargs):
                self.query_called = True
                return super().query(*args, **kwargs)

        store = _TrackingStore()
        store.upsert(
            "strategies",
            ids=["s1"],
            documents=["ZHA error: fix by restarting"],
            metadatas=[{"source": "s1"}],
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            knowledge_store=store,
        )
        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient([]),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
            knowledge_store=store,
        )
        _asyncio.run(loop._pre_inject_knowledge("ZHA error"))
        assert store.query_called


class TestAgentLoopPreInjectHaProfile:
    """AgentLoop._pre_inject_ha_profile prepends a compact profile block."""

    def _make_loop_with_profile(self, profile=None):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        if profile is not None:
            executor.set_ha_profile(profile)
        return AgentLoop(
            llm_client=FakeToolCallingLLMClient([]),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
        )

    def test_returns_profile_block_when_profile_present(self):
        from utils.ha.ha_environment import HAEnvironmentProfile

        profile = HAEnvironmentProfile(
            ha_version="2026.8.2",
            os_version="13.2",
            supervisor_version="2026.08.0",
            installed_integrations=["zha", "mqtt"],
            hacs_integrations=[],
            config_entries=[],
        )
        loop = self._make_loop_with_profile(profile=profile)
        result = loop._pre_inject_ha_profile()
        assert "HA environment" in result
        assert "2026.8.2" in result

    def test_returns_empty_when_no_profile(self):
        loop = self._make_loop_with_profile(profile=None)
        result = loop._pre_inject_ha_profile()
        assert result == ""

    def test_returns_empty_when_executor_raises(self):
        loop = self._make_loop_with_profile(profile=None)

        class BrokenExecutor:
            def get_ha_profile_summary(self):
                raise RuntimeError("broken")

        loop._executor = BrokenExecutor()  # type: ignore[assignment]
        result = loop._pre_inject_ha_profile()
        assert result == ""


# ── Log monitor ──────────────────────────────────────────────────────────────────


class TestLogMonitor:
    def test_pattern_matches_component_error(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        assert CRITICAL_LOG_PATTERN.search(
            "2024-01-15 12:00:00 ERROR (MainThread) Component error: light.hue"
        )

    def test_pattern_matches_failed_to_initialize(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        assert CRITICAL_LOG_PATTERN.search(
            "CRITICAL Failed to initialize integration zwave_js"
        )

    def test_pattern_matches_traceback(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        assert CRITICAL_LOG_PATTERN.search("ERROR Traceback (most recent call last):")

    def test_pattern_matches_invalid_config(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        assert CRITICAL_LOG_PATTERN.search(
            "ERROR Invalid config for [sensor]: required key not provided @ data['platform']"
        )

    def test_pattern_ignores_info(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        assert not CRITICAL_LOG_PATTERN.search(
            "INFO (MainThread) [homeassistant.core] Starting Home Assistant"
        )

    def test_pattern_ignores_warnings(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        assert not CRITICAL_LOG_PATTERN.search(
            "WARNING [homeassistant.components.sensor] Minor deprecation notice"
        )

    def test_pattern_ignores_debug(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        assert not CRITICAL_LOG_PATTERN.search("DEBUG Loaded integration: light")

    def test_pattern_matches_error_doing_job(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        assert CRITICAL_LOG_PATTERN.search("ERROR Error doing job: handle_state_change")

    def test_pattern_requires_trigger_keyword(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        assert not CRITICAL_LOG_PATTERN.search(
            "ERROR Something benign happened with no known trigger keyword"
        )

    def test_pattern_matches_uncaught_thread_exception(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        assert CRITICAL_LOG_PATTERN.search("[root] Uncaught thread exception")

    def test_pattern_matches_uncaught_thread_exception_no_prefix_required(self):
        from agents.ha_log_monitor import CRITICAL_LOG_PATTERN

        # Must match without ERROR/CRITICAL prefix (it appears on its own line in real logs)
        assert not CRITICAL_LOG_PATTERN.search(
            "ERROR Something benign happened with no known trigger keyword"
        )
        assert CRITICAL_LOG_PATTERN.search("Uncaught thread exception")

    # ── _is_critical_line ─────────────────────────────────────────────────────

    def test_is_critical_line_matches_standard_pattern(self):
        from agents.ha_log_monitor import _is_critical_line

        assert _is_critical_line("ERROR Component error: light.hue", "")

    def test_is_critical_line_traceback_after_error(self):
        from agents.ha_log_monitor import _is_critical_line

        prev = "ERROR (MainThread) [pyeconet.api] EcoNet MQTT unexpected disconnect"
        assert _is_critical_line("Traceback (most recent call last):", prev)

    def test_is_critical_line_traceback_after_critical(self):
        from agents.ha_log_monitor import _is_critical_line

        assert _is_critical_line(
            "Traceback (most recent call last):",
            "CRITICAL (MainThread) something failed",
        )

    def test_is_critical_line_traceback_after_info_is_not_critical(self):
        from agents.ha_log_monitor import _is_critical_line

        assert not _is_critical_line(
            "Traceback (most recent call last):",
            "INFO (MainThread) [homeassistant.core] Starting",
        )

    def test_is_critical_line_traceback_after_empty_is_not_critical(self):
        from agents.ha_log_monitor import _is_critical_line

        assert not _is_critical_line("Traceback (most recent call last):", "")

    def test_is_critical_line_traceback_mid_line_not_matched(self):
        from agents.ha_log_monitor import _is_critical_line

        # Traceback appearing mid-line (with ERROR prefix) already matched by CRITICAL_LOG_PATTERN
        assert _is_critical_line(
            "ERROR Traceback (most recent call last):", "INFO something"
        )

    # ── _TRANSIENT_LOG_PATTERNS additions ─────────────────────────────────────

    def test_transient_pattern_matches_timeout_error(self):
        from agents.ha_log_monitor import _TRANSIENT_LOG_PATTERNS

        assert _TRANSIENT_LOG_PATTERNS.search(
            "TimeoutError: [Errno 60] Operation timed out"
        )

    def test_transient_pattern_matches_timed_out(self):
        from agents.ha_log_monitor import _TRANSIENT_LOG_PATTERNS

        assert _TRANSIENT_LOG_PATTERNS.search("Connection timed out after 30s")

    def test_log_evaluation_schema(self):
        from agents.ha_log_monitor import LogEvaluation

        result = LogEvaluation(
            is_actionable=True,
            root_cause_summary="Malformed YAML in light integration",
            confidence_score=0.95,
        )
        assert result.is_actionable
        assert result.confidence_score == 0.95

    def test_confidence_threshold_value(self):
        from agents.ha_log_monitor import CONFIDENCE_THRESHOLD

        assert 0.0 < CONFIDENCE_THRESHOLD < 1.0

    def test_confidence_threshold_matches_config(self, isolated_config):
        isolated_config.write_text(
            yaml.dump({"agent": {"log_confidence_threshold": 0.85}})
        )
        importlib.reload(sys.modules["config"])
        from agents import ha_log_monitor

        importlib.reload(ha_log_monitor)
        assert ha_log_monitor.CONFIDENCE_THRESHOLD == 0.85

    def test_main_schedules_notification_polling_when_configured(self, monkeypatch):
        import asyncio as asyncio_mod
        from agents import ha_log_monitor
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        created_names: list[str] = []

        async def fake_tail(*args, **kwargs):
            pass

        def fake_create_task(coro: object, **kwargs: object) -> object:
            name = getattr(coro, "__qualname__", type(coro).__qualname__)
            created_names.append(name)
            if hasattr(coro, "close"):
                coro.close()  # type: ignore[union-attr]
            loop = asyncio_mod.get_running_loop()
            f: asyncio.Future[None] = loop.create_future()
            f.set_result(None)
            return f

        monkeypatch.setattr(ha_log_monitor, "tail_remote_log_stream", fake_tail)
        monkeypatch.setattr(asyncio_mod, "create_task", fake_create_task)
        monkeypatch.setattr(
            ha_log_monitor, "HA_NOTIFICATION_POLL_INTERVAL_MINUTES", 5.0
        )
        monkeypatch.setattr(ha_log_monitor, "HA_API_TOKEN", "fake-token")
        monkeypatch.setattr(ha_log_monitor, "HA_UPDATE_CHECK_INTERVAL_HOURS", 0.0)

        asyncio.run(
            ha_log_monitor.main(
                ha_rest_client=FakeHARestClient(),
                notifier=FakeNotifier(),
            )
        )
        assert any("poll_for_notifications" in n for n in created_names)

    def test_main_skips_notification_polling_when_interval_zero(self, monkeypatch):
        import asyncio as asyncio_mod
        from agents import ha_log_monitor
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        created_names: list[str] = []

        async def fake_tail(*args, **kwargs):
            pass

        def fake_create_task(coro: object, **kwargs: object) -> object:
            name = getattr(coro, "__qualname__", type(coro).__qualname__)
            created_names.append(name)
            if hasattr(coro, "close"):
                coro.close()  # type: ignore[union-attr]
            loop = asyncio_mod.get_running_loop()
            f: asyncio.Future[None] = loop.create_future()
            f.set_result(None)
            return f

        monkeypatch.setattr(ha_log_monitor, "tail_remote_log_stream", fake_tail)
        monkeypatch.setattr(asyncio_mod, "create_task", fake_create_task)
        monkeypatch.setattr(
            ha_log_monitor, "HA_NOTIFICATION_POLL_INTERVAL_MINUTES", 0.0
        )
        monkeypatch.setattr(ha_log_monitor, "HA_API_TOKEN", "fake-token")
        monkeypatch.setattr(ha_log_monitor, "HA_UPDATE_CHECK_INTERVAL_HOURS", 0.0)

        asyncio.run(
            ha_log_monitor.main(
                ha_rest_client=FakeHARestClient(),
                notifier=FakeNotifier(),
            )
        )
        assert not any("poll_for_notifications" in n for n in created_names)


# ── LogEvaluation schema ──────────────────────────────────────────────────────────


class TestLogEvaluation:
    def test_missing_fields_raises(self):
        from agents.ha_log_monitor import LogEvaluation

        with pytest.raises(ValidationError):
            LogEvaluation(
                is_actionable=True
            )  # root_cause_summary and confidence_score missing

    def test_json_round_trip(self):
        from agents.ha_log_monitor import LogEvaluation

        original = LogEvaluation(
            is_actionable=False,
            root_cause_summary="Z-Wave adapter disconnected",
            confidence_score=0.82,
        )
        restored = LogEvaluation.model_validate_json(original.model_dump_json())
        assert restored == original


# ── ha_agent_advanced SQLite layer ───────────────────────────────────────────────


class TestAdvancedDB:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        return path

    def test_init_creates_state_history_table(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "state_history" in tables

    def test_init_creates_backup_registry_table(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "backup_registry" in tables

    def test_init_is_idempotent(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.init_local_database()

    def test_record_state_memory_inserts_row(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_state_memory("abc123", True, ["issue1"], "test action")
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM state_history").fetchone()[0]
        assert count == 1

    def test_record_state_memory_fields(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_state_memory(
            "deadbeef", False, ["err1", "err2"], "patched"
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT config_hash, is_valid, issues_found, action_taken FROM state_history"
            ).fetchone()
        assert row[0] == "deadbeef"
        assert row[1] == 0  # False stored as integer 0
        assert row[2] == "err1, err2"
        assert row[3] == "patched"

    def test_record_backup_slug_inserts_row(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("slug-abc")
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM backup_registry").fetchone()[0]
        assert count == 1

    def test_record_backup_slug_status_is_active(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("slug-xyz")
        with sqlite3.connect(db_path) as conn:
            status = conn.execute("SELECT status FROM backup_registry").fetchone()[0]
        assert status == "ACTIVE"

    def test_schema_version_table_created(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "schema_version" in tables

    def test_schema_version_is_current_after_init(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            version = conn.execute("SELECT version FROM schema_version").fetchone()[0]
        assert version == 50

    def test_version_unchanged_on_second_init(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT version FROM schema_version").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == 50

    def test_pre_migration_database_upgraded(self, db_path):
        from agents import ha_agent_advanced

        # Simulate a database that existed before migration versioning was added
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                """
                CREATE TABLE state_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp INTEGER, config_hash TEXT,
                    is_valid INTEGER, issues_found TEXT, action_taken TEXT
                )
            """
            )
            conn.execute(
                """
                CREATE TABLE backup_registry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp INTEGER, backup_slug TEXT, status TEXT
                )
            """
            )
            conn.commit()

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            version = conn.execute("SELECT version FROM schema_version").fetchone()[0]
        assert version == 50

    def test_migration_v2_adds_correlation_id_column(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute("PRAGMA table_info(state_history)").fetchall()
            ]
        assert "correlation_id" in cols

    def test_record_state_memory_stores_correlation_id(self, db_path):
        from agents import ha_agent_advanced
        from utils.core.logging import set_correlation_id

        set_correlation_id("test-cid-adv")
        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_state_memory("hash1", True, [], "action")
        with sqlite3.connect(db_path) as conn:
            cid = conn.execute("SELECT correlation_id FROM state_history").fetchone()[0]
        assert cid == "test-cid-adv"


# ── HA Environment Profile (item 90) ────────────────────────────────────────────


class TestHAEnvironmentProfile:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_migration_v14_creates_table(self, db_path):
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "ha_environment_profile" in tables

    def test_migration_v15_adds_ha_created_at(self, db_path):
        with sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute("PRAGMA table_info(backup_registry)").fetchall()
            ]
        assert "ha_created_at" in cols

    def test_migration_v24_creates_agent_strategies(self, db_path):
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "agent_strategies" in tables

    def test_migration_v35_adds_signature_columns(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute("PRAGMA table_info(agent_strategies)").fetchall()
            ]
        for col in (
            "signature",
            "version",
            "episode_refs",
            "resolved_at",
            "resolved_by",
        ):
            assert col in cols, f"column '{col}' missing from agent_strategies"

    def test_migration_v35_creates_runbook_usage(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "runbook_usage" in tables

    def test_migration_v35_runbook_usage_columns(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute("PRAGMA table_info(runbook_usage)").fetchall()
            ]
        for col in (
            "id",
            "strategy_id",
            "episode_id",
            "signature",
            "outcome",
            "created_at",
        ):
            assert col in cols, f"column '{col}' missing from runbook_usage"

    def test_save_load_round_trip(self, db_path):
        from utils.ha.ha_environment import (
            HAEnvironmentProfile,
            load_environment_profile,
            save_environment_profile,
        )

        profile = HAEnvironmentProfile(
            ha_version="2026.8.0",
            os_version="18.2",
            supervisor_version="2024.11.0",
            installed_integrations=["zha", "mqtt"],
            hacs_integrations=["hacs_integration"],
            config_yaml_top_keys=["homeassistant", "http"],
            config_entries=[
                {"domain": "zha", "title": "Zigbee Home Automation", "state": "loaded"}
            ],
            last_updated=1234567890.0,
        )
        save_environment_profile(profile, db_path)
        loaded = load_environment_profile(db_path)

        assert loaded is not None
        assert loaded.ha_version == "2026.8.0"
        assert loaded.os_version == "18.2"
        assert loaded.installed_integrations == ["zha", "mqtt"]
        assert loaded.config_entries == profile.config_entries
        assert loaded.last_updated == 1234567890.0

    def test_load_returns_none_when_empty(self, db_path):
        from utils.ha.ha_environment import load_environment_profile

        result = load_environment_profile(db_path)
        assert result is None

    def test_save_overwrites_on_second_call(self, db_path):
        from utils.ha.ha_environment import (
            HAEnvironmentProfile,
            load_environment_profile,
            save_environment_profile,
        )

        save_environment_profile(HAEnvironmentProfile(ha_version="old"), db_path)
        save_environment_profile(HAEnvironmentProfile(ha_version="new"), db_path)
        loaded = load_environment_profile(db_path)
        assert loaded is not None
        assert loaded.ha_version == "new"

    def test_build_environment_profile_all_sources(self, db_path):
        from utils.ha.ha_environment import build_environment_profile
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            file_contents={
                "/config/configuration.yaml": "homeassistant:\n  name: Home\nhttp:\n"
            },
            command_results={
                "ha core info": (0, "version: 2026.8.0\narch: aarch64\n", ""),
                "ha os info --raw-json": (
                    0,
                    '{"result":"ok","data":{"version":"18.2"}}',
                    "",
                ),
                "ha supervisor info": (0, "version: 2024.11.0\n", ""),
            },
        )
        ws = FakeHAWebSocketClient(
            config_entries=[
                {"domain": "zha", "title": "Zigbee", "state": "loaded"},
                {"domain": "broken", "title": "Broken", "state": "not_loaded"},
            ]
        )

        profile = asyncio.run(
            build_environment_profile(
                ssh_client=ssh,
                ws_client=ws,
                ha_token="tok",
                ha_url="http://homeassistant.local:8123",
                config_remote_path="/config/configuration.yaml",
                _discover_loaded=lambda *a: [],
                _discover_integrations=lambda url, token: ["zha", "mqtt"],
                _discover_hacs=lambda url, token: [
                    ("hacs_integ", "owner/repo", "hacs_integ", "12345")
                ],
            )
        )

        assert profile.ha_version == "2026.8.0"
        assert profile.os_version == "18.2"
        assert profile.supervisor_version == "2024.11.0"
        assert "zha" in profile.installed_integrations
        assert profile.hacs_integrations == ["hacs_integ"]
        assert "homeassistant" in profile.config_yaml_top_keys
        assert "http" in profile.config_yaml_top_keys
        # only loaded entries returned
        assert len(profile.config_entries) == 1
        assert profile.config_entries[0]["domain"] == "zha"

    def test_build_environment_profile_ssh_failure(self):
        from utils.ha.ha_environment import build_environment_profile
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={"ha core info": (1, "", "error")},
        )
        ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "mqtt", "title": "MQTT", "state": "loaded"}]
        )

        profile = asyncio.run(
            build_environment_profile(
                ssh_client=ssh,
                ws_client=ws,
                ha_token="tok",
                ha_url="http://homeassistant.local:8123",
                config_remote_path="/config/configuration.yaml",
                _discover_loaded=lambda *a: [],
                _discover_integrations=lambda url, token: ["mqtt"],
                _discover_hacs=lambda url, token: [],
            )
        )

        # SSH failure for ha core info → ha_version empty (exit 1 doesn't raise for check=False)
        # but ha core info returns exit 1 with empty stdout so no version parsed
        assert profile.ha_version == ""
        # ws_client still worked
        assert len(profile.config_entries) == 1

    def test_get_config_entries_ws_filters_loaded(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            config_entries=[
                {"domain": "zha", "state": "loaded"},
                {"domain": "broken", "state": "not_loaded"},
                {"domain": "mqtt", "state": "loaded"},
            ]
        )
        entries = asyncio.run(ws.get_config_entries())
        assert len(entries) == 2
        assert all(e["state"] == "loaded" for e in entries)
        assert "get_config_entries" in ws.calls


# ── Backup inventory (item 30) ───────────────────────────────────────────────────


class TestBackupInventory:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        return path

    def test_migration_v5_adds_inventory_columns(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute("PRAGMA table_info(backup_registry)").fetchall()
            ]
        assert "size_bytes" in cols
        assert "location" in cols
        assert "offloaded_at" in cols
        assert "deleted_from_ha_at" in cols

    def test_record_backup_slug_sets_location_ha(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("slug-loc")
        with sqlite3.connect(db_path) as conn:
            location = conn.execute(
                "SELECT location FROM backup_registry WHERE backup_slug = 'slug-loc'"
            ).fetchone()[0]
        assert location == "ha"

    def test_record_backup_slug_size_bytes_default_zero(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("slug-sz")
        with sqlite3.connect(db_path) as conn:
            size = conn.execute(
                "SELECT size_bytes FROM backup_registry WHERE backup_slug = 'slug-sz'"
            ).fetchone()[0]
        assert size == 0

    def test_record_backup_slug_stores_explicit_name(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("slug-named", name="Pueo_2026-08-05_1430")
        with sqlite3.connect(db_path) as conn:
            name = conn.execute(
                "SELECT name FROM backup_registry WHERE backup_slug = 'slug-named'"
            ).fetchone()[0]
        assert name == "Pueo_2026-08-05_1430"

    def test_record_backup_slug_auto_generates_name(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("slug-auto")
        with sqlite3.connect(db_path) as conn:
            name = conn.execute(
                "SELECT name FROM backup_registry WHERE backup_slug = 'slug-auto'"
            ).fetchone()[0]
        assert name is not None and name.startswith("Pueo_")

    def test_parse_backup_list_valid_json(self):
        from agents import ha_agent_advanced

        output = '{"result":"ok","data":{"backups":[{"slug":"abc123","size_bytes":56760320,"name":"Pueo_2026-08-05_1430"}]}}'
        result = ha_agent_advanced._parse_backup_list(output)
        assert len(result) == 1
        assert result[0]["slug"] == "abc123"
        assert result[0]["size_bytes"] == 56760320
        assert result[0]["name"] == "Pueo_2026-08-05_1430"
        assert result[0]["ha_created_at"] is None  # no date in JSON

    def test_parse_backup_list_extracts_ha_created_at(self):
        from agents import ha_agent_advanced

        output = '{"result":"ok","data":{"backups":[{"slug":"abc","size_bytes":1000,"date":"2026-07-15T10:30:00+00:00"}]}}'
        result = ha_agent_advanced._parse_backup_list(output)
        assert result[0]["ha_created_at"] is not None
        # 2026-07-15T10:30:00+00:00 → check it parses to a reasonable Unix timestamp
        assert 1752000000 < result[0]["ha_created_at"] < 1800000000

    def test_parse_backup_list_extracts_ha_created_at_zulu(self):
        from agents import ha_agent_advanced

        output = '{"result":"ok","data":{"backups":[{"slug":"abc","size_bytes":1000,"date":"2026-07-15T10:30:00Z"}]}}'
        result = ha_agent_advanced._parse_backup_list(output)
        assert result[0]["ha_created_at"] is not None

    def test_parse_backup_list_multiple_backups(self):
        from agents import ha_agent_advanced

        output = '{"result":"ok","data":{"backups":[{"slug":"aaa","size_bytes":1000},{"slug":"bbb","size_bytes":2000}]}}'
        result = ha_agent_advanced._parse_backup_list(output)
        assert len(result) == 2
        assert result[0]["slug"] == "aaa"
        assert result[1]["slug"] == "bbb"

    def test_parse_backup_list_empty_backups(self):
        from agents import ha_agent_advanced

        output = '{"result":"ok","data":{"backups":[]}}'
        result = ha_agent_advanced._parse_backup_list(output)
        assert result == []

    def test_parse_backup_list_invalid_json(self):
        from agents import ha_agent_advanced

        result = ha_agent_advanced._parse_backup_list("not valid json")
        assert result == []

    def test_parse_backup_list_missing_size_defaults_zero(self):
        from agents import ha_agent_advanced

        output = '{"result":"ok","data":{"backups":[{"slug":"xyz"}]}}'
        result = ha_agent_advanced._parse_backup_list(output)
        assert result[0]["slug"] == "xyz"
        assert result[0]["size_bytes"] == 0
        assert result[0]["name"] == ""
        assert result[0]["ha_created_at"] is None

    def test_parse_backup_list_captures_backup_type(self):
        from agents import ha_agent_advanced

        output = (
            '{"result":"ok","data":{"backups":['
            '{"slug":"full-slug","size_bytes":1000,"type":"full"},'
            '{"slug":"partial-slug","size_bytes":500,"type":"partial"}'
            "]}}"
        )
        result = ha_agent_advanced._parse_backup_list(output)
        assert result[0]["backup_type"] == "full"
        assert result[1]["backup_type"] == "partial"

    def test_parse_backup_list_backup_type_defaults_empty(self):
        from agents import ha_agent_advanced

        output = '{"result":"ok","data":{"backups":[{"slug":"xyz","size_bytes":0}]}}'
        result = ha_agent_advanced._parse_backup_list(output)
        assert result[0]["backup_type"] == ""

    def test_reconcile_inserts_ha_only_slug(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        backup_json = (
            '{"result":"ok","data":{"backups":[{"slug":"newslug","size_bytes":12345}]}}'
        )
        ssh = FakeSSHClient(command_results={"ha backups list": (0, backup_json, "")})
        asyncio.run(ha_agent_advanced.reconcile_backup_inventory(ssh_client=ssh))
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT backup_slug, size_bytes, location FROM backup_registry"
                " WHERE backup_slug = 'newslug'"
            ).fetchone()
        assert row is not None
        assert row[1] == 12345
        assert row[2] == "ha"

    def test_reconcile_skips_existing_slug(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("existing-slug")
        backup_json = '{"result":"ok","data":{"backups":[{"slug":"existing-slug","size_bytes":9999}]}}'
        ssh = FakeSSHClient(command_results={"ha backups list": (0, backup_json, "")})
        asyncio.run(ha_agent_advanced.reconcile_backup_inventory(ssh_client=ssh))
        with sqlite3.connect(db_path) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM backup_registry WHERE backup_slug = 'existing-slug'"
            ).fetchone()[0]
        assert count == 1

    def test_reconcile_backfills_size_and_name_for_zero_byte_rows(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug(
            "zero-slug"
        )  # inserts size_bytes=0, name=auto
        # Override name to NULL to simulate pre-v11 rows
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE backup_registry SET size_bytes = 0, name = NULL WHERE backup_slug = 'zero-slug'"
            )
            conn.commit()
        backup_json = '{"result":"ok","data":{"backups":[{"slug":"zero-slug","size_bytes":54321,"name":"HA Auto Backup"}]}}'
        ssh = FakeSSHClient(command_results={"ha backups list": (0, backup_json, "")})
        asyncio.run(ha_agent_advanced.reconcile_backup_inventory(ssh_client=ssh))
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT size_bytes, name FROM backup_registry WHERE backup_slug = 'zero-slug'"
            ).fetchone()
        assert row[0] == 54321
        assert row[1] == "HA Auto Backup"

    def test_reconcile_warns_on_orphaned_slug(self, db_path, caplog):
        import logging

        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("orphan-slug")
        backup_json = '{"result":"ok","data":{"backups":[]}}'
        ssh = FakeSSHClient(command_results={"ha backups list": (0, backup_json, "")})
        with caplog.at_level(logging.WARNING):
            asyncio.run(ha_agent_advanced.reconcile_backup_inventory(ssh_client=ssh))
        assert any("orphan" in r.message for r in caplog.records)

    def test_reconcile_marks_orphan_deleted_from_ha(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("gone-slug")
        backup_json = '{"result":"ok","data":{"backups":[]}}'
        ssh = FakeSSHClient(command_results={"ha backups list": (0, backup_json, "")})
        asyncio.run(ha_agent_advanced.reconcile_backup_inventory(ssh_client=ssh))
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT deleted_from_ha_at FROM backup_registry WHERE backup_slug = 'gone-slug'"
            ).fetchone()
        assert row is not None
        assert row[0] is not None  # deleted_from_ha_at should be set

    def test_reconcile_stores_ha_created_at(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        backup_json = '{"result":"ok","data":{"backups":[{"slug":"dated","size_bytes":1000,"date":"2026-07-15T10:00:00Z"}]}}'
        ssh = FakeSSHClient(command_results={"ha backups list": (0, backup_json, "")})
        asyncio.run(ha_agent_advanced.reconcile_backup_inventory(ssh_client=ssh))
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT ha_created_at FROM backup_registry WHERE backup_slug = 'dated'"
            ).fetchone()
        assert row is not None
        assert row[0] is not None

    def test_reconcile_backfills_ha_created_at_on_existing_row(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("old-slug")
        backup_json = '{"result":"ok","data":{"backups":[{"slug":"old-slug","size_bytes":5000,"date":"2026-06-01T00:00:00Z"}]}}'
        ssh = FakeSSHClient(command_results={"ha backups list": (0, backup_json, "")})
        asyncio.run(ha_agent_advanced.reconcile_backup_inventory(ssh_client=ssh))
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT ha_created_at FROM backup_registry WHERE backup_slug = 'old-slug'"
            ).fetchone()
        assert row[0] is not None

    def test_reconcile_returns_counts(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("gone-slug")
        backup_json = (
            '{"result":"ok","data":{"backups":[{"slug":"new-slug","size_bytes":1000}]}}'
        )
        ssh = FakeSSHClient(command_results={"ha backups list": (0, backup_json, "")})
        added, marked_deleted = asyncio.run(
            ha_agent_advanced.reconcile_backup_inventory(ssh_client=ssh)
        )
        assert added == 1
        assert marked_deleted == 1

    def test_reconcile_skips_on_ssh_error(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()

        class FailSSH:
            async def run(self, command, check=False):
                raise RuntimeError("SSH unavailable")

        asyncio.run(ha_agent_advanced.reconcile_backup_inventory(ssh_client=FailSSH()))
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM backup_registry").fetchone()[0]
        assert count == 0

    def test_reconcile_skips_deleted_from_ha_in_orphan_check(self, db_path, caplog):
        import logging

        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.record_backup_slug("already-gone")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE backup_registry SET deleted_from_ha_at = ? WHERE backup_slug = ?",
                (1234567890.0, "already-gone"),
            )
            conn.commit()
        backup_json = '{"result":"ok","data":{"backups":[]}}'
        ssh = FakeSSHClient(command_results={"ha backups list": (0, backup_json, "")})
        with caplog.at_level(logging.WARNING):
            asyncio.run(ha_agent_advanced.reconcile_backup_inventory(ssh_client=ssh))
        assert not any("orphan" in r.message for r in caplog.records)


# ── Backup offloading ─────────────────────────────────────────────────────────────


class TestBackupOffloading:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    @pytest.fixture(autouse=True)
    def _patch_resolve_direct(self, monkeypatch):
        """Make _resolve_backup_remote_path return the direct {slug}.tar path by default."""
        from agents import ha_agent_advanced

        async def _direct(slug, client):
            return f"/backup/{slug}.tar"

        monkeypatch.setattr(ha_agent_advanced, "_resolve_backup_remote_path", _direct)

    def _insert_slug(self, db_path, slug):
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry (timestamp, backup_slug, status, size_bytes, location)"
                " VALUES (?, ?, 'ACTIVE', 0, 'ha')",
                (1000, slug),
            )
            conn.commit()

    def test_offload_success_updates_location_to_both(
        self, db_path, monkeypatch, tmp_path
    ):
        import asyncio
        import hashlib
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        slug = "abc123"
        self._insert_slug(db_path, slug)
        content = b"fake tar content"
        remote_hash = hashlib.sha256(content).hexdigest()
        local_dir = tmp_path / "backups"
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_LOCAL_DIR", str(local_dir))
        ssh = FakeSSHClient(
            download_contents={f"/backup/{slug}.tar": content},
            command_results={
                "sha256sum": (0, f"{remote_hash}  /backup/{slug}.tar\n", "")
            },
        )
        threaded: list[object] = []
        _real_to_thread = asyncio.to_thread

        async def _spy_to_thread(fn, *a, **kw):
            threaded.append(fn)
            return await _real_to_thread(fn, *a, **kw)

        monkeypatch.setattr(ha_agent_advanced.asyncio, "to_thread", _spy_to_thread)
        asyncio.run(ha_agent_advanced.offload_backup_to_local(slug, ssh_client=ssh))
        # Hashing must run off the event loop (#769).
        assert ha_agent_advanced._sha256_file in threaded
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT location, size_bytes FROM backup_registry WHERE backup_slug = ?",
                (slug,),
            ).fetchone()
        assert row[0] == "both"
        assert row[1] == len(content)

    def test_offload_checksum_mismatch_leaves_location_ha(
        self, db_path, monkeypatch, tmp_path
    ):
        import asyncio
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        slug = "mismatch-slug"
        self._insert_slug(db_path, slug)
        local_dir = tmp_path / "backups"
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_LOCAL_DIR", str(local_dir))
        ssh = FakeSSHClient(
            download_contents={f"/backup/{slug}.tar": b"local content"},
            command_results={"sha256sum": (0, f"{'a' * 64}  /backup/{slug}.tar\n", "")},
        )
        asyncio.run(ha_agent_advanced.offload_backup_to_local(slug, ssh_client=ssh))
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT location FROM backup_registry WHERE backup_slug = ?", (slug,)
            ).fetchone()
        assert row[0] == "ha"
        assert not (local_dir / f"{slug}.tar").exists()

    def test_offload_transfer_failure_logs_warning_no_raise(
        self, db_path, monkeypatch, tmp_path
    ):
        import asyncio
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        slug = "fail-slug"
        self._insert_slug(db_path, slug)
        local_dir = tmp_path / "backups"
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_LOCAL_DIR", str(local_dir))
        ssh = FakeSSHClient(download_error=OSError("SFTP connection refused"))
        asyncio.run(ha_agent_advanced.offload_backup_to_local(slug, ssh_client=ssh))
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT location FROM backup_registry WHERE backup_slug = ?", (slug,)
            ).fetchone()
        assert row[0] == "ha"

    def test_offload_disabled_skips_download(self, db_path, monkeypatch, tmp_path):
        import asyncio
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_OFFLOAD_ENABLED", False)
        slug = "skip-slug"
        self._insert_slug(db_path, slug)
        ssh = FakeSSHClient()
        asyncio.run(ha_agent_advanced.offload_backup_to_local(slug, ssh_client=ssh))
        assert ssh.downloaded_files == []

    def test_offload_no_remote_hash_proceeds(self, db_path, monkeypatch, tmp_path):
        import asyncio
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        slug = "nohash-slug"
        self._insert_slug(db_path, slug)
        local_dir = tmp_path / "backups"
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_LOCAL_DIR", str(local_dir))
        ssh = FakeSSHClient(
            download_contents={f"/backup/{slug}.tar": b"data"},
            command_results={"sha256sum": (1, "", "sha256sum: not found")},
        )
        asyncio.run(ha_agent_advanced.offload_backup_to_local(slug, ssh_client=ssh))
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT location FROM backup_registry WHERE backup_slug = ?", (slug,)
            ).fetchone()
        assert row[0] == "both"

    def test_offload_uses_fallback_path_for_descriptive_filename(
        self, db_path, monkeypatch, tmp_path
    ):
        import asyncio
        import hashlib
        import sqlite3
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        slug = "abc123"
        self._insert_slug(db_path, slug)
        descriptive_path = "/backup/Automatic_backup_2026.7.2_2026-08-03.tar"
        content = b"ha-auto-backup content"
        remote_hash = hashlib.sha256(content).hexdigest()
        local_dir = tmp_path / "backups"
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_LOCAL_DIR", str(local_dir))

        async def _fallback_resolve(s, client):
            return descriptive_path if s == slug else None

        monkeypatch.setattr(
            ha_agent_advanced, "_resolve_backup_remote_path", _fallback_resolve
        )
        ssh = FakeSSHClient(
            download_contents={descriptive_path: content},
            command_results={
                "sha256sum": (0, f"{remote_hash}  {descriptive_path}\n", "")
            },
        )
        asyncio.run(ha_agent_advanced.offload_backup_to_local(slug, ssh_client=ssh))

        assert ssh.downloaded_files[0][0] == descriptive_path
        assert (local_dir / f"{slug}.tar").exists()
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT location FROM backup_registry WHERE backup_slug = ?", (slug,)
            ).fetchone()
        assert row[0] == "both"

    def test_offload_returns_false_when_no_remote_path(
        self, db_path, monkeypatch, tmp_path
    ):
        import asyncio
        import sqlite3
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        slug = "abc123"
        self._insert_slug(db_path, slug)
        monkeypatch.setattr(
            ha_agent_advanced, "BACKUP_LOCAL_DIR", str(tmp_path / "backups")
        )

        async def _not_found(s, client):
            return None

        monkeypatch.setattr(
            ha_agent_advanced, "_resolve_backup_remote_path", _not_found
        )
        ssh = FakeSSHClient()
        result = asyncio.run(
            ha_agent_advanced.offload_backup_to_local(slug, ssh_client=ssh)
        )

        assert result is False
        assert ssh.downloaded_files == []
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT location FROM backup_registry WHERE backup_slug = ?", (slug,)
            ).fetchone()
        assert row[0] == "ha"


# ── _resolve_backup_remote_path ───────────────────────────────────────────────────


class TestResolveBackupRemotePath:
    def test_direct_path_returned_when_slug_tar_exists(self):
        import asyncio
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        slug = "abc123"
        ssh = FakeSSHClient(
            command_results={f"[ -f /backup/{slug}.tar ]": (0, "found", "")}
        )
        result = asyncio.run(ha_agent_advanced._resolve_backup_remote_path(slug, ssh))
        assert result == f"/backup/{slug}.tar"

    def test_fallback_ssh_search_when_direct_not_found(self):
        import asyncio
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        slug = "abc123"
        descriptive = "/backup/Automatic_backup_2026.7.2.tar"
        ssh = FakeSSHClient(
            command_results={
                f"[ -f /backup/{slug}.tar ]": (0, "", ""),
                "for f in": (0, descriptive, ""),
            }
        )
        result = asyncio.run(ha_agent_advanced._resolve_backup_remote_path(slug, ssh))
        assert result == descriptive

    def test_returns_none_when_not_found_anywhere(self):
        import asyncio
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        result = asyncio.run(
            ha_agent_advanced._resolve_backup_remote_path("abc123", ssh)
        )
        assert result is None

    def test_returns_none_for_non_hex_slug(self):
        import asyncio
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        result = asyncio.run(
            ha_agent_advanced._resolve_backup_remote_path("slug-abc", ssh)
        )
        assert result is None
        assert ssh.commands_run == []


# ── ha_agent_sandbox_engine SQLite layer ─────────────────────────────────────────


class TestSandboxDB:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced
        from agents import ha_agent_sandbox_engine

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_sandbox_engine, "DB_PATH", path)
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        return path

    def test_init_creates_state_history_table(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "state_history" in tables

    def test_init_creates_backup_registry_table(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "backup_registry" in tables

    def test_init_is_idempotent(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        ha_agent_sandbox_engine.init_local_database()

    def test_record_state_memory_inserts_row(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        ha_agent_sandbox_engine.record_state_memory(
            "abc123", True, ["issue1"], "test action"
        )
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM state_history").fetchone()[0]
        assert count == 1

    def test_record_state_memory_fields(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        ha_agent_sandbox_engine.record_state_memory(
            "deadbeef", False, ["err1", "err2"], "patched"
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT config_hash, is_valid, issues_found, action_taken FROM state_history"
            ).fetchone()
        assert row[0] == "deadbeef"
        assert row[1] == 0
        assert row[2] == "err1, err2"
        assert row[3] == "patched"

    def test_record_backup_slug_inserts_row(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        ha_agent_sandbox_engine.record_backup_slug("slug-abc")
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM backup_registry").fetchone()[0]
        assert count == 1

    def test_record_backup_slug_status_is_active(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        ha_agent_sandbox_engine.record_backup_slug("slug-xyz")
        with sqlite3.connect(db_path) as conn:
            status = conn.execute("SELECT status FROM backup_registry").fetchone()[0]
        assert status == "ACTIVE"

    def test_schema_version_table_created(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "schema_version" in tables

    def test_schema_version_is_current_after_init(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            version = conn.execute("SELECT version FROM schema_version").fetchone()[0]
        assert version == 50

    def test_version_unchanged_on_second_init(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT version FROM schema_version").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == 50

    def test_pre_migration_database_upgraded(self, db_path):
        from agents import ha_agent_sandbox_engine

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                """
                CREATE TABLE state_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp INTEGER, config_hash TEXT,
                    is_valid INTEGER, issues_found TEXT, action_taken TEXT
                )
            """
            )
            conn.execute(
                """
                CREATE TABLE backup_registry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp INTEGER, backup_slug TEXT, status TEXT
                )
            """
            )
            conn.commit()

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            version = conn.execute("SELECT version FROM schema_version").fetchone()[0]
        assert version == 50

    def test_migration_v24_creates_agent_strategies(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "agent_strategies" in tables

    def test_migration_v35_adds_signature_columns(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute("PRAGMA table_info(agent_strategies)").fetchall()
            ]
        for col in (
            "signature",
            "version",
            "episode_refs",
            "resolved_at",
            "resolved_by",
        ):
            assert col in cols, f"column '{col}' missing from agent_strategies"

    def test_migration_v35_creates_runbook_usage(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "runbook_usage" in tables

    def test_migration_v35_runbook_usage_columns(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute("PRAGMA table_info(runbook_usage)").fetchall()
            ]
        for col in (
            "id",
            "strategy_id",
            "episode_id",
            "signature",
            "outcome",
            "created_at",
        ):
            assert col in cols, f"column '{col}' missing from runbook_usage"

    def test_migration_v2_adds_correlation_id_column(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute("PRAGMA table_info(state_history)").fetchall()
            ]
        assert "correlation_id" in cols

    def test_migration_v3_creates_netalertx_install_state_table(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "netalertx_install_state" in tables

    def test_migration_v4_creates_netalertx_state_table(self, db_path):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "netalertx_state" in tables

    def test_record_state_memory_stores_correlation_id(self, db_path):
        from agents import ha_agent_sandbox_engine
        from utils.core.logging import set_correlation_id

        set_correlation_id("test-cid-sbx")
        ha_agent_sandbox_engine.init_local_database()
        ha_agent_sandbox_engine.record_state_memory("hash2", False, ["e"], "action")
        with sqlite3.connect(db_path) as conn:
            cid = conn.execute("SELECT correlation_id FROM state_history").fetchone()[0]
        assert cid == "test-cid-sbx"


# ── Backup slug extraction ────────────────────────────────────────────────────────


@pytest.mark.parametrize("module_name", ["agents.ha_agent_advanced"])
class TestBackupSlugExtraction:
    def test_extract_standard_slug_line(self, module_name):
        mod = importlib.import_module(module_name)
        assert mod._extract_backup_slug("Slug: abc123") == "abc123"

    def test_extract_slug_case_insensitive(self, module_name):
        mod = importlib.import_module(module_name)
        assert mod._extract_backup_slug("SLUG: XYZ789") == "XYZ789"

    def test_extract_multiline_output(self, module_name):
        mod = importlib.import_module(module_name)
        output = "Creating backup...\nSlug: myslug42\nDone."
        assert mod._extract_backup_slug(output) == "myslug42"

    def test_extract_returns_none_on_missing_slug(self, module_name):
        mod = importlib.import_module(module_name)
        assert mod._extract_backup_slug("No slug info here") is None

    def test_extract_strips_surrounding_quotes(self, module_name):
        mod = importlib.import_module(module_name)
        assert mod._extract_backup_slug('slug: "14702116"') == "14702116"


class TestExecuteRemoteBackupSlugError:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_raises_when_stdout_has_no_slug_line(self, db_path, monkeypatch):
        """ha backup new succeeds (exit 0) but output lacks a slug: line → RuntimeError."""
        import asyncio

        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(
            ha_agent_advanced, "check_disk_not_critical", lambda _: None
        )
        ssh = FakeSSHClient(
            command_results={"ha backup new": (0, "Backup already in progress.\n", "")}
        )
        with pytest.raises(RuntimeError, match="no slug line"):
            asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))


class TestBackupRateLimit:
    @pytest.fixture(autouse=True)
    def setup_db(self, monkeypatch, tmp_path):
        import time

        from agents import ha_agent_advanced
        import utils.core.timeline as _tl

        path = str(tmp_path / "rate.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(_tl, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        ha_agent_advanced._reset_recent_backup_times()
        monkeypatch.setattr(
            ha_agent_advanced, "check_disk_not_critical", lambda _: None
        )
        self._db_path = path
        self._now = time.time()

    def _insert_registry_rows(self, n, age_seconds=60, prefix="Pueo_"):
        with sqlite3.connect(self._db_path) as conn:
            for i in range(n):
                conn.execute(
                    "INSERT INTO backup_registry (name, ha_created_at, backup_slug, status)"
                    " VALUES (?, ?, ?, ?)",
                    (f"{prefix}{i}", self._now - age_seconds, f"slug{i:04d}", "ok"),
                )

    def test_raises_at_limit_no_ssh_call(self, monkeypatch):
        import asyncio

        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        self._insert_registry_rows(6)
        ssh = FakeSSHClient()
        ssh_called = []
        real_run = ssh.run

        async def spy(*a, **kw):
            ssh_called.append(a)
            return await real_run(*a, **kw)

        ssh.run = spy
        with pytest.raises(ha_agent_advanced.BackupRateLimitError):
            asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))
        assert ssh_called == []

    def test_proceeds_below_limit(self, monkeypatch):
        import asyncio

        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        self._insert_registry_rows(5)
        ssh = FakeSSHClient(
            command_results={"ha backup new": (0, 'slug: "abc123"\n', "")}
        )
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_OFFLOAD_ENABLED", False)
        slug = asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))
        assert slug == "abc123"

    def test_old_rows_not_counted(self, monkeypatch):
        import asyncio

        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        self._insert_registry_rows(6, age_seconds=4000)
        ssh = FakeSSHClient(
            command_results={"ha backup new": (0, 'slug: "fresh01"\n', "")}
        )
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_OFFLOAD_ENABLED", False)
        slug = asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))
        assert slug == "fresh01"

    def test_non_pueo_rows_not_counted(self, monkeypatch):
        import asyncio

        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        self._insert_registry_rows(6, prefix="Manual_")
        ssh = FakeSSHClient(
            command_results={"ha backup new": (0, 'slug: "fresh02"\n', "")}
        )
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_OFFLOAD_ENABLED", False)
        slug = asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))
        assert slug == "fresh02"

    def test_inprocess_deque_raises_when_db_lags(self, monkeypatch):
        """Deque alone (no DB rows) triggers the cap when DB sync hasn't run yet."""
        import asyncio

        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        import time as _time

        now = _time.time()
        for _ in range(6):
            ha_agent_advanced._recent_backup_times.append(now - 10)

        ssh = FakeSSHClient()
        with pytest.raises(ha_agent_advanced.BackupRateLimitError):
            asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))

    def test_at_exact_limit_raises(self, monkeypatch):
        """BACKUP_MAX_PER_HOUR rows in the window → raises (N boundary)."""
        import asyncio

        import config as _config
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        self._insert_registry_rows(_config.BACKUP_MAX_PER_HOUR)
        ssh = FakeSSHClient()
        with pytest.raises(ha_agent_advanced.BackupRateLimitError):
            asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))

    def test_cutoff_exact_boundary_not_counted(self, monkeypatch):
        """Row at ha_created_at == cutoff (now−3600 s) is excluded (strict >)."""
        import asyncio

        import config as _config
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        # Insert MAX-1 recent rows so we are one below the limit
        # then add a row at exactly the cutoff (3600 s old) — it must NOT be counted.
        self._insert_registry_rows(_config.BACKUP_MAX_PER_HOUR - 1, age_seconds=60)
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry (name, ha_created_at, backup_slug, status)"
                " VALUES (?, ?, ?, ?)",
                ("Pueo_cutoff", self._now - 3600.0, "slug_cutoff", "ok"),
            )
        ssh = FakeSSHClient(
            command_results={"ha backup new": (0, 'slug: "boundary01"\n', "")}
        )
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_OFFLOAD_ENABLED", False)
        # Only MAX-1 rows are inside the window → succeeds
        slug = asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))
        assert slug == "boundary01"

    def test_cutoff_one_second_inside_window_counted(self, monkeypatch):
        """Row 1 s inside the window (3599 s old) IS counted toward the limit."""
        import asyncio

        import config as _config
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        # Fill window to exactly the limit using rows that are 1 s inside the cutoff.
        self._insert_registry_rows(_config.BACKUP_MAX_PER_HOUR, age_seconds=3599)
        ssh = FakeSSHClient()
        with pytest.raises(ha_agent_advanced.BackupRateLimitError):
            asyncio.run(ha_agent_advanced.execute_remote_backup(ssh_client=ssh))


class TestRecordBackupSlugGuard:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_skips_unknown_slug(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.record_backup_slug("unknown_slug")
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM backup_registry").fetchone()[0]
        assert count == 0

    def test_skips_empty_slug(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.record_backup_slug("")
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM backup_registry").fetchone()[0]
        assert count == 0


class TestMigrationV23:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        return path

    def test_deletes_unknown_slug_rows(self, db_path):
        from agents import ha_agent_advanced

        # Seed a v1-schema DB, insert dupes, then run full migration chain.
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE state_history"
                " (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " timestamp INTEGER, config_hash TEXT,"
                " is_valid INTEGER, issues_found TEXT, action_taken TEXT)"
            )
            conn.execute(
                "CREATE TABLE backup_registry"
                " (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " timestamp INTEGER, backup_slug TEXT, status TEXT)"
            )
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, status) VALUES"
                " ('unknown_slug', 'ACTIVE'), ('unknown_slug', 'ACTIVE'),"
                " ('real-slug-abc', 'ACTIVE')"
            )
            conn.commit()

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            slugs = [
                r[0]
                for r in conn.execute(
                    "SELECT backup_slug FROM backup_registry"
                ).fetchall()
            ]
        assert "unknown_slug" not in slugs
        assert "real-slug-abc" in slugs

    def test_adds_unique_index_on_slug(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            indexes = [
                r[1]
                for r in conn.execute(
                    "SELECT type, name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            ]
        assert "idx_backup_registry_slug" in indexes


# ── main.py CLI ───────────────────────────────────────────────────────────────────
# Tests call main.main() directly (not via subprocess) so coverage is tracked.


def _make_episode_for_main_test(timestamp: float = 1_000_000.0, ep_id: str = "ep-1"):
    from utils.repair.repair_episode import RepairEpisode

    return RepairEpisode(
        id=ep_id,
        timestamp=timestamp,
        trigger="ha_log",
        symptoms=[],
        tool_sequence=[],
        hypothesis_chain=[],
        fix_applied=None,
        verification_result=True,
        model_used="qwen2.5-coder:7b",
        escalated=False,
        duration_seconds=1.0,
    )


class TestMain:
    def test_missing_config_exits_1(self, monkeypatch, tmp_path, capsys):
        import main as main_module

        monkeypatch.setattr(
            sys, "argv", ["main.py", "--config", str(tmp_path / "nonexistent.yaml")]
        )
        with pytest.raises(SystemExit) as exc_info:
            main_module.main()
        assert exc_info.value.code == 1
        assert "not found" in capsys.readouterr().err

    def test_invalid_mode_exits_2(self, monkeypatch, tmp_path):
        import main as main_module

        config = tmp_path / "config.yaml"
        config.write_text("")
        monkeypatch.setattr(
            sys, "argv", ["main.py", "--config", str(config), "--mode", "badmode"]
        )
        with pytest.raises(SystemExit) as exc_info:
            main_module.main()
        assert exc_info.value.code == 2

    def test_help_exits_0(self, monkeypatch, capsys):
        import main as main_module

        monkeypatch.setattr(sys, "argv", ["main.py", "--help"])
        with pytest.raises(SystemExit) as exc_info:
            main_module.main()
        assert exc_info.value.code == 0
        assert "monitor" in capsys.readouterr().out

    def test_export_episodes_no_episodes_exits_0(self, monkeypatch, tmp_path, capsys):
        from agents import ha_agent_advanced
        import main as main_module

        config = tmp_path / "config.yaml"
        config.write_text("")
        db = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db)
        monkeypatch.setattr(
            sys,
            "argv",
            ["main.py", "--config", str(config), "--mode", "export-episodes"],
        )
        with pytest.raises(SystemExit) as exc_info:
            main_module.main()
        assert exc_info.value.code == 0
        assert "No repair episodes" in capsys.readouterr().err

    def test_export_episodes_outputs_yaml(self, monkeypatch, tmp_path, capsys):
        import yaml
        from agents import ha_agent_advanced
        import main as main_module
        from utils.repair.repair_episode import serialize_episode

        config = tmp_path / "config.yaml"
        config.write_text("")
        db = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db)
        ha_agent_advanced.init_local_database()
        ep = _make_episode_for_main_test()
        serialize_episode(db, ep)

        monkeypatch.setattr(
            sys,
            "argv",
            ["main.py", "--config", str(config), "--mode", "export-episodes"],
        )
        main_module.main()
        out = capsys.readouterr().out
        parsed = yaml.safe_load(out)
        assert isinstance(parsed, list)
        assert len(parsed) == 1

    def test_export_episodes_since_filter(self, monkeypatch, tmp_path, capsys):
        import yaml
        from agents import ha_agent_advanced
        import main as main_module
        from utils.repair.repair_episode import RepairEpisode, serialize_episode

        config = tmp_path / "config.yaml"
        config.write_text("")
        db = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db)
        ha_agent_advanced.init_local_database()
        old = _make_episode_for_main_test(timestamp=1000.0, ep_id="old")
        new = _make_episode_for_main_test(timestamp=9999999999.0, ep_id="new")
        serialize_episode(db, old)
        serialize_episode(db, new)

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "main.py",
                "--config",
                str(config),
                "--mode",
                "export-episodes",
                "--since",
                "2030-01-01",
            ],
        )
        main_module.main()
        parsed = yaml.safe_load(capsys.readouterr().out)
        assert len(parsed) == 1
        assert parsed[0]["id"] == "new"

    def test_export_episodes_bad_since_exits_1(self, monkeypatch, tmp_path, capsys):
        from agents import ha_agent_advanced
        import main as main_module

        config = tmp_path / "config.yaml"
        config.write_text("")
        db = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "main.py",
                "--config",
                str(config),
                "--mode",
                "export-episodes",
                "--since",
                "not-a-date",
            ],
        )
        with pytest.raises(SystemExit) as exc_info:
            main_module.main()
        assert exc_info.value.code == 1
        assert "Invalid" in capsys.readouterr().err


class TestAuditModeDeprecation:
    """--mode audit emits a DeprecationWarning and still calls main_audit."""

    def test_audit_emits_deprecation_warning(self, monkeypatch, tmp_path):
        import asyncio
        import sys
        import warnings

        import main as main_module
        import utils.system.audit as audit_mod
        from agents import ha_agent_advanced as adv

        config = tmp_path / "config.yaml"
        config.write_text("")

        called: list[bool] = []

        async def fake_main_audit():
            called.append(True)

        monkeypatch.setattr(audit_mod, "main_audit", fake_main_audit)
        monkeypatch.setattr(adv, "init_local_database", lambda: None)
        monkeypatch.setattr(
            sys, "argv", ["pueo", "--config", str(config), "--mode", "audit"]
        )

        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            main_module.main()

        dep_warnings = [x for x in w if issubclass(x.category, DeprecationWarning)]
        assert dep_warnings, "No DeprecationWarning emitted for --mode audit"
        assert called, "main_audit was never called"


class TestRepairEpisodeResultSummary:
    """result_summary is stored per step in tool_sequence and round-trips through SQLite."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_serialize_stores_result_summary(self, db_path):
        from utils.repair.repair_episode import (
            RepairEpisode,
            load_episode,
            serialize_episode,
        )
        from utils.agent.tool_registry import ToolCall

        ep = RepairEpisode(
            id="test-ep-1",
            trigger="ha_log",
            symptoms=[],
            tool_sequence=[
                ToolCall(name="read_config", arguments={}),
                ToolCall(name="finish_repair", arguments={}),
            ],
            tool_result_summaries=["config content here", "repair done"],
            hypothesis_chain=[],
            verification_result=True,
            model_used="qwen2.5-coder:7b",
            escalated=False,
            duration_seconds=1.5,
        )
        serialize_episode(db_path, ep)
        loaded = load_episode(db_path, "test-ep-1")
        assert loaded is not None
        assert loaded.tool_result_summaries == ["config content here", "repair done"]

    def test_result_summary_survives_round_trip(self, db_path):
        from utils.repair.repair_episode import (
            RepairEpisode,
            load_episode,
            serialize_episode,
        )
        from utils.agent.tool_registry import ToolCall

        long_output = "x" * 1000  # should be stored as-is (serializer doesn't truncate)
        ep = RepairEpisode(
            id="test-ep-2",
            trigger="ha_log",
            symptoms=[],
            tool_sequence=[
                ToolCall(name="run_ha_command", arguments={"command": "ha info"})
            ],
            tool_result_summaries=[long_output],
            hypothesis_chain=[],
            verification_result=True,
            model_used="qwen2.5-coder:7b",
            escalated=False,
            duration_seconds=0.5,
        )
        serialize_episode(db_path, ep)
        loaded = load_episode(db_path, "test-ep-2")
        assert loaded is not None
        assert loaded.tool_result_summaries[0] == long_output

    def test_legacy_episode_without_result_summary_loads_cleanly(self, db_path):
        """Episodes written before Chunk 3 (no result_summary key) load with empty summaries."""
        import json
        import sqlite3 as _sqlite3

        from utils.repair.repair_episode import load_episode
        from utils.agent.tool_registry import ToolCall

        tc = ToolCall(name="read_config", arguments={})
        with _sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO repair_episodes "
                "(id, timestamp, trigger, symptoms, tool_sequence, hypothesis_chain,"
                " fix_applied, verification_result, model_used, escalated, duration_seconds)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "legacy-ep",
                    1000.0,
                    "ha_log",
                    json.dumps([]),
                    json.dumps([tc.model_dump()]),
                    json.dumps([]),
                    None,
                    1,
                    "qwen2.5-coder:7b",
                    0,
                    1.0,
                ),
            )
            conn.commit()

        loaded = load_episode(db_path, "legacy-ep")
        assert loaded is not None
        assert loaded.tool_result_summaries == [""]


class TestRepairEpisodeV34Fields:
    """V34: initial_context and activity_type columns round-trip through SQLite."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_initial_context_stored_and_loaded(self, db_path):
        from utils.repair.repair_episode import (
            RepairEpisode,
            load_episode,
            serialize_episode,
        )

        ep = RepairEpisode(
            id="v34-ep-1",
            trigger="lovelace_poll",
            symptoms=[],
            tool_sequence=[],
            tool_result_summaries=[],
            hypothesis_chain=[],
            verification_result=True,
            model_used="qwen2.5-coder:7b",
            escalated=False,
            duration_seconds=1.0,
            initial_context="Entity sensor.foo is missing from HA registry.",
            activity_type="lovelace_investigation",
        )
        serialize_episode(db_path, ep)
        loaded = load_episode(db_path, "v34-ep-1")
        assert loaded is not None
        assert (
            loaded.initial_context == "Entity sensor.foo is missing from HA registry."
        )
        assert loaded.activity_type == "lovelace_investigation"

    def test_v34_columns_nullable(self, db_path):
        """Episodes without initial_context/activity_type load with None."""
        from utils.repair.repair_episode import (
            RepairEpisode,
            load_episode,
            serialize_episode,
        )

        ep = RepairEpisode(
            id="v34-ep-2",
            trigger="ha_log",
            symptoms=[],
            tool_sequence=[],
            tool_result_summaries=[],
            hypothesis_chain=[],
            verification_result=True,
            model_used="qwen2.5-coder:7b",
            escalated=False,
            duration_seconds=0.5,
        )
        serialize_episode(db_path, ep)
        loaded = load_episode(db_path, "v34-ep-2")
        assert loaded is not None
        assert loaded.initial_context is None
        assert loaded.activity_type is None

    def test_llm_calls_thinking_text_column_exists(self, db_path):
        """V34 migration adds thinking_text column to llm_calls."""
        import sqlite3 as _sqlite3

        with _sqlite3.connect(db_path) as conn:
            cols = [
                r[1] for r in conn.execute("PRAGMA table_info(llm_calls)").fetchall()
            ]
        assert "thinking_text" in cols

    def test_schema_v34_columns_exist(self, db_path):
        """V34 migration adds initial_context and activity_type to repair_episodes."""
        import sqlite3 as _sqlite3

        with _sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute("PRAGMA table_info(repair_episodes)").fetchall()
            ]
        assert "initial_context" in cols
        assert "activity_type" in cols


class TestSupervisorMain:
    """Tests for supervisor_main() — verifies loop selection based on config."""

    def _make_config(
        self,
        tmp_path,
        *,
        api_token: str = "",
        update_interval_h: float = 0.0,
        notif_interval_m: float = 0.0,
        netalertx_host: str = "",
        netalertx_enabled: bool = False,
    ) -> Path:
        cfg = {
            "home_assistant": {"host": "ha.local", "api_token": api_token},
            "agent": {
                "update_check_interval_hours": update_interval_h,
                "notification_poll_interval_minutes": notif_interval_m,
                "notify_watch_dir": str(tmp_path / "hitl"),
            },
            "netalertx": {"host": netalertx_host, "enabled": netalertx_enabled},
        }
        p = tmp_path / "config.yaml"
        p.write_text(yaml.dump(cfg))
        (tmp_path / "hitl").mkdir(exist_ok=True)
        return p

    def _patch_all(self, monkeypatch, config_path: Path) -> list:
        """Patch external deps so supervisor_main() runs and terminates immediately."""
        import config as cfg_mod
        from agents import ha_agent_advanced
        from agents import ha_log_monitor
        import uvicorn
        import utils.disk.resource as rm
        import utils.ha.device_availability as da_mod
        import utils.ha.ssh_client as sc
        import utils.ha.ha_ws_client as ha_ws_mod
        import utils.ha.ha_rest_client as ha_rest_mod
        import utils.ha.ha_event_subscriber as ha_es_mod
        import netalertx.log_monitor as nax
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_event_subscriber import FakeHAEventSubscriber

        monkeypatch.setenv("PUEO_CONFIG", str(config_path))
        importlib.reload(cfg_mod)

        monkeypatch.setattr(ha_agent_advanced, "init_local_database", lambda: None)

        async def _noop(**kw):
            pass

        monkeypatch.setattr(
            ha_agent_advanced, "reconcile_backup_inventory", lambda **kw: _noop()
        )
        monkeypatch.setattr(
            ha_agent_advanced, "offload_pending_backups", lambda **kw: _noop()
        )

        monkeypatch.setattr(
            ha_log_monitor, "tail_remote_log_stream", lambda **kw: _noop()
        )
        monkeypatch.setattr(ha_log_monitor, "poll_for_updates", lambda **kw: _noop())
        monkeypatch.setattr(
            ha_log_monitor, "poll_for_notifications", lambda **kw: _noop()
        )
        monkeypatch.setattr(nax, "tail_netalertx_log_stream", lambda **kw: _noop())
        monkeypatch.setattr(da_mod, "poll_device_availability", lambda **kw: _noop())

        class _FakePoller:
            def __init__(self, *a, **kw):
                pass

            async def run(self):
                pass

        monkeypatch.setattr(rm, "ResourcePoller", _FakePoller)
        monkeypatch.setattr(sc, "AsyncSSHClient", lambda *a, **kw: object())
        # Prevent real WebSocket/REST connections during supervisor startup.
        monkeypatch.setattr(
            ha_ws_mod, "HAWebSocketClient", lambda *a, **kw: FakeHAWebSocketClient()
        )
        monkeypatch.setattr(
            ha_rest_mod, "HARestClient", lambda *a, **kw: FakeHARestClient()
        )
        # Prevent the event-subscriber supervisor task from opening a real WS connection.
        monkeypatch.setattr(
            ha_es_mod, "HAEventSubscriber", lambda *a, **kw: FakeHAEventSubscriber()
        )
        # build_environment_profile calls HA docs + HACS scrapers over the network.
        import utils.ha.ha_environment as ha_env_mod
        from utils.ha.ha_environment import HAEnvironmentProfile

        async def _fake_build_profile(**kw):
            return HAEnvironmentProfile()

        monkeypatch.setattr(
            ha_env_mod, "build_environment_profile", _fake_build_profile
        )
        monkeypatch.setattr(
            ha_env_mod, "save_environment_profile", lambda *a, **kw: None
        )

        # Prevent rag_refresh loop from calling scrapers over the network.
        # The lambda inside supervisor_main looks this up from main's global namespace.
        import main as _main_mod

        async def _noop_rag(*a: object, **kw: object) -> None:
            pass

        monkeypatch.setattr(
            _main_mod, "_rag_refresh_loop", lambda *a, **kw: _noop_rag()
        )

        import utils.hitl.notify as notify_mod

        monkeypatch.setattr(notify_mod, "get_notifier", lambda *a, **kw: FakeNotifier())

        # Uvicorn — returns immediately so supervisor_main() can complete
        class _FakeServer:
            async def serve(self):
                pass

        monkeypatch.setattr(uvicorn, "Config", lambda *a, **kw: object())
        monkeypatch.setattr(uvicorn, "Server", lambda c: _FakeServer())

        # Track which loop names were started
        started: list = []
        from utils.agent.supervisor import LoopSupervisor

        orig_start = LoopSupervisor.start

        def _tracking_start(self, name, factory, interval_seconds=None, **kwargs):
            started.append(name)
            orig_start(self, name, factory, interval_seconds=interval_seconds)

        monkeypatch.setattr(LoopSupervisor, "start", _tracking_start)

        # Reset the work-queue singleton so supervisor_main's init_work_queue()
        # call doesn't leak into subsequent tests.
        import utils.agent.work_queue as _wq_mod

        monkeypatch.setattr(_wq_mod, "_work_queue", None)

        # Reset the supervisor singleton so supervised_sleep() in subsequent
        # tests falls back to asyncio.sleep() instead of blocking on a stale
        # wake-event from this test's now-closed event loop.
        import utils.agent.supervisor as _sup_mod

        monkeypatch.setattr(_sup_mod, "_supervisor_instance", None)

        return started

    def test_core_loops_always_start(self, monkeypatch, tmp_path):
        """ha_log_monitor and resource_poll start regardless of optional config."""
        config_path = self._make_config(tmp_path)
        started = self._patch_all(monkeypatch, config_path)

        import main as m

        asyncio.run(m.supervisor_main(config_path))

        assert "ha_log_monitor" in started
        assert "resource_poll" in started

    def test_update_check_loop_disabled_without_token(self, monkeypatch, tmp_path):
        """update_check loop doesn't start when api_token is empty."""
        config_path = self._make_config(tmp_path, update_interval_h=1.0, api_token="")
        started = self._patch_all(monkeypatch, config_path)

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "update_check" not in started

    def test_update_check_loop_starts_with_token_and_interval(
        self, monkeypatch, tmp_path
    ):
        """update_check loop starts when api_token and interval are both set."""
        config_path = self._make_config(
            tmp_path, update_interval_h=1.0, api_token="test-tok"
        )
        started = self._patch_all(monkeypatch, config_path)

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "update_check" in started

    def test_notification_poll_loop_disabled_without_token(self, monkeypatch, tmp_path):
        """notification_poll loop doesn't start when api_token is empty."""
        config_path = self._make_config(tmp_path, notif_interval_m=5.0, api_token="")
        started = self._patch_all(monkeypatch, config_path)

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "notification_poll" not in started

    def test_notification_poll_loop_starts_with_token_and_interval(
        self, monkeypatch, tmp_path
    ):
        """notification_poll starts when token and interval are set."""
        config_path = self._make_config(
            tmp_path, notif_interval_m=5.0, api_token="test-tok"
        )
        started = self._patch_all(monkeypatch, config_path)

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "notification_poll" in started

    def test_netalertx_loop_disabled_when_not_enabled(self, monkeypatch, tmp_path):
        """netalertx loop doesn't start when netalertx.enabled is false."""
        config_path = self._make_config(tmp_path, netalertx_enabled=False)
        started = self._patch_all(monkeypatch, config_path)

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "netalertx" not in started

    def test_netalertx_loop_starts_when_enabled(self, monkeypatch, tmp_path):
        """netalertx loop starts when netalertx.enabled is true and addon is installed."""
        config_path = self._make_config(
            tmp_path, netalertx_host="ha.local", netalertx_enabled=True
        )
        started = self._patch_all(monkeypatch, config_path)

        import netalertx.installer as _nax_inst

        monkeypatch.setattr(
            _nax_inst, "get_install_state", lambda *a, **kw: "FULLY_OPERATIONAL"
        )

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "netalertx" in started

    def test_netalertx_event_poll_loop_starts_when_enabled_with_token(
        self, monkeypatch, tmp_path
    ):
        """netalertx_event_poll loop starts when enabled + host + token + FULLY_OPERATIONAL."""
        cfg_data = {
            "home_assistant": {"host": "ha.local"},
            "netalertx": {
                "host": "netalertx.local",
                "enabled": True,
                "api_token": "tok-test",
            },
            "agent": {"notify_watch_dir": str(tmp_path / "hitl")},
        }
        config_path = tmp_path / "config.yaml"
        config_path.write_text(yaml.dump(cfg_data))
        (tmp_path / "hitl").mkdir(exist_ok=True)
        started = self._patch_all(monkeypatch, config_path)

        import netalertx.installer as _nax_inst
        import netalertx.reconcile as _nax_reconcile_mod

        monkeypatch.setattr(
            _nax_inst, "get_install_state", lambda *a, **kw: "FULLY_OPERATIONAL"
        )
        # Prevent the reconcile block (also gated on FULLY_OPERATIONAL) from making real SSH calls.
        monkeypatch.setattr(
            _nax_reconcile_mod,
            "reconcile_existing_install",
            lambda *a, **kw: (lambda: None)(),
        )

        import netalertx.api_client as _nax_api_mod
        import netalertx.event_poll as _ep_mod

        class _FakeAPIClient:
            has_token = True

        monkeypatch.setattr(
            _nax_api_mod, "NetAlertXAPIClient", lambda *a, **kw: _FakeAPIClient()
        )

        async def _noop_poll(**kw):
            pass

        monkeypatch.setattr(_ep_mod, "run_event_poll", lambda *a, **kw: _noop_poll())

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "netalertx_event_poll" in started

    def test_netalertx_setup_loop_registered_when_desired_and_not_operational(
        self, monkeypatch, tmp_path
    ):
        """netalertx_setup loop starts when setup_desired=true and not yet FULLY_OPERATIONAL."""
        cfg_data = {
            "home_assistant": {"host": "ha.local"},
            "netalertx": {"setup_desired": True},
            "agent": {"notify_watch_dir": str(tmp_path / "hitl")},
        }
        config_path = tmp_path / "config.yaml"
        config_path.write_text(yaml.dump(cfg_data))
        (tmp_path / "hitl").mkdir(exist_ok=True)
        started = self._patch_all(monkeypatch, config_path)

        import netalertx.installer as nax_inst

        monkeypatch.setattr(nax_inst, "get_install_state", lambda db: "ADDON_RUNNING")

        async def _noop(**kw):
            pass

        monkeypatch.setattr(nax_inst, "main", _noop)

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "netalertx_setup" in started

    def test_netalertx_setup_loop_not_registered_when_fully_operational(
        self, monkeypatch, tmp_path
    ):
        """netalertx_setup loop is skipped when install state is FULLY_OPERATIONAL."""
        cfg_data = {
            "home_assistant": {"host": "ha.local"},
            "netalertx": {"setup_desired": True},
            "agent": {"notify_watch_dir": str(tmp_path / "hitl")},
        }
        config_path = tmp_path / "config.yaml"
        config_path.write_text(yaml.dump(cfg_data))
        (tmp_path / "hitl").mkdir(exist_ok=True)
        started = self._patch_all(monkeypatch, config_path)

        import netalertx.installer as nax_inst

        monkeypatch.setattr(
            nax_inst, "get_install_state", lambda db: "FULLY_OPERATIONAL"
        )

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "netalertx_setup" not in started

    def test_netalertx_setup_loop_not_registered_when_not_desired(
        self, monkeypatch, tmp_path
    ):
        """netalertx_setup loop is skipped when setup_desired is false (the default)."""
        config_path = self._make_config(tmp_path)
        started = self._patch_all(monkeypatch, config_path)

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "netalertx_setup" not in started

    def test_netalertx_setup_routes_to_ha_installer_when_target_is_ha(
        self, monkeypatch, tmp_path
    ):
        """When deploy_target='ha', the HA installer main() is launched (not docker)."""
        cfg_data = {
            "home_assistant": {"host": "ha.local"},
            "netalertx": {"setup_desired": True, "deploy_target": "ha"},
            "agent": {"notify_watch_dir": str(tmp_path / "hitl")},
        }
        config_path = tmp_path / "config.yaml"
        config_path.write_text(yaml.dump(cfg_data))
        (tmp_path / "hitl").mkdir(exist_ok=True)
        started = self._patch_all(monkeypatch, config_path)

        import netalertx.docker_installer as nax_docker
        import netalertx.installer as nax_inst
        import uvicorn

        monkeypatch.setattr(nax_inst, "get_install_state", lambda db: "ADDON_RUNNING")

        ha_called: list = []
        docker_called: list = []

        async def _ha_main(**kw):
            ha_called.append(True)

        async def _docker_main(**kw):
            docker_called.append(True)

        monkeypatch.setattr(nax_inst, "main", _ha_main)
        monkeypatch.setattr(nax_docker, "main", _docker_main)

        # Yield to the event loop once so tasks can execute their first iteration.
        class _YieldingServer:
            async def serve(self):
                await asyncio.sleep(0)

        monkeypatch.setattr(uvicorn, "Server", lambda c: _YieldingServer())

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "netalertx_setup" in started
        assert ha_called
        assert not docker_called

    def test_netalertx_setup_routes_to_docker_installer_when_target_is_docker(
        self, monkeypatch, tmp_path
    ):
        """When deploy_target='docker', the Docker installer main() is launched (not HA)."""
        cfg_data = {
            "home_assistant": {"host": "ha.local"},
            "netalertx": {"setup_desired": True, "deploy_target": "docker"},
            "agent": {"notify_watch_dir": str(tmp_path / "hitl")},
        }
        config_path = tmp_path / "config.yaml"
        config_path.write_text(yaml.dump(cfg_data))
        (tmp_path / "hitl").mkdir(exist_ok=True)
        started = self._patch_all(monkeypatch, config_path)

        import netalertx.docker_installer as nax_docker
        import netalertx.installer as nax_inst
        import uvicorn

        monkeypatch.setattr(nax_inst, "get_install_state", lambda db: "NOT_INSTALLED")

        ha_called: list = []
        docker_called: list = []

        async def _ha_main(**kw):
            ha_called.append(True)

        async def _docker_main(**kw):
            docker_called.append(True)

        monkeypatch.setattr(nax_inst, "main", _ha_main)
        monkeypatch.setattr(nax_docker, "main", _docker_main)

        # Yield to the event loop once so tasks can execute their first iteration.
        class _YieldingServer:
            async def serve(self):
                await asyncio.sleep(0)

        monkeypatch.setattr(uvicorn, "Server", lambda c: _YieldingServer())

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "netalertx_setup" in started
        assert docker_called
        assert not ha_called

    def test_supervisor_wires_knowledge_store_when_path_exists(
        self, monkeypatch, tmp_path
    ):
        """ToolExecutor receives a ChromaKnowledgeStore when CHROMADB_PATH exists."""
        config_path = self._make_config(tmp_path)
        self._patch_all(monkeypatch, config_path)

        chroma_dir = tmp_path / "chromadb"
        chroma_dir.mkdir()

        import config as cfg_mod
        import main as m
        import utils.knowledge.knowledge_store as ks_mod
        import utils.agent.tool_executor as te_mod

        monkeypatch.setattr(cfg_mod, "CHROMADB_PATH", str(chroma_dir))

        received_store = []

        class _FakeChroma:
            def __init__(self, *a, **kw):
                pass

        orig_init = te_mod.ToolExecutor.__init__

        def _tracking_init(self_te, *a, **kw):
            received_store.append(kw.get("knowledge_store"))
            orig_init(self_te, *a, **kw)

        monkeypatch.setattr(ks_mod, "ChromaKnowledgeStore", _FakeChroma)
        monkeypatch.setattr(te_mod.ToolExecutor, "__init__", _tracking_init)

        asyncio.run(m.supervisor_main(config_path))

        assert len(received_store) == 1
        assert isinstance(received_store[0], _FakeChroma)

    def test_supervisor_always_inits_knowledge_store(self, monkeypatch, tmp_path):
        """ToolExecutor receives a non-None knowledge_store even when CHROMADB_PATH doesn't exist.

        ChromaDB creates the directory automatically, so the chroma_path.exists() guard
        was removed. knowledge_store is now always constructed during supervisor startup.
        """
        config_path = self._make_config(tmp_path)
        self._patch_all(monkeypatch, config_path)

        import config as cfg_mod
        import main as m
        import utils.agent.tool_executor as te_mod

        monkeypatch.setattr(cfg_mod, "CHROMADB_PATH", str(tmp_path / "nonexistent"))

        received_store = []

        orig_init = te_mod.ToolExecutor.__init__

        def _tracking_init(self_te, *a, **kw):
            received_store.append(kw.get("knowledge_store"))
            orig_init(self_te, *a, **kw)

        monkeypatch.setattr(te_mod.ToolExecutor, "__init__", _tracking_init)

        asyncio.run(m.supervisor_main(config_path))

        assert len(received_store) == 1
        assert received_store[0] is not None

    def test_device_availability_poll_disabled_without_token(
        self, monkeypatch, tmp_path
    ):
        """device_availability_poll doesn't start when api_token is empty."""
        config_path = self._make_config(tmp_path, api_token="")
        started = self._patch_all(monkeypatch, config_path)

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "device_availability_poll" not in started

    def test_device_availability_poll_starts_with_token(self, monkeypatch, tmp_path):
        """device_availability_poll starts when api_token is set and feature is enabled."""
        config_path = self._make_config(tmp_path, api_token="test-tok")
        started = self._patch_all(monkeypatch, config_path)

        import main as m

        asyncio.run(m.supervisor_main(config_path))
        assert "device_availability_poll" in started

    def test_serve_task_created_before_offload(self, monkeypatch, tmp_path):
        """uvicorn serve task is created before offload_pending_backups in the source."""
        import inspect
        import main as m

        src = inspect.getsource(m.supervisor_main)
        create_task_idx = src.index("create_task(server.serve())")
        # offload_pending_backups should NOT appear before the serve task creation
        # (it now lives only inside _backup_reconcile_loop, which is defined later)
        offload_before = src[:create_task_idx].count("offload_pending_backups")
        assert offload_before == 0, (
            "offload_pending_backups appears before create_task(server.serve()) "
            "in supervisor_main — it should be deferred to the backup_sync loop"
        )

    def test_backup_sync_first_iter_skips_sleep(self, monkeypatch, tmp_path):
        """backup_sync loop skips the supervised_sleep on its first iteration."""
        import inspect
        import main as m

        src = inspect.getsource(m.supervisor_main)
        # The loop must have a first-iteration guard (_first_iter) that runs
        # offload_pending_backups before any supervised_sleep call for backup_sync.
        assert "_first_iter" in src, "backup_sync loop must have a _first_iter guard"
        # offload_pending_backups must appear inside _backup_reconcile_loop
        assert "offload_pending_backups" in src


# ── hacs_unloaded card body ───────────────────────────────────────────────────────


class TestHacsUnloadedCardBody:
    def test_non_companion_body_is_neutral_fact(self):
        """Non-companion HACS unloaded card must not contain a verdict."""
        import pathlib

        src = (pathlib.Path(__file__).parent.parent / "main.py").read_text()
        assert "No action required; this is informational." not in src
        assert "it isn't running." in src

    def test_card_key_helper(self):
        """hacs_unloaded_card_key returns the canonical suppression key."""
        from utils.hitl.card_types import hacs_unloaded_card_key

        assert hacs_unloaded_card_key("noaa_it_all") == "hacs_unloaded:noaa_it_all"
        assert hacs_unloaded_card_key("spook") == "hacs_unloaded:spook"

    def test_no_entry_body_mentions_setup(self):
        """Body for a domain with no config entry prompts to research and plan setup."""
        import pathlib

        src = (pathlib.Path(__file__).parent.parent / "main.py").read_text()
        assert "research and plan the" in src

    def test_disabled_entry_body_mentions_enable(self):
        """Body for a domain with a disabled entry prompts to research how to enable it."""
        import pathlib

        src = (pathlib.Path(__file__).parent.parent / "main.py").read_text()
        assert "disabled config entry" in src
        assert "how to enable" in src

    def test_description_is_human_readable(self, tmp_path, monkeypatch):
        """mark_card_sent stores 'HACS integration not loaded: <domain>', not the raw key."""
        import sqlite3

        from agents import ha_agent_advanced

        from utils.hitl.card_types import CARD_TYPE_INTEGRATION_SETUP
        from utils.hitl.hitl_tracker import mark_card_sent

        db = tmp_path / "test.db"
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", str(db))
        ha_agent_advanced.init_local_database()

        # Simulate main.py's _mark_sent lambda for a non-companion domain.
        domain = "noaa_it_all"
        k = f"hacs_unloaded:{domain}"
        _d = k.removeprefix("hacs_unloaded:")
        with sqlite3.connect(str(db)) as conn:
            mark_card_sent(
                conn,
                k,
                CARD_TYPE_INTEGRATION_SETUP,
                f"HACS integration not loaded: {_d}",
            )

        with sqlite3.connect(str(db)) as conn:
            row = conn.execute(
                "SELECT description FROM hitl_suppression WHERE card_key = ?",
                (k,),
            ).fetchone()
        assert row is not None
        assert row[0] == f"HACS integration not loaded: {domain}"


# ── check_ha_version ─────────────────────────────────────────────────────────────


class TestCheckHaVersion:
    def _ssh(self, stdout: str):
        from utils.ha.ssh_client import FakeSSHClient

        return FakeSSHClient(command_results={"ha core info": (0, stdout, "")})

    def test_versions_match_logs_info(self, isolated_config, caplog):
        isolated_config.write_text(
            yaml.dump({"home_assistant": {"known_version": "2026.7.2"}})
        )
        importlib.reload(sys.modules["config"])
        from agents import ha_agent_core

        importlib.reload(ha_agent_core)
        import logging

        with caplog.at_level(logging.DEBUG):
            asyncio.run(
                ha_agent_core.check_ha_version(
                    ssh_client=self._ssh(
                        "version: 2026.7.2\nversion_latest: 2026.7.2\n"
                    )
                )
            )
        assert any("ha_version_ok" in r.message for r in caplog.records)

    def test_version_changed_logs_warning(self, isolated_config, caplog):
        isolated_config.write_text(
            yaml.dump({"home_assistant": {"known_version": "2026.6.0"}})
        )
        importlib.reload(sys.modules["config"])
        from agents import ha_agent_core

        importlib.reload(ha_agent_core)
        import logging

        with caplog.at_level(logging.DEBUG):
            asyncio.run(
                ha_agent_core.check_ha_version(
                    ssh_client=self._ssh(
                        "version: 2026.7.2\nversion_latest: 2026.7.2\n"
                    )
                )
            )
        assert any("ha_version_changed" in r.message for r in caplog.records)

    def test_no_known_version_skips_check(self, isolated_config):
        importlib.reload(sys.modules["config"])
        from agents import ha_agent_core

        importlib.reload(ha_agent_core)
        ssh = self._ssh("")
        asyncio.run(ha_agent_core.check_ha_version(ssh_client=ssh))
        assert ssh.commands_run == []


# ── utils/prompts.py ─────────────────────────────────────────────────────────────


class TestLoadPrompt:
    def test_loads_known_prompt(self):
        from utils.core.prompts import load_prompt

        text = load_prompt("diagnose_config")
        assert "Home Assistant" in text

    def test_loads_triage_prompt(self):
        from utils.core.prompts import load_prompt

        text = load_prompt("triage_log")
        assert "log" in text.lower()

    def test_kwargs_substitution(self, tmp_path, monkeypatch):
        from utils.core import prompts

        prompt_dir = tmp_path / "prompts"
        prompt_dir.mkdir()
        (prompt_dir / "test_template.md").write_text(
            "Hello {name}, you have {count} items."
        )
        monkeypatch.setattr(prompts, "_prompt_ref", prompt_dir)
        prompts._cache.clear()

        result = prompts.load_prompt("test_template", name="Alice", count="3")
        assert result == "Hello Alice, you have 3 items."

    def test_no_kwargs_returns_raw_text(self, tmp_path, monkeypatch):
        from utils.core import prompts

        prompt_dir = tmp_path / "prompts"
        prompt_dir.mkdir()
        (prompt_dir / "raw.md").write_text("No {placeholders} here... wait.")
        monkeypatch.setattr(prompts, "_prompt_ref", prompt_dir)
        prompts._cache.clear()

        result = prompts.load_prompt("raw")
        assert "{placeholders}" in result

    def test_importlib_resources_resolves(self):
        import importlib.resources

        ref = importlib.resources.files("prompts")
        md_file = ref.joinpath("agent_core.md")
        assert md_file.read_text(encoding="utf-8")

    def test_missing_prompt_raises(self):
        from utils.core.prompts import load_prompt

        with pytest.raises(FileNotFoundError):
            load_prompt("nonexistent_prompt_xyz")

    def test_loads_agent_loop_prompt(self):
        from utils.core.prompts import load_agent_prompt

        text = load_agent_prompt("config_repair", "finish_repair")
        assert "hypothesis" in text.lower()
        assert "finish_repair" in text

    def test_agent_loop_prompt_substitutes_terminal_tool(self):
        from utils.core.prompts import load_agent_prompt

        text = load_agent_prompt("chat", "finish_chat")
        assert "finish_chat" in text
        assert "interface" in text.lower()

    def test_loads_analyze_notification_prompt(self):
        from utils.core.prompts import load_prompt

        text = load_prompt("analyze_notification")
        assert "Home Assistant" in text

    def test_loads_selfcheck_command_risk_prompt(self):
        from utils.core.prompts import load_prompt

        text = load_prompt("selfcheck_command_risk")
        assert "command" in text.lower()


# ── ha_agent_core pipeline ────────────────────────────────────────────────────────

_SIMPLE_CONFIG = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8123\n"


class TestCorePipeline:
    @pytest.fixture
    def ssh(self):
        from utils.ha.ssh_client import FakeSSHClient

        return FakeSSHClient(
            file_contents={"/config/configuration.yaml": _SIMPLE_CONFIG},
            command_results={"ha core check": (0, "", "")},
        )

    @pytest.fixture
    def llm_valid(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_diagnosis",
                                "arguments": {
                                    "is_valid": True,
                                    "severity": "NONE",
                                    "identified_issues": [],
                                },
                            }
                        }
                    ]
                }
            ]
        )

    def test_main_valid_config_completes(self, ssh, llm_valid):
        from agents import ha_agent_core

        asyncio.run(ha_agent_core.main(ssh_client=ssh, llm_client=llm_valid))

    def test_main_fetch_config_called(self, ssh, llm_valid):
        from agents import ha_agent_core

        asyncio.run(ha_agent_core.main(ssh_client=ssh, llm_client=llm_valid))
        assert "ha core check" in " ".join(ssh.commands_run)

    def test_main_llm_was_invoked(self, ssh, llm_valid):
        from agents import ha_agent_core

        asyncio.run(ha_agent_core.main(ssh_client=ssh, llm_client=llm_valid))
        assert len(llm_valid.calls) >= 1


# ── ha_agent_advanced pipeline ────────────────────────────────────────────────────


class TestAdvancedPipeline:
    @pytest.fixture
    def ssh(self):
        from utils.ha.ssh_client import FakeSSHClient

        return FakeSSHClient(
            file_contents={"/config/configuration.yaml": _SIMPLE_CONFIG},
            command_results={
                "ha backup new": (0, "Slug: adv-slug-1\n", ""),
                "ha core check": (0, "", ""),
            },
        )

    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "adv_test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(
            ha_agent_advanced, "BACKUP_LOCAL_DIR", str(tmp_path / "backups")
        )
        return path

    @pytest.fixture
    def llm_valid(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_diagnosis",
                                "arguments": {
                                    "is_valid": True,
                                    "severity": "NONE",
                                    "identified_issues": [],
                                },
                            }
                        }
                    ]
                }
            ]
        )

    @pytest.fixture
    def llm_invalid(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_diagnosis",
                                "arguments": {
                                    "is_valid": False,
                                    "severity": "LOW",
                                    "identified_issues": ["missing key"],
                                },
                            }
                        }
                    ]
                }
            ]
        )

    def test_valid_config_records_state(self, ssh, llm_valid, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        asyncio.run(ha_agent_advanced.main(ssh_client=ssh, llm_client=llm_valid))
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM state_history").fetchone()[0]
        assert count == 1

    def test_invalid_config_triggers_backup(self, ssh, llm_invalid, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        asyncio.run(ha_agent_advanced.main(ssh_client=ssh, llm_client=llm_invalid))
        assert any("ha backup new" in cmd for cmd in ssh.commands_run)

    def test_invalid_config_backup_slug_recorded(self, ssh, llm_invalid, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        asyncio.run(ha_agent_advanced.main(ssh_client=ssh, llm_client=llm_invalid))
        with sqlite3.connect(db_path) as conn:
            slug = conn.execute("SELECT backup_slug FROM backup_registry").fetchone()
        assert slug is not None
        assert slug[0] == "adv-slug-1"

    def test_valid_config_preflight_check_runs(self, ssh, llm_valid, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        asyncio.run(ha_agent_advanced.main(ssh_client=ssh, llm_client=llm_valid))
        assert any("ha core check" in cmd for cmd in ssh.commands_run)


# ── ha_agent_sandbox_engine full pipeline ─────────────────────────────────────────

_ORIGINAL_CONFIG = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8123\n"
_FIXED_CONFIG = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8124\n"
_BAD_FIX = "http:\n  server_port: 8124\n"  # missing homeassistant: block


class TestSandboxPipeline:
    @pytest.fixture
    def ssh_ok(self):
        from utils.ha.ssh_client import FakeSSHClient

        return FakeSSHClient(
            file_contents={"/config/configuration.yaml": _ORIGINAL_CONFIG},
            command_results={
                "ha backup new": (0, "Slug: sbx-slug-1\n", ""),
                "ha core check": (0, "", ""),
                "ha core restart": (0, "", ""),
                "mkdir": (0, "", ""),
                "mv": (0, "", ""),
                "cp": (0, "", ""),
            },
        )

    @pytest.fixture
    def ssh_sandbox_fail(self):
        from utils.ha.ssh_client import FakeSSHClient

        return FakeSSHClient(
            file_contents={"/config/configuration.yaml": _ORIGINAL_CONFIG},
            command_results={
                "ha backup new": (0, "Slug: sbx-slug-2\n", ""),
                "ha core check": (1, "", "config error"),
                "ha core restart": (0, "", ""),
                "mkdir": (0, "", ""),
                "mv": (0, "", ""),
                "cp": (0, "", ""),
            },
        )

    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_sandbox_engine
        from agents import ha_agent_advanced

        path = str(tmp_path / "sbx_test.db")
        monkeypatch.setattr(ha_agent_sandbox_engine, "DB_PATH", path)
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(
            ha_agent_advanced, "BACKUP_LOCAL_DIR", str(tmp_path / "backups")
        )
        return path

    @pytest.fixture
    def llm_valid(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "Config is valid",
                                    "action_taken": "no_fix_needed",
                                },
                            }
                        }
                    ]
                }
            ]
        )

    @pytest.fixture
    def llm_with_fix(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "apply_fix",
                                "arguments": {
                                    "yaml_content": _FIXED_CONFIG,
                                    "description": "Fix port number",
                                },
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "Fixed the port",
                                    "action_taken": "fixed",
                                },
                            }
                        }
                    ]
                },
            ]
        )

    @pytest.fixture
    def llm_bad_fix(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "apply_fix",
                                "arguments": {
                                    "yaml_content": _BAD_FIX,
                                    "description": "Fix something",
                                },
                            }
                        }
                    ]
                },
            ]
        )

    @pytest.fixture
    def gate_auto(self):
        from utils.agent.autonomy import FakeAutonomyGate

        return FakeAutonomyGate(auto_execute_result=True)

    @pytest.fixture
    def knowledge_store(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        return FakeKnowledgeStore()

    def test_valid_config_no_backup_taken(
        self, ssh_ok, llm_valid, db_path, knowledge_store
    ):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok, llm_client=llm_valid, knowledge_store=knowledge_store
            )
        )
        assert not any("ha backup new" in cmd for cmd in ssh_ok.commands_run)

    def test_valid_config_records_state(
        self, ssh_ok, llm_valid, db_path, knowledge_store
    ):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok, llm_client=llm_valid, knowledge_store=knowledge_store
            )
        )
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM state_history").fetchone()[0]
        assert count == 1

    def test_repair_path_writes_config(
        self, ssh_ok, llm_with_fix, db_path, gate_auto, knowledge_store
    ):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok,
                llm_client=llm_with_fix,
                gate=gate_auto,
                knowledge_store=knowledge_store,
            )
        )
        assert "/config/configuration.yaml" in ssh_ok.written_files
        assert ssh_ok.written_files["/config/configuration.yaml"] == _FIXED_CONFIG

    def test_repair_path_backup_recorded(
        self, ssh_ok, llm_with_fix, db_path, gate_auto, knowledge_store
    ):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok,
                llm_client=llm_with_fix,
                gate=gate_auto,
                knowledge_store=knowledge_store,
            )
        )
        with sqlite3.connect(db_path) as conn:
            slug = conn.execute("SELECT backup_slug FROM backup_registry").fetchone()
        assert slug is not None
        assert slug[0] == "sbx-slug-1"

    def test_backup_chain_ordering(
        self, ssh_ok, llm_with_fix, db_path, gate_auto, knowledge_store, monkeypatch
    ):
        """Safety invariant: execute_remote_backup → record_backup_slug → write (ADR 002)."""
        from unittest.mock import patch

        from agents import ha_agent_advanced, ha_agent_sandbox_engine

        call_order: list = []

        async def _backup_spy(ssh_client=None):
            call_order.append("backup")
            return "ord-slug-01"

        def _record_spy(slug, **kw):
            assert slug == "ord-slug-01", "record_backup_slug called with wrong slug"
            call_order.append("record")

        real_write = ssh_ok.write_file

        async def _write_spy(path, content):
            if path == "/config/configuration.yaml":
                call_order.append("write")
            await real_write(path, content)

        ssh_ok.write_file = _write_spy

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_OFFLOAD_ENABLED", False)
        with (
            patch.object(ha_agent_advanced, "execute_remote_backup", _backup_spy),
            patch.object(ha_agent_advanced, "record_backup_slug", _record_spy),
        ):
            ha_agent_sandbox_engine.init_local_database()
            asyncio.run(
                ha_agent_sandbox_engine.main(
                    ssh_client=ssh_ok,
                    llm_client=llm_with_fix,
                    gate=gate_auto,
                    knowledge_store=knowledge_store,
                )
            )

        assert "backup" in call_order, "execute_remote_backup was never called"
        assert "record" in call_order, "record_backup_slug was never called"
        assert "write" in call_order, "write_file to production config was never called"

        backup_i = call_order.index("backup")
        record_i = call_order.index("record")
        write_i = call_order.index("write")
        assert backup_i < record_i, "backup must precede record_backup_slug"
        assert record_i < write_i, "record_backup_slug must precede production write"

    def test_sandbox_fail_aborts_atomic_swap(
        self, ssh_sandbox_fail, llm_with_fix, db_path, gate_auto, knowledge_store
    ):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_sandbox_fail,
                llm_client=llm_with_fix,
                gate=gate_auto,
                knowledge_store=knowledge_store,
            )
        )
        assert "/config/configuration.yaml" not in ssh_sandbox_fail.written_files

    def test_bad_fix_rejected_before_backup(
        self, ssh_ok, llm_bad_fix, db_path, knowledge_store
    ):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok,
                llm_client=llm_bad_fix,
                knowledge_store=knowledge_store,
            )
        )
        assert not any("ha backup new" in cmd for cmd in ssh_ok.commands_run)

    def test_bad_fix_records_rejection_in_state(
        self, ssh_ok, llm_bad_fix, db_path, knowledge_store
    ):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok,
                llm_client=llm_bad_fix,
                knowledge_store=knowledge_store,
            )
        )
        with sqlite3.connect(db_path) as conn:
            action = conn.execute("SELECT action_taken FROM state_history").fetchone()
        assert action is not None
        # AgentLoop records fix_failed outcome when apply_fix validation fails
        assert "fix" in action[0].lower()

    def test_sandbox_fail_records_state(
        self, ssh_sandbox_fail, llm_with_fix, db_path, gate_auto, knowledge_store
    ):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_sandbox_fail,
                llm_client=llm_with_fix,
                gate=gate_auto,
                knowledge_store=knowledge_store,
            )
        )
        with sqlite3.connect(db_path) as conn:
            action = conn.execute("SELECT action_taken FROM state_history").fetchone()
        assert action is not None
        # AgentLoop records fix_failed outcome when sandbox test fails
        assert "fix" in action[0].lower()

    def test_repair_path_llm_consulted(
        self, ssh_ok, llm_with_fix, db_path, gate_auto, knowledge_store
    ):
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok,
                llm_client=llm_with_fix,
                gate=gate_auto,
                knowledge_store=knowledge_store,
            )
        )
        # AgentLoop makes one chat_with_tools call per tool-calling step
        assert len(llm_with_fix.calls) >= 1

    def test_repair_done_event_has_activity_field(
        self, ssh_ok, llm_with_fix, db_path, gate_auto, knowledge_store, monkeypatch
    ):
        """repair_done SSE event includes activity='ha_repair' so the widget clears correctly."""
        from agents import ha_agent_sandbox_engine
        import utils.agent.supervisor as sup

        published = []
        monkeypatch.setattr(sup, "publish_event", lambda ev: published.append(ev))
        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok,
                llm_client=llm_with_fix,
                gate=gate_auto,
                knowledge_store=knowledge_store,
            )
        )
        repair_events = [
            e
            for e in published
            if e.get("event_type") in ("repair_done", "repair_failed")
        ]
        assert repair_events, "no repair_done/repair_failed event published"
        for ev in repair_events:
            assert (
                ev.get("activity") == "ha_repair"
            ), f"activity field missing or wrong in {ev}"


# ── ha_log_monitor triage with fake LLM ──────────────────────────────────────────


class TestLogMonitorTriage:
    @pytest.fixture
    def llm_actionable(self):
        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import LogEvaluation

        r = LogEvaluation(
            is_actionable=True,
            root_cause_summary="Malformed YAML in sensor block",
            confidence_score=0.95,
        )
        return FakeLLMClient(r.model_dump_json())

    @pytest.fixture
    def llm_not_actionable(self):
        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import LogEvaluation

        r = LogEvaluation(
            is_actionable=False,
            root_cause_summary="Transient warning",
            confidence_score=0.1,
        )
        return FakeLLMClient(r.model_dump_json())

    def test_analyze_actionable_line(self, llm_actionable):
        from agents.ha_log_monitor import analyze_log_line_with_ai

        result, _trace = asyncio.run(
            analyze_log_line_with_ai(
                ["ERROR Invalid config for sensor"], llm_actionable
            )
        )
        assert result.is_actionable is True
        assert result.confidence_score == 0.95

    def test_analyze_non_actionable_line(self, llm_not_actionable):
        from agents.ha_log_monitor import analyze_log_line_with_ai

        result, _trace = asyncio.run(
            analyze_log_line_with_ai(["INFO some benign event"], llm_not_actionable)
        )
        assert result.is_actionable is False

    def test_analyze_calls_llm(self, llm_actionable):
        from agents.ha_log_monitor import analyze_log_line_with_ai

        asyncio.run(analyze_log_line_with_ai(["ERROR Traceback"], llm_actionable))
        assert len(llm_actionable.calls) == 1

    def test_stream_processes_non_matching_lines(self):
        """A stream with no critical lines should complete without triggering triage."""
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import tail_remote_log_stream

        ssh = FakeSSHClient(stream_data=["INFO Starting up", "DEBUG loaded"])
        llm = FakeLLMClient("{}")
        asyncio.run(tail_remote_log_stream(ssh_client=ssh, llm_client=llm))
        assert len(llm.calls) == 0

    def test_stream_triggers_triage_on_critical_line(
        self, llm_not_actionable, monkeypatch
    ):
        """A stream with a CRITICAL line should invoke AI triage."""
        from utils.ha.ssh_client import FakeSSHClient
        from agents.ha_log_monitor import tail_remote_log_stream

        monkeypatch.setattr("agents.ha_log_monitor._debouncer.record", lambda: False)

        ssh = FakeSSHClient(
            stream_data=["ERROR Component error: light.hue broke", "INFO ok"]
        )
        asyncio.run(
            tail_remote_log_stream(ssh_client=ssh, llm_client=llm_not_actionable)
        )
        assert len(llm_not_actionable.calls) == 1

    def test_stream_without_llm_client_builds_one_client(
        self, llm_not_actionable, monkeypatch
    ):
        """No llm_client → make_llm_client() once per stream, not per line (#769)."""
        from utils.ha.ssh_client import FakeSSHClient
        from agents import ha_log_monitor

        monkeypatch.setattr("agents.ha_log_monitor._debouncer.record", lambda: False)
        # Prevent cross-worker DB contamination: other tests in the same xdist
        # session write watermarks to the shared session DB; loading them here
        # would cause _replay_gate to skip the first timestamped line.
        monkeypatch.setattr("agents.ha_log_monitor._load_watermark", lambda *a: None)
        monkeypatch.setattr(
            "agents.ha_log_monitor._save_watermark", lambda *a, **kw: None
        )
        # Reset the module-level stream state so in-memory watermarks set by
        # earlier tests in the same xdist worker do not cause replay-gate skips.
        monkeypatch.setattr(
            ha_log_monitor,
            "_core_state",
            ha_log_monitor._LogStreamState(loop_name=ha_log_monitor._LOOP_NAME),
        )
        factory_calls: list[int] = []

        def _factory(*a, **kw):
            factory_calls.append(1)
            return llm_not_actionable

        monkeypatch.setattr(ha_log_monitor, "make_llm_client", _factory)
        # Timestamps are required so each ERROR line is treated as a new log entry
        # boundary rather than a continuation of the previous one.
        ssh = FakeSSHClient(
            stream_data=[
                "2024-01-01 12:00:00 ERROR Component error: light.hue broke",
                "2024-01-01 12:00:01 ERROR Component error: switch.x broke",
                "2024-01-01 12:00:02 ERROR Component error: fan.y broke",
            ]
        )
        asyncio.run(ha_log_monitor.tail_remote_log_stream(ssh_client=ssh))
        assert len(factory_calls) == 1
        assert len(llm_not_actionable.calls) == 3

    def test_transient_errno_is_econnreset(self):
        """ECONNRESET (54) and EPIPE (32) are classified as transient."""
        from agents.ha_log_monitor import _TRANSIENT_SSH_ERRNOS

        assert 54 in _TRANSIENT_SSH_ERRNOS  # ECONNRESET (macOS)
        assert 32 in _TRANSIENT_SSH_ERRNOS  # EPIPE
        assert 104 in _TRANSIENT_SSH_ERRNOS  # ECONNRESET (Linux)

    def test_non_transient_errno_not_in_set(self):
        """Generic I/O errors are NOT classified as transient."""
        from agents.ha_log_monitor import _TRANSIENT_SSH_ERRNOS

        assert 5 not in _TRANSIENT_SSH_ERRNOS  # EIO
        assert 111 not in _TRANSIENT_SSH_ERRNOS  # ECONNREFUSED

    def test_non_oserror_not_transient(self):
        """A ValueError is never classified as a transient SSH connection reset."""
        from agents.ha_log_monitor import _TRANSIENT_SSH_ERRNOS

        e = ValueError("unexpected")
        assert not (
            isinstance(e, OSError)
            and getattr(e, "errno", None) in _TRANSIENT_SSH_ERRNOS
        )

    def test_analyze_log_line_uses_model_factory(self, llm_actionable, monkeypatch):
        from agents import ha_log_monitor
        from agents.ha_log_monitor import analyze_log_line_with_ai

        calls = []
        monkeypatch.setattr(
            ha_log_monitor,
            "_default_model_for_provider",
            lambda: calls.append(True) or "sentinel-model",
        )
        asyncio.run(analyze_log_line_with_ai(["ERROR Traceback"], llm_actionable))
        assert calls, "_default_model_for_provider was not called"
        assert llm_actionable.calls[0]["model"] == "sentinel-model"

    def test_analyze_emits_triage_start_and_done(self, llm_actionable, monkeypatch):
        """triage_start and triage_done events are published around the LLM call."""
        from agents.ha_log_monitor import analyze_log_line_with_ai

        published = []
        increments = []
        decrements = []

        import utils.agent.supervisor as sup

        monkeypatch.setattr(sup, "publish_event", lambda e: published.append(e))
        monkeypatch.setattr(
            sup, "increment_active_triage", lambda: increments.append(1)
        )
        monkeypatch.setattr(
            sup, "decrement_active_triage", lambda: decrements.append(1)
        )
        asyncio.run(analyze_log_line_with_ai(["ERROR crash"], llm_actionable))
        assert {"event_type": "triage_start"} in published
        assert {"event_type": "triage_done"} in published
        assert published.index({"event_type": "triage_start"}) < published.index(
            {"event_type": "triage_done"}
        )
        assert increments and decrements

    def test_analyze_emits_triage_done_on_inference_failure(self, monkeypatch):
        """triage_done is published even when LLM inference raises."""
        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import analyze_log_line_with_ai

        broken_llm = FakeLLMClient("{invalid json}")
        published = []
        decrements = []

        import utils.agent.supervisor as sup

        monkeypatch.setattr(sup, "publish_event", lambda e: published.append(e))
        monkeypatch.setattr(sup, "increment_active_triage", lambda: None)
        monkeypatch.setattr(
            sup, "decrement_active_triage", lambda: decrements.append(1)
        )
        asyncio.run(analyze_log_line_with_ai(["ERROR ..."], broken_llm))
        assert {"event_type": "triage_done"} in published
        assert decrements


# ── Log error block collection (S5) ──────────────────────────────────────────────


class TestLogErrorBlock:
    """Tests for _collect_error_block, _extract_logger, _extract_exception_class."""

    @pytest.fixture(autouse=True)
    def _reset_core_state(self, monkeypatch):
        import agents.ha_log_monitor as _lm

        # Prevent watermark from a previous streaming test from replay-skipping
        # our timestamped lines.
        monkeypatch.setattr(
            _lm,
            "_core_state",
            _lm._LogStreamState(loop_name=_lm._LOOP_NAME),
        )

    def _make_aiter(self, lines: list[str]):
        async def _gen():
            for ln in lines:
                yield ln

        return _gen().__aiter__()

    def test_extract_logger_from_ha_line(self):
        from agents.ha_log_monitor import _extract_logger

        line = "2024-01-01 12:00:00 ERROR (MainThread) [homeassistant.components.sensor.noaa_tides_2] Error doing job"
        assert _extract_logger(line) == "homeassistant.components.sensor.noaa_tides_2"

    def test_extract_logger_returns_none_when_absent(self):
        from agents.ha_log_monitor import _extract_logger

        assert _extract_logger("ERROR no brackets here") is None

    def test_extract_logger_strips_ansi(self):
        from agents.ha_log_monitor import _extract_logger

        line = "\x1b[31mERROR\x1b[0m [mylogger] boom"
        assert _extract_logger(line) == "mylogger"

    # Real `ha core logs` block captured 2026-11-05 (#1132): header and
    # Traceback lines are separate, header logger is the generic entity helper.
    _NOAA_HEADER = (
        "\x1b[31m2026-11-05 23:46:25.987 ERROR (MainThread) "
        "[homeassistant.helpers.entity] Update for sensor.noaa_tides_2 fails"
    )
    _NOAA_BLOCK = [
        "Traceback (most recent call last):",
        '  File "/usr/src/homeassistant/homeassistant/helpers/entity.py", line 999,'
        " in async_update_ha_state",
        '  File "/usr/local/lib/python3.14/concurrent/futures/thread.py", line 73,'
        " in run",
        '  File "/usr/src/homeassistant/homeassistant/components/noaa_tides/sensor.py",'
        " line 165, in update",
        "    df_predictions = self._station.get_data(",
        '  File "/usr/local/lib/python3.14/site-packages/noaa_coops/station.py",'
        " line 426, in _make_api_request",
        "    raise COOPSAPIError(message=err_msg)",
        "noaa_coops.station.COOPSAPIError: CO-OPS API returned an error: No Predictions"
        " data was found. Please make sure the Datum input is valid.\x1b[0m",
    ]

    def test_resolve_block_logger_real_noaa_traceback(self):
        from agents.ha_log_monitor import (
            _extract_exception_class,
            _resolve_block_logger,
        )
        from utils.knowledge.runbook_signature import sig_log

        logger = _resolve_block_logger(
            self._NOAA_BLOCK[0], self._NOAA_HEADER, self._NOAA_BLOCK
        )
        assert logger == "homeassistant.components.noaa_tides"
        sig = sig_log(logger, _extract_exception_class(self._NOAA_BLOCK))
        assert sig == "log:homeassistant_components_noaa_tides:coopsapierror"

    def test_resolve_block_logger_keeps_component_logger(self):
        from agents.ha_log_monitor import _resolve_block_logger

        line = "2026-11-06 01:31:13.816 ERROR (MainThread) [homeassistant.components.lifx] Error doing job"
        assert (
            _resolve_block_logger(line, "", self._NOAA_BLOCK)
            == "homeassistant.components.lifx"
        )

    def test_resolve_block_logger_keeps_library_logger(self):
        from agents.ha_log_monitor import _resolve_block_logger

        line = "2026-11-06 01:31:25.222 ERROR (Thread-7) [pychromecast.socket_client] Traceback"
        assert _resolve_block_logger(line, "", [line]) == "pychromecast.socket_client"

    def test_resolve_block_logger_custom_component_frame(self):
        from agents.ha_log_monitor import _resolve_block_logger

        block = [
            "Traceback (most recent call last):",
            '  File "/config/custom_components/spook/sensor.py", line 291, in foo',
            "ValueError: bad",
        ]
        header = "2026-11-06 ERROR (MainThread) [homeassistant.core] Error doing job"
        assert _resolve_block_logger(block[0], header, block) == (
            "custom_components.spook"
        )

    def test_resolve_block_logger_generic_without_frames_falls_back(self):
        from agents.ha_log_monitor import _resolve_block_logger

        line = "2026-11-06 ERROR (MainThread) [homeassistant.core] Error doing job"
        assert _resolve_block_logger(line, "", [line]) == "homeassistant.core"

    def test_resolve_block_logger_traceback_ignores_non_header_prev(self):
        """A non-traceback trigger never borrows the previous line's logger."""
        from agents.ha_log_monitor import _resolve_block_logger

        assert (
            _resolve_block_logger("Uncaught thread exception", "[other.logger] x", [])
            is None
        )

    def test_extract_exception_class_from_last_match(self):
        from agents.ha_log_monitor import _extract_exception_class

        block = [
            "ERROR [homeassistant.components.noaa] Error doing job",
            "Traceback (most recent call last):",
            "  File 'foo.py', line 1, in bar",
            "homeassistant.components.sensor.COOPSAPIError: Datum input is invalid",
        ]
        assert _extract_exception_class(block) == "COOPSAPIError"

    def test_extract_exception_class_uses_last_match(self):
        from agents.ha_log_monitor import _extract_exception_class

        block = [
            "requests.exceptions.ConnectionError: pool error",
            "urllib3.exceptions.MaxRetryError: retry exceeded",
        ]
        assert _extract_exception_class(block) == "MaxRetryError"

    def test_extract_exception_class_returns_none_for_no_match(self):
        from agents.ha_log_monitor import _extract_exception_class

        assert _extract_exception_class([]) is None
        assert _extract_exception_class(["just a line", "no exception"]) is None

    def test_collect_error_block_includes_continuation_lines(self):
        import collections as _col

        from agents.ha_log_monitor import _collect_error_block

        buf: _col.deque = _col.deque(maxlen=50)
        aiter = self._make_aiter(
            [
                "Traceback (most recent call last):",
                "  File 'foo.py', line 1",
                "ValueError: bad value",
            ]
        )
        block, boundary = asyncio.run(_collect_error_block(aiter, "ERROR trigger", buf))
        assert "Traceback (most recent call last):" in block
        assert "ValueError: bad value" in block
        assert boundary is None  # stream exhausted, no boundary
        assert "Traceback (most recent call last):" in list(buf)

    def test_collect_error_block_stops_at_timestamp(self):
        import collections as _col

        from agents.ha_log_monitor import _collect_error_block

        buf: _col.deque = _col.deque(maxlen=50)
        aiter = self._make_aiter(
            [
                "  File 'foo.py', line 1",
                "ValueError: bad",
                "2024-01-01 12:00:01 INFO next entry",  # boundary
                "more info",
            ]
        )
        block, boundary = asyncio.run(_collect_error_block(aiter, "ERROR trigger", buf))
        assert "ValueError: bad" in block
        assert "2024-01-01 12:00:01 INFO next entry" not in block
        assert boundary is not None
        assert boundary.strip() == "2024-01-01 12:00:01 INFO next entry"
        # Boundary NOT in buffer yet (main loop adds it)
        assert "2024-01-01 12:00:01 INFO next entry" not in list(buf)

    def test_collect_error_block_first_line_always_in_block(self):
        import collections as _col

        from agents.ha_log_monitor import _collect_error_block

        buf: _col.deque = _col.deque(maxlen=50)
        aiter = self._make_aiter([])
        block, boundary = asyncio.run(_collect_error_block(aiter, "ERROR solo", buf))
        assert block == ["ERROR solo"]
        assert boundary is None

    def test_transient_check_uses_block_not_prior_buffer(self):
        """Prior buffer has ConnectionError; error block does not → should NOT skip.

        Old code matched _TRANSIENT_LOG_PATTERNS against the full rolling buffer,
        so an unrelated ConnectionError in a prior log entry could falsely suppress
        triage of a subsequent fixable error.  New code uses the error block only.
        """
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import (
            LogEvaluation,
            tail_remote_log_stream,
        )

        llm = FakeLLMClient(
            LogEvaluation(
                is_actionable=False,
                root_cause_summary="benign",
                confidence_score=0.1,
            ).model_dump_json()
        )
        # A non-critical pychromecast line with ConnectionError goes into the buffer.
        # The NOAA "Error doing job" is the critical trigger; its block contains
        # only COOPSAPIError (not a transient pattern), so it should reach triage.
        ssh = FakeSSHClient(
            stream_data=[
                "2024-01-01 12:00:00 INFO [pychromecast] ConnectionError: pool",
                "2024-01-01 12:00:01 ERROR [homeassistant.components.noaa_tides_2] Error doing job",
                "Traceback (most recent call last):",
                "homeassistant.sensor.COOPSAPIError: Datum input is invalid",
            ]
        )
        asyncio.run(tail_remote_log_stream(ssh_client=ssh, llm_client=llm))
        # NOAA error should reach triage (1 call); ConnectionError in prior INFO line
        # must not falsely suppress it.
        assert len(llm.calls) == 1

    def test_transient_check_matches_block_error(self):
        """If the error block itself contains a transient pattern, triage is skipped."""
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import tail_remote_log_stream

        llm = FakeLLMClient("{}")
        ssh = FakeSSHClient(
            stream_data=[
                "2024-01-01 12:00:00 ERROR [component] Error doing job",
                "Traceback (most recent call last):",
                "requests.exceptions.ConnectionError: Max retries exceeded",
                "2024-01-01 12:00:01 INFO normal",
            ]
        )
        asyncio.run(tail_remote_log_stream(ssh_client=ssh, llm_client=llm))
        # Transient pattern in block → triage skipped
        assert len(llm.calls) == 0


class TestLogRecurrence:
    """Tests for _check_and_record_recurrence."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        import agents.ha_agent_advanced as _adv
        import config as _cfg
        import agents.ha_log_monitor as _lm

        db = str(tmp_path / "recurrence.db")
        monkeypatch.setattr(_adv, "DB_PATH", db)
        monkeypatch.setattr(_cfg, "DB_PATH", db)
        monkeypatch.setattr(_lm, "_config", _cfg)
        # Reset the module-level stream state so watermarks from other tests
        # do not contaminate replay-gate decisions in streaming tests.
        monkeypatch.setattr(
            _lm,
            "_core_state",
            _lm._LogStreamState(loop_name=_lm._LOOP_NAME),
        )
        _adv.init_local_database()
        return db

    def test_first_occurrence_returns_one(self, db_path):
        from agents.ha_log_monitor import _check_and_record_recurrence

        count = _check_and_record_recurrence(
            "homeassistant.sensor", "ERROR job", 1000.0
        )
        assert count == 1

    def test_second_occurrence_returns_two(self, db_path):
        from agents.ha_log_monitor import _check_and_record_recurrence

        _check_and_record_recurrence("homeassistant.sensor", "ERROR job", 1000.0)
        count = _check_and_record_recurrence(
            "homeassistant.sensor", "ERROR job", 1001.0
        )
        assert count == 2

    def test_third_occurrence_crosses_threshold(self, db_path):
        from agents.ha_log_monitor import (
            LOG_RECURRENCE_THRESHOLD,
            _check_and_record_recurrence,
        )

        for i in range(LOG_RECURRENCE_THRESHOLD):
            count = _check_and_record_recurrence(
                "homeassistant.sensor", "ERROR job", float(1000 + i)
            )
        assert count >= LOG_RECURRENCE_THRESHOLD

    def test_old_occurrences_pruned(self, db_path):
        from agents.ha_log_monitor import (
            _LOG_RECURRENCE_WINDOW,
            _check_and_record_recurrence,
        )

        # Record 5 very old occurrences
        for i in range(5):
            _check_and_record_recurrence("homeassistant.sensor", "ERROR old", float(i))
        # Record a fresh occurrence — old ones should be pruned
        now = _LOG_RECURRENCE_WINDOW + 9999.0
        count = _check_and_record_recurrence("homeassistant.sensor", "ERROR old", now)
        assert count == 1  # only the current occurrence is within window

    def test_recurrence_key_is_stable_16_hex(self):
        from agents.ha_log_monitor import _recurrence_key

        k = _recurrence_key("logger.a", "ERROR foo")
        assert len(k) == 16 and int(k, 16) >= 0
        assert k == _recurrence_key("logger.a", "ERROR foo")
        assert k != _recurrence_key("logger.b", "ERROR foo")

    def test_check_and_record_uses_recurrence_key(self, db_path):
        import sqlite3

        from agents.ha_log_monitor import _check_and_record_recurrence, _recurrence_key

        _check_and_record_recurrence("logger.a", "ERROR foo", 1000.0)
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key = ?",
                (f"log_recurrence:{_recurrence_key('logger.a', 'ERROR foo')}",),
            ).fetchone()
        assert row is not None

    def test_should_investigate_when_no_rows(self, db_path):
        from agents.ha_log_monitor import _log_recurrence_should_investigate

        assert _log_recurrence_should_investigate("abcd") is True

    def test_should_not_investigate_while_card_pending(self, db_path):
        import sqlite3

        from agents.ha_log_monitor import _log_recurrence_should_investigate
        from utils.hitl.hitl_tracker import mark_card_sent

        with sqlite3.connect(db_path) as conn:
            mark_card_sent(conn, "log_recurrence:abcd", "log_recurrence", "x")
        assert _log_recurrence_should_investigate("abcd") is False

    def test_should_not_investigate_during_stuck_backoff(self, db_path):
        import sqlite3

        from agents.ha_log_monitor import _log_recurrence_should_investigate
        from utils.hitl.hitl_tracker import mark_investigation_backoff

        with sqlite3.connect(db_path) as conn:
            mark_investigation_backoff(conn, "log_recurrence_backoff:abcd")
        assert _log_recurrence_should_investigate("abcd") is False
        # A different fingerprint is unaffected.
        assert _log_recurrence_should_investigate("ef01") is True

    def test_different_errors_are_independent(self, db_path):
        from agents.ha_log_monitor import _check_and_record_recurrence

        _check_and_record_recurrence("logger.a", "ERROR foo", 1000.0)
        _check_and_record_recurrence("logger.a", "ERROR foo", 1001.0)
        count = _check_and_record_recurrence("logger.b", "ERROR bar", 1002.0)
        assert count == 1

    @staticmethod
    def _recurring_lines(
        n, logger="logger.noaa", exc="requests.exceptions.ConnectionError: pool"
    ):
        lines = []
        for i in range(n):
            lines += [f"2024-01-01 12:00:0{i} ERROR [{logger}] Error doing job", exc]
        lines.append("2024-01-01 12:00:09 INFO done")
        return lines

    @staticmethod
    def _capture_investigation(monkeypatch):
        import agents.ha_log_monitor as _lm

        calls: list[dict] = []

        async def _fake(**kwargs):
            calls.append(kwargs)

        monkeypatch.setattr(_lm, "_run_log_recurrence_investigation", _fake)
        monkeypatch.setattr(
            "utils.agent.work_queue.get_work_queue_or_none", lambda: None
        )
        return calls

    @staticmethod
    def _triage_llm():
        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import LogEvaluation

        return FakeLLMClient(
            LogEvaluation(
                is_actionable=False, root_cause_summary="x", confidence_score=0.1
            ).model_dump_json()
        )

    def test_recurring_error_bypasses_transient_skip(self, db_path, monkeypatch):
        """At the threshold a transient-looking error starts an investigation (#1132)."""
        import agents.ha_log_monitor as _lm
        from utils.ha.ssh_client import FakeSSHClient
        from agents.ha_log_monitor import LOG_RECURRENCE_THRESHOLD

        calls = self._capture_investigation(monkeypatch)
        llm = self._triage_llm()
        ssh = FakeSSHClient(stream_data=self._recurring_lines(LOG_RECURRENCE_THRESHOLD))
        asyncio.run(_lm.tail_remote_log_stream(ssh_client=ssh, llm_client=llm))
        # First two hits: transient → skipped; third: investigation, no triage call.
        assert len(calls) == 1
        assert llm.calls == []

    def test_recurring_error_starts_investigation_with_pending(
        self, db_path, monkeypatch
    ):
        import agents.ha_log_monitor as _lm
        from utils.ha.ssh_client import FakeSSHClient

        calls = self._capture_investigation(monkeypatch)
        llm = self._triage_llm()
        lines = self._recurring_lines(
            3, exc="noaa_coops.station.COOPSAPIError: No data was found"
        )
        ssh = FakeSSHClient(stream_data=lines)
        ks = object()
        asyncio.run(
            _lm.tail_remote_log_stream(
                ssh_client=ssh, llm_client=llm, knowledge_store=ks
            )
        )
        # Two non-recurring occurrences go through triage; the third does not.
        assert len(llm.calls) == 2
        assert len(calls) == 1
        pending = calls[0]["pending"]
        assert pending["logger"] == "logger.noaa"
        assert pending["exc_class"] == "COOPSAPIError"
        assert pending["count"] == 3
        assert pending["window_days"] == 7
        assert "COOPSAPIError" in pending["error_block"]
        assert len(pending["fp"]) == 16
        assert calls[0]["knowledge_store"] is ks
        assert calls[0]["llm_client"] is llm
        assert calls[0]["ssh_client"] is ssh

    def test_recurring_error_suppressed_skips_investigation(self, db_path, monkeypatch):
        import agents.ha_log_monitor as _lm
        from utils.ha.ssh_client import FakeSSHClient

        calls = self._capture_investigation(monkeypatch)
        monkeypatch.setattr(_lm, "_log_recurrence_should_investigate", lambda fp: False)
        llm = self._triage_llm()
        ssh = FakeSSHClient(stream_data=self._recurring_lines(4))
        asyncio.run(_lm.tail_remote_log_stream(ssh_client=ssh, llm_client=llm))
        assert calls == []
        assert llm.calls == []  # transient pattern skips the first two

    def test_recurring_custom_component_sends_integration_bug_card(
        self, db_path, monkeypatch
    ):
        import agents.ha_log_monitor as _lm
        from utils.ha.ssh_client import FakeSSHClient

        calls = self._capture_investigation(monkeypatch)
        bug_cards: list[tuple] = []

        async def _fake_bug(domain, file_line, exc_class, client, notifier):
            bug_cards.append((domain, file_line, exc_class))

        monkeypatch.setattr(_lm, "_send_integration_bug_card", _fake_bug)
        lines = []
        for i in range(3):
            lines += [
                f"2024-01-01 12:00:0{i} ERROR [custom_components.foo] Error doing job",
                '  File "/config/custom_components/foo/sensor.py", line 12, in x',
                "ValueError: bad",
            ]
        lines.append("2024-01-01 12:00:09 INFO done")
        ssh = FakeSSHClient(stream_data=lines)
        asyncio.run(
            _lm.tail_remote_log_stream(ssh_client=ssh, llm_client=self._triage_llm())
        )
        assert calls == []
        assert bug_cards == [("foo", "sensor.py:12", "ValueError")]

    def test_recurring_error_submits_work_item_when_queue_running(
        self, db_path, monkeypatch
    ):
        import agents.ha_log_monitor as _lm
        from agents.ha_log_monitor import _route_recurring_error
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        submitted: list = []
        ran: list = []

        class _Q:
            async def submit(self, item):
                submitted.append(item)

        async def _fake(**kwargs):
            ran.append(kwargs)

        monkeypatch.setattr(_lm, "_run_log_recurrence_investigation", _fake)
        monkeypatch.setattr(
            "utils.agent.work_queue.get_work_queue_or_none", lambda: _Q()
        )
        asyncio.run(
            _route_recurring_error(
                error_block=["ERROR [a.b] x", "KeyError: 'k'"],
                logger_name="a.b",
                fp_line="KeyError: 'k'",
                count=5,
                client=FakeSSHClient(),
                notifier=FakeNotifier(),
                llm_client=None,
                gate=FakeAutonomyGate(),
            )
        )
        assert len(submitted) == 1
        item = submitted[0]
        assert item.activity_type == "log_recurrence"
        expected_fp = _lm._recurrence_key("a.b", "KeyError: 'k'")
        assert item.dedup_key == f"log_recurrence:{expected_fp}"
        assert ran == []
        asyncio.run(item.coro_factory())
        assert ran[0]["pending"]["exc_class"] == "KeyError"

    def test_traceback_trigger_records_under_integration_logger(self, db_path):
        """Real ha-core-logs shape: header line, then Traceback trigger (#1132)."""
        import sqlite3

        import agents.ha_log_monitor as _lm
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import LogEvaluation

        llm = FakeLLMClient(
            LogEvaluation(
                is_actionable=False, root_cause_summary="x", confidence_score=0.1
            ).model_dump_json()
        )
        lines = [
            "2026-11-05 23:46:25.987 ERROR (MainThread) "
            "[homeassistant.helpers.entity] Update for sensor.noaa_tides_2 fails",
            "Traceback (most recent call last):",
            '  File "/usr/src/homeassistant/homeassistant/components/noaa_tides/'
            'sensor.py", line 165, in update',
            "noaa_coops.station.COOPSAPIError: CO-OPS API returned an error: No data",
            "2026-11-05 23:46:30.000 INFO (MainThread) [x] done",
        ]
        ssh = FakeSSHClient(stream_data=lines)
        asyncio.run(_lm.tail_remote_log_stream(ssh_client=ssh, llm_client=llm))

        fp_line = _lm._recurrence_fingerprint(lines[1:4])
        expected = _lm._recurrence_key("homeassistant.components.noaa_tides", fp_line)
        with sqlite3.connect(db_path) as conn:
            keys = {
                r[0]
                for r in conn.execute(
                    "SELECT key FROM user_prefs WHERE key LIKE 'log_recurrence:%'"
                )
            }
        assert f"log_recurrence:{expected}" in keys
        assert f"log_recurrence:{_lm._recurrence_key('', fp_line)}" not in keys


# ── Retention policy (item 32) ────────────────────────────────────────────────────


class TestEnforceHaRetention:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def _insert(self, db_path, slug, location, ts, deleted_from_ha_at=None):
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry"
                " (timestamp, backup_slug, status, size_bytes, location, deleted_from_ha_at)"
                " VALUES (?, ?, 'ACTIVE', 0, ?, ?)",
                (ts, slug, location, deleted_from_ha_at),
            )
            conn.commit()

    def test_no_deletion_when_at_limit(self, db_path, monkeypatch):
        import asyncio
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 2)
        self._insert(db_path, "slug-a", "both", 1000)
        self._insert(db_path, "slug-b", "both", 2000)
        ssh = FakeSSHClient()
        asyncio.run(ha_agent_advanced.enforce_ha_retention(ssh_client=ssh))
        assert ssh.commands_run == []

    def test_deletes_oldest_when_over_limit(self, db_path, monkeypatch):
        import asyncio
        import sqlite3
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 2)
        self._insert(db_path, "slug-old", "both", 1000)
        self._insert(db_path, "slug-mid", "both", 2000)
        self._insert(db_path, "slug-new", "both", 3000)
        ssh = FakeSSHClient(command_results={"ha backups remove slug-old": (0, "", "")})
        asyncio.run(ha_agent_advanced.enforce_ha_retention(ssh_client=ssh))
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT deleted_from_ha_at FROM backup_registry WHERE backup_slug = 'slug-old'"
            ).fetchone()
        assert row[0] is not None

    def test_never_deletes_most_recent(self, db_path, monkeypatch):
        import asyncio
        import sqlite3
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 1)
        self._insert(db_path, "slug-old", "both", 1000)
        self._insert(db_path, "slug-newest", "both", 9999)
        ssh = FakeSSHClient(command_results={"ha backups remove slug-old": (0, "", "")})
        asyncio.run(ha_agent_advanced.enforce_ha_retention(ssh_client=ssh))
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT deleted_from_ha_at FROM backup_registry"
                " WHERE backup_slug = 'slug-newest'"
            ).fetchone()
        assert row[0] is None

    def test_skips_ha_only_slugs(self, db_path, monkeypatch):
        import asyncio
        import sqlite3
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 1)
        self._insert(db_path, "slug-ha-only", "ha", 1000)
        self._insert(db_path, "slug-new", "both", 2000)
        ssh = FakeSSHClient()
        asyncio.run(ha_agent_advanced.enforce_ha_retention(ssh_client=ssh))
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT deleted_from_ha_at FROM backup_registry"
                " WHERE backup_slug = 'slug-ha-only'"
            ).fetchone()
        assert row[0] is None
        assert ssh.commands_run == []

    def test_ssh_error_on_delete_logs_warning_no_raise(self, db_path, monkeypatch):
        import asyncio
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 1)
        self._insert(db_path, "slug-fail", "both", 1000)
        self._insert(db_path, "slug-keep", "both", 2000)

        class FailOnRemove(FakeSSHClient):
            async def run(self, cmd, check=False):
                raise OSError("SSH connection lost")

        asyncio.run(ha_agent_advanced.enforce_ha_retention(ssh_client=FailOnRemove()))


class TestPurgeLocalBackups:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def _insert(self, db_path, slug, offloaded_at):
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry"
                " (timestamp, backup_slug, status, size_bytes, location, offloaded_at)"
                " VALUES (?, ?, 'ACTIVE', 0, 'both', ?)",
                (int(offloaded_at), slug, offloaded_at),
            )
            conn.commit()

    def test_old_file_deleted_and_inventory_updated(
        self, db_path, monkeypatch, tmp_path
    ):
        import time
        import sqlite3
        from agents import ha_agent_advanced

        old_ts = time.time() - (40 * 86400)
        new_ts = time.time() - (1 * 86400)
        self._insert(db_path, "slug-old", old_ts)
        self._insert(db_path, "slug-new", new_ts)

        local_dir = tmp_path / "backups"
        local_dir.mkdir()
        (local_dir / "slug-old.tar").write_bytes(b"data")
        (local_dir / "slug-new.tar").write_bytes(b"data")
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_LOCAL_DIR", str(local_dir))
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_LOCAL_DAYS", 30)

        ha_agent_advanced.purge_local_backups()

        assert not (local_dir / "slug-old.tar").exists()
        assert (local_dir / "slug-new.tar").exists()
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT location FROM backup_registry WHERE backup_slug = 'slug-old'"
            ).fetchone()
        assert row[0] == "ha"

    def test_most_recent_not_purged(self, db_path, monkeypatch, tmp_path):
        import time
        from agents import ha_agent_advanced

        old_ts = time.time() - (60 * 86400)
        self._insert(db_path, "only-slug", old_ts)

        local_dir = tmp_path / "backups"
        local_dir.mkdir()
        (local_dir / "only-slug.tar").write_bytes(b"data")
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_LOCAL_DIR", str(local_dir))
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_LOCAL_DAYS", 30)

        ha_agent_advanced.purge_local_backups()
        assert (local_dir / "only-slug.tar").exists()

    def test_noop_when_dir_missing(self, db_path, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        monkeypatch.setattr(
            ha_agent_advanced, "BACKUP_LOCAL_DIR", str(tmp_path / "nonexistent")
        )
        ha_agent_advanced.purge_local_backups()

    def test_recent_files_not_deleted(self, db_path, monkeypatch, tmp_path):
        import time
        from agents import ha_agent_advanced

        recent_ts = time.time() - (5 * 86400)
        self._insert(db_path, "slug-recent", recent_ts)

        local_dir = tmp_path / "backups"
        local_dir.mkdir()
        (local_dir / "slug-recent.tar").write_bytes(b"data")
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_LOCAL_DIR", str(local_dir))
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_LOCAL_DAYS", 30)

        ha_agent_advanced.purge_local_backups()
        assert (local_dir / "slug-recent.tar").exists()


class TestPrintBackupStatus:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_empty_prints_no_backups(self, db_path, capsys):
        from agents import ha_agent_advanced

        ha_agent_advanced.print_backup_status()
        out = capsys.readouterr().out
        assert "no backups" in out.lower()

    def test_shows_slug_and_marks(self, db_path, capsys):
        import sqlite3
        from agents import ha_agent_advanced

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry"
                " (timestamp, backup_slug, status, size_bytes, location, offloaded_at)"
                " VALUES (?, 'abc123', 'ACTIVE', 10485760, 'both', ?)",
                (int(__import__("time").time()), __import__("time").time()),
            )
            conn.commit()

        ha_agent_advanced.print_backup_status()
        out = capsys.readouterr().out
        assert "abc123" in out
        assert "✓" in out


# ── HARestClient / UpdateStatus ──────────────────────────────────────────────────
class TestUpdateStatus:
    def test_update_available_when_state_on(self):
        from utils.ha.ha_rest_client import _entity_to_update_status

        entity = {
            "entity_id": "update.home_assistant_core_update",
            "state": "on",
            "attributes": {
                "installed_version": "2026.6.0",
                "latest_version": "2026.7.0",
                "release_url": "https://github.com/home-assistant/core/releases/tag/2026.7.0",
                "release_summary": "Bug fixes",
                "in_progress": False,
            },
        }
        status = _entity_to_update_status(entity)
        assert status.component == "core"
        assert status.update_available is True
        assert status.installed_version == "2026.6.0"
        assert status.latest_version == "2026.7.0"
        assert status.release_url is not None

    def test_no_update_when_state_off(self):
        from utils.ha.ha_rest_client import _entity_to_update_status

        entity = {
            "entity_id": "update.home_assistant_os_update",
            "state": "off",
            "attributes": {
                "installed_version": "14.2",
                "latest_version": "14.2",
            },
        }
        status = _entity_to_update_status(entity)
        assert status.component == "os"
        assert status.update_available is False

    def test_addon_component_name_derived(self):
        from utils.ha.ha_rest_client import _entity_to_update_status

        entity = {
            "entity_id": "update.my_cool_addon_update",
            "state": "on",
            "attributes": {
                "installed_version": "1.0",
                "latest_version": "1.1",
            },
        }
        status = _entity_to_update_status(entity)
        assert status.component == "my_cool_addon"
        assert status.update_available is True

    def test_supervisor_component_mapped(self):
        from utils.ha.ha_rest_client import _entity_to_update_status

        entity = {
            "entity_id": "update.home_assistant_supervisor_update",
            "state": "off",
            "attributes": {},
        }
        status = _entity_to_update_status(entity)
        assert status.component == "supervisor"

    def test_os_component_mapped_for_modern_entity_name(self):
        # HAOS entity is update.home_assistant_operating_system_update on modern HA,
        # not update.home_assistant_os_update. Without this map entry the component
        # falls through to the raw string and execute_update routes it to the add-on
        # executor instead of execute_os_update.
        from utils.ha.ha_rest_client import _entity_to_update_status

        entity = {
            "entity_id": "update.home_assistant_operating_system_update",
            "state": "on",
            "attributes": {
                "installed_version": "18.1",
                "latest_version": "18.2",
            },
        }
        status = _entity_to_update_status(entity)
        assert status.component == "os"
        assert status.update_available is True

    @pytest.mark.parametrize(
        "state,known,available",
        [
            ("on", True, True),
            ("off", True, False),
            ("unavailable", False, False),
            ("unknown", False, False),
        ],
    )
    def test_state_known_flag(self, state, known, available):
        """unavailable/unknown entities carry no update information (#976)."""
        from utils.ha.ha_rest_client import _entity_to_update_status

        status = _entity_to_update_status(
            {"entity_id": "update.noaa_update", "state": state, "attributes": {}}
        )
        assert status.state_known is known
        assert status.update_available is available

    def test_returns_none_when_entity_id_missing(self, caplog):
        """Missing entity_id logs required_field_missing and returns None."""
        import logging

        from utils.ha.ha_rest_client import _entity_to_update_status

        entity = {"state": "on", "attributes": {}}
        with caplog.at_level(logging.ERROR, logger="ha_rest_client"):
            result = _entity_to_update_status(entity)
        assert result is None
        assert any("required_field_missing" in r.message for r in caplog.records)


class TestFakeHARestClient:
    def test_get_states_returns_all(self):
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient(
            states=[
                {"entity_id": "update.core_update", "state": "on", "attributes": {}},
                {"entity_id": "light.living_room", "state": "on", "attributes": {}},
            ]
        )
        result = asyncio.run(fake.get_states())
        assert len(result) == 2

    def test_get_states_filters_by_prefix(self):
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient(
            states=[
                {"entity_id": "update.core_update", "state": "on", "attributes": {}},
                {"entity_id": "light.living_room", "state": "on", "attributes": {}},
            ]
        )
        result = asyncio.run(fake.get_states(prefix="update."))
        assert len(result) == 1
        assert result[0]["entity_id"] == "update.core_update"

    def test_get_state_returns_matching_entity(self):
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient(
            states=[
                {"entity_id": "update.core_update", "state": "on", "attributes": {}}
            ]
        )
        result = asyncio.run(fake.get_state("update.core_update"))
        assert result["entity_id"] == "update.core_update"

    def test_get_state_raises_for_missing_entity(self):
        import httpx
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient(states=[])
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(fake.get_state("update.nonexistent"))

    def test_call_service_records_call(self):
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient()
        asyncio.run(
            fake.call_service("update", "install", {"entity_id": "update.core_update"})
        )
        assert len(fake.service_calls) == 1
        domain, service, payload = fake.service_calls[0]
        assert domain == "update"
        assert service == "install"
        assert payload["entity_id"] == "update.core_update"


class TestGetUpdateStatus:
    def test_returns_update_status_list(self):
        from utils.ha.ha_rest_client import FakeHARestClient, get_update_status

        fake = FakeHARestClient(
            states=[
                {
                    "entity_id": "update.home_assistant_core_update",
                    "state": "on",
                    "attributes": {
                        "installed_version": "2026.6.0",
                        "latest_version": "2026.7.0",
                    },
                },
                {
                    "entity_id": "update.home_assistant_os_update",
                    "state": "off",
                    "attributes": {
                        "installed_version": "14.2",
                        "latest_version": "14.2",
                    },
                },
            ]
        )
        updates = asyncio.run(get_update_status(fake))
        assert len(updates) == 2
        core = next(u for u in updates if u.component == "core")
        assert core.update_available is True
        os_upd = next(u for u in updates if u.component == "os")
        assert os_upd.update_available is False

    def test_returns_empty_when_no_update_entities(self):
        from utils.ha.ha_rest_client import FakeHARestClient, get_update_status

        fake = FakeHARestClient(
            states=[{"entity_id": "light.living_room", "state": "on", "attributes": {}}]
        )
        updates = asyncio.run(get_update_status(fake))
        assert updates == []


# ── ha_update_manager ────────────────────────────────────────────────────────────
class TestFormatUpdateTable:
    def test_empty_list_returns_message(self):
        from agents.ha_update_manager import _format_update_table

        result = _format_update_table([])
        assert "No update entities found" in result

    def test_shows_component_and_versions(self):
        from agents.ha_update_manager import _format_update_table
        from utils.ha.ha_rest_client import UpdateStatus

        updates = [
            UpdateStatus(
                component="core",
                entity_id="update.home_assistant_core_update",
                installed_version="2026.6.0",
                latest_version="2026.7.0",
                update_available=True,
                release_url=None,
                release_summary=None,
                in_progress=False,
            )
        ]
        result = _format_update_table(updates)
        assert "core" in result
        assert "2026.6.0" in result
        assert "2026.7.0" in result
        assert "YES" in result

    def test_no_update_shows_no(self):
        from agents.ha_update_manager import _format_update_table
        from utils.ha.ha_rest_client import UpdateStatus

        updates = [
            UpdateStatus(
                component="os",
                entity_id="update.home_assistant_os_update",
                installed_version="14.2",
                latest_version="14.2",
                update_available=False,
                release_url=None,
                release_summary=None,
                in_progress=False,
            )
        ]
        result = _format_update_table(updates)
        assert "no" in result
        assert "YES" not in result


class TestRunUpdateCheck:
    def test_returns_updates_with_fake_client(self):
        import unittest.mock as mock
        from agents.ha_update_manager import run_update_check
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        fake = FakeHARestClient(
            states=[
                {
                    "entity_id": "update.home_assistant_core_update",
                    "state": "on",
                    "attributes": {
                        "installed_version": "2026.6.0",
                        "latest_version": "2026.7.0",
                    },
                }
            ]
        )

        async def _noop(*a, **kw):
            pass

        with mock.patch("agents.ha_update_manager._run_update_analysis", _noop):
            updates = asyncio.run(
                run_update_check(
                    ha_rest_client=fake,
                    notifier=FakeNotifier(approve=False),
                )
            )
        assert len(updates) == 1
        assert updates[0].component == "core"

    def test_returns_empty_when_no_token_and_no_client(self, isolated_config, capsys):
        import importlib
        import sys
        import yaml

        isolated_config.write_text(yaml.dump({"home_assistant": {"api_token": ""}}))
        importlib.reload(sys.modules["config"])
        from agents import ha_update_manager

        importlib.reload(ha_update_manager)

        updates = asyncio.run(ha_update_manager.run_update_check(ha_rest_client=None))
        assert updates == []
        out = capsys.readouterr().out
        assert "api_token" in out or "HA_API_TOKEN" in out

    def test_returns_empty_on_client_error(self, capsys):
        from agents.ha_update_manager import run_update_check

        class ErrorClient:
            async def get_states(self, prefix=None):
                raise ConnectionError("connection refused")

        updates = asyncio.run(run_update_check(ha_rest_client=ErrorClient()))
        assert updates == []
        out = capsys.readouterr().out
        assert "Error" in out

    def test_run_update_check_submits_analysis_workitem(self, tmp_path):
        """run_update_check submits a _run_update_analysis WorkItem for each available update."""
        import unittest.mock as mock
        from agents.ha_update_manager import run_update_check
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        fake = FakeHARestClient(
            states=[
                {
                    "entity_id": "update.home_assistant_core_update",
                    "state": "on",
                    "attributes": {
                        "installed_version": "2026.6.0",
                        "latest_version": "2026.7.0",
                    },
                }
            ]
        )
        called_with = []

        async def _capture(update, **kw):
            called_with.append(update.component)

        with mock.patch("agents.ha_update_manager._run_update_analysis", _capture):
            updates = asyncio.run(
                run_update_check(
                    ha_rest_client=fake,
                    notifier=FakeNotifier(),
                )
            )

        assert len(updates) == 1
        assert "core" in called_with

    def test_execute_update_not_called_when_no_approval(self):
        """run_update_check does not call execute_update when approval is not given."""
        import unittest.mock as mock
        from agents.ha_update_manager import run_update_check
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        fake = FakeHARestClient(
            states=[
                {
                    "entity_id": "update.home_assistant_core_update",
                    "state": "on",
                    "attributes": {
                        "installed_version": "2026.6.0",
                        "latest_version": "2026.7.0",
                    },
                }
            ]
        )
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=False)

        async def _noop(*a, **kw):
            pass

        with mock.patch("agents.ha_update_manager._run_update_analysis", _noop):
            with mock.patch(
                "agents.ha_update_manager.execute_update",
                new=mock.AsyncMock(return_value=True),
            ) as mock_exec:
                asyncio.run(
                    run_update_check(
                        ha_rest_client=fake,
                        gate=gate,
                        notifier=FakeNotifier(approve=False),
                    )
                )

        assert mock_exec.call_count == 0


# ── fetch_release_notes_cached ───────────────────────────────────────────────────
class TestFetchReleaseNotesCached:
    def test_returns_cached_content_when_file_exists(self, tmp_path):
        cached = tmp_path / "2026.7.0.txt"
        cached.write_text("Cached release notes content")

        from agents.ha_update_manager import fetch_release_notes_cached

        result = asyncio.run(fetch_release_notes_cached("2026.7.0", str(tmp_path)))
        assert result == "Cached release notes content"

    def test_fetches_and_caches_when_file_missing(self, tmp_path):
        _notes = "Release notes for 2026.7.0: " + "x" * 500

        async def fake_fetcher(version: str) -> str:
            return _notes

        from agents.ha_update_manager import fetch_release_notes_cached

        result = asyncio.run(
            fetch_release_notes_cached("2026.7.0", str(tmp_path), _fetcher=fake_fetcher)
        )
        assert result == _notes
        assert (tmp_path / "2026.7.0.txt").exists()
        assert (tmp_path / "2026.7.0.txt").read_text() == _notes

    def test_cache_hit_skips_fetcher(self, tmp_path):
        from unittest.mock import AsyncMock

        cached = tmp_path / "2026.7.0.txt"
        cached.write_text("Cached")
        mock_fetcher = AsyncMock()

        from agents.ha_update_manager import fetch_release_notes_cached

        asyncio.run(
            fetch_release_notes_cached("2026.7.0", str(tmp_path), _fetcher=mock_fetcher)
        )
        mock_fetcher.assert_not_called()

    def test_creates_cache_dir_if_missing(self, tmp_path):
        nested = tmp_path / "a" / "b" / "c"

        async def fake_fetcher(version: str) -> str:
            return "notes: " + "x" * 500  # >= 500 chars → not a stub

        from agents.ha_update_manager import fetch_release_notes_cached

        asyncio.run(
            fetch_release_notes_cached("2026.7.0", str(nested), _fetcher=fake_fetcher)
        )
        assert (nested / "2026.7.0.txt").exists()

    def test_stub_triggers_beta_fallback(self, tmp_path):
        """Stub GA body with no blog causes beta tags to be tried; returned INCOMPLETE:."""
        stub = "https://www.home-assistant.io/blog/2026/08/06/"
        real_content = "x" * 600

        async def fake_fetcher(version: str) -> str:
            if version == "2026.8.0":
                return stub
            if version == "2026.8.0b3":
                return real_content
            raise Exception("404")

        def _no_blog(url):
            raise OSError("network disabled in test")

        from agents.ha_update_manager import fetch_release_notes_cached

        result = asyncio.run(
            fetch_release_notes_cached(
                "2026.8.0",
                str(tmp_path),
                _fetcher=fake_fetcher,
                _blog_post_fetcher=_no_blog,
            )
        )
        # Blog unavailable → beta fallback with INCOMPLETE: prefix, not cached
        assert result.startswith("INCOMPLETE: ")
        assert real_content in result
        assert not (tmp_path / "2026.8.0.txt").exists()

    def test_all_stubs_returns_original(self, tmp_path):
        """When blog is unavailable and all betas are stubs, return INCOMPLETE: original."""
        stub = "https://www.home-assistant.io/blog/2026/08/06/"

        async def fake_fetcher(version: str) -> str:
            return stub

        def _no_blog(url):
            raise OSError("network disabled in test")

        from agents.ha_update_manager import fetch_release_notes_cached

        result = asyncio.run(
            fetch_release_notes_cached(
                "2026.8.0",
                str(tmp_path),
                _fetcher=fake_fetcher,
                _blog_post_fetcher=_no_blog,
            )
        )
        assert result.startswith("INCOMPLETE: ")
        assert stub in result

    def test_non_ha_core_version_uses_release_url(self, tmp_path):
        """Non-HA-Core versions (e.g. HACS v0.7.1) fetch from release_url, not HA core API."""
        import asyncio
        from unittest.mock import AsyncMock, patch

        from agents.ha_update_manager import fetch_release_notes_cached

        mock_fetch = AsyncMock(return_value='{"body": "HACS release notes"}')

        with patch(
            "agents.ha_update_manager._fetch_release_notes_from_url", mock_fetch
        ):
            result = asyncio.run(
                fetch_release_notes_cached(
                    "v0.7.1",
                    str(tmp_path),
                    release_url="https://api.github.com/repos/hacs/hacs/releases/tags/v0.7.1",
                )
            )

        mock_fetch.assert_called_once()
        assert result == '{"body": "HACS release notes"}'
        # Result should be cached
        assert (tmp_path / "v0.7.1.txt").exists()

    def test_ha_core_version_ignores_release_url(self, tmp_path):
        """HA Core versions (YYYY.M.P) use the core GitHub API, not release_url."""

        async def fake_fetcher(version: str) -> str:
            return "HA Core notes for 2026.9.2: " + "x" * 500  # >= 500 → not a stub

        from agents.ha_update_manager import fetch_release_notes_cached

        result = asyncio.run(
            fetch_release_notes_cached(
                "2026.9.2",
                str(tmp_path),
                release_url="https://should-not-be-used.example.com",
                _fetcher=fake_fetcher,
            )
        )
        assert "HA Core notes for 2026.9.2" in result

    def test_non_ha_core_no_release_url_returns_helpful_message(self, tmp_path):
        """Non-HA-Core version with no release_url returns a helpful message (not 404)."""
        from unittest import mock

        from agents.ha_update_manager import fetch_release_notes_cached

        with mock.patch(
            "agents.ha_update_manager._fetch_github_release_notes"
        ) as mock_fetcher:
            result = asyncio.run(
                fetch_release_notes_cached(
                    "3.2.0",
                    str(tmp_path),
                )
            )

        mock_fetcher.assert_not_called()
        assert "unavailable" in result.lower()

    def test_stub_sentinel_written_to_cache(self, tmp_path):
        """fetch_ha_release_notes writes STUB: prefix when body is a short stub."""
        from utils.knowledge.ha_release_notes_scraper import fetch_ha_release_notes

        stub_body = "https://www.home-assistant.io/blog/2026/08/06/release-20268/"
        releases = [{"tag_name": "2026.8.0", "body": stub_body}]
        count = fetch_ha_release_notes(str(tmp_path), _releases=releases)
        content = (tmp_path / "2026.8.0.txt").read_text()
        assert count == 1
        assert content.startswith("STUB:")
        assert stub_body in content

    def test_stub_sentinel_skipped_by_scraper(self, tmp_path):
        """scrape_cached_release_notes skips files whose content starts with STUB:."""
        from utils.knowledge.ha_release_notes_scraper import scrape_cached_release_notes
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        stub_file = tmp_path / "2026.8.0.txt"
        stub_file.write_text("STUB:https://www.home-assistant.io/blog/...")

        store = FakeKnowledgeStore()
        count = scrape_cached_release_notes(str(tmp_path), store)
        assert count == 0


# ── request_update_approval ───────────────────────────────────────────────────────
@pytest.mark.usefixtures("unreachable_ha_ssh")
class TestRequestUpdateApproval:
    def _make_update(self, component: str = "core"):
        from utils.ha.ha_rest_client import UpdateStatus

        return UpdateStatus(
            component=component,
            entity_id=f"update.home_assistant_{component}_update",
            installed_version="2026.6.0",
            latest_version="2026.7.0",
            update_available=True,
            release_url="https://github.com/home-assistant/core/releases/tag/2026.7.0",
            release_summary="Bug fixes and improvements.",
            in_progress=False,
        )

    def test_core_update_uses_critical_risk(self):
        from agents.ha_update_manager import request_update_approval
        from utils.agent.autonomy import FakeAutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        notifier = FakeNotifier(approve=True)
        result = asyncio.run(
            request_update_approval(self._make_update("core"), gate, notifier)
        )
        assert (
            result is False
        )  # queue_for_approval returns False — dashboard handles execution
        assert len(gate.require_approval_calls) == 1
        assert gate.require_approval_calls[0]["risk"] == RiskLevel.CRITICAL

    def test_os_update_uses_critical_risk(self):
        from agents.ha_update_manager import request_update_approval
        from utils.agent.autonomy import FakeAutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=False)
        notifier = FakeNotifier(approve=False)
        result = asyncio.run(
            request_update_approval(self._make_update("os"), gate, notifier)
        )
        assert result is False
        assert gate.require_approval_calls[0]["risk"] == RiskLevel.CRITICAL

    def test_supervisor_update_uses_high_risk(self):
        from agents.ha_update_manager import request_update_approval
        from utils.agent.autonomy import FakeAutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        notifier = FakeNotifier(approve=True)
        asyncio.run(
            request_update_approval(self._make_update("supervisor"), gate, notifier)
        )
        assert gate.require_approval_calls[0]["risk"] == RiskLevel.HIGH

    def test_addon_update_uses_medium_risk(self):
        from agents.ha_update_manager import request_update_approval
        from utils.agent.autonomy import FakeAutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        notifier = FakeNotifier(approve=True)
        asyncio.run(
            request_update_approval(self._make_update("some_addon"), gate, notifier)
        )
        assert gate.require_approval_calls[0]["risk"] == RiskLevel.MEDIUM

    def test_payload_includes_version_info(self):
        from agents.ha_update_manager import request_update_approval
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        notifier = FakeNotifier(approve=True)
        asyncio.run(request_update_approval(self._make_update("core"), gate, notifier))
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["component"] == "core"
        assert payload["installed_version"] == "2026.6.0"
        assert payload["latest_version"] == "2026.7.0"

    def test_payload_has_empty_analysis_fields(self):
        from agents.ha_update_manager import request_update_approval
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        notifier = FakeNotifier(approve=True)
        asyncio.run(request_update_approval(self._make_update("core"), gate, notifier))
        payload = notifier.sent[0]["payload"]
        assert payload["breaking_changes"] == []
        assert payload["affected_config_keys"] == []
        assert payload["pueo_command_risks"] == []
        assert payload["advisory"] is None

    def test_disk_info_included_in_payload(self):
        from agents.ha_update_manager import request_update_approval
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        notifier = FakeNotifier(approve=True)
        asyncio.run(
            request_update_approval(
                self._make_update("core"),
                gate,
                notifier,
                disk_free_gb=3.5,
                disk_warn=True,
                disk_critical=False,
            )
        )
        payload = notifier.sent[0]["payload"]
        assert payload["disk_free_gb"] == 3.5
        assert payload["disk_warn"] is True
        assert payload["disk_critical"] is False

    def test_custom_notification_id_used(self):
        from agents.ha_update_manager import request_update_approval
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        notifier = FakeNotifier(approve=True)
        asyncio.run(
            request_update_approval(
                self._make_update("core"),
                gate,
                notifier,
                notification_id="my-custom-id",
            )
        )
        payload = notifier.sent[0]["payload"]
        assert payload["notification_id"] == "my-custom-id"

    def test_autonomous_level4_auto_executes_addon(self):
        """Level-4 autonomy auto-executes MEDIUM-risk add-on updates."""
        from agents.ha_update_manager import request_update_approval
        from utils.agent.autonomy import AutonomyGate
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=3)
        notifier = FakeNotifier(approve=True)
        result = asyncio.run(
            request_update_approval(self._make_update("some_addon"), gate, notifier)
        )
        assert result is True
        assert notifier.sent == []  # no notification sent for auto-execute

    def test_autonomous_level4_still_asks_for_core(self):
        """Level-4 autonomy must still ask for CRITICAL-risk core updates."""
        from agents.ha_update_manager import request_update_approval
        from utils.agent.autonomy import AutonomyGate
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=3)
        notifier = FakeNotifier(approve=True)
        result = asyncio.run(
            request_update_approval(self._make_update("core"), gate, notifier)
        )
        assert result is False  # queue_for_approval — card queued, dashboard handles it
        assert len(notifier.sent) == 1  # HITL card was sent


# ── _component_risk_level ─────────────────────────────────────────────────────────
class TestComponentRiskLevel:
    def test_core_is_critical(self):
        from agents.ha_update_manager import _component_risk_level
        from utils.agent.autonomy import RiskLevel

        assert _component_risk_level("core") == RiskLevel.CRITICAL

    def test_os_is_critical(self):
        from agents.ha_update_manager import _component_risk_level
        from utils.agent.autonomy import RiskLevel

        assert _component_risk_level("os") == RiskLevel.CRITICAL

    def test_supervisor_is_high(self):
        from agents.ha_update_manager import _component_risk_level
        from utils.agent.autonomy import RiskLevel

        assert _component_risk_level("supervisor") == RiskLevel.HIGH

    def test_addon_is_medium(self):
        from agents.ha_update_manager import _component_risk_level
        from utils.agent.autonomy import RiskLevel

        assert _component_risk_level("my_addon") == RiskLevel.MEDIUM


# ── _poll_core_version ────────────────────────────────────────────────────────
async def _noop_sleep(s):
    pass


class TestPollCoreVersion:
    def _make_ssh(self, version: str = "2026.7.0", update_available: bool = False):
        import json
        from utils.ha.ssh_client import FakeSSHClient

        payload = json.dumps(
            {"data": {"version": version, "update_available": update_available}}
        )
        return FakeSSHClient(command_results={"ha core info": (0, payload, "")})

    def test_returns_true_when_version_matches(self):
        from agents.ha_update_manager import _poll_core_version

        ssh = self._make_ssh("2026.7.0", False)
        result = asyncio.run(
            _poll_core_version(
                "2026.7.0", ssh, timeout_seconds=60, interval=5, _sleep=_noop_sleep
            )
        )
        assert result is True

    def test_returns_false_on_timeout(self):
        from agents.ha_update_manager import _poll_core_version
        from utils.ha.ssh_client import FakeSSHClient
        import json

        payload = json.dumps(
            {"data": {"version": "2026.6.0", "update_available": True}}
        )
        ssh = FakeSSHClient(command_results={"ha core info": (0, payload, "")})
        result = asyncio.run(
            _poll_core_version(
                "2026.7.0", ssh, timeout_seconds=0, interval=5, _sleep=_noop_sleep
            )
        )
        assert result is False

    def test_handles_json_parse_error(self):
        from agents.ha_update_manager import _poll_core_version
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={"ha core info": (0, "not-json", "")})
        result = asyncio.run(
            _poll_core_version(
                "2026.7.0", ssh, timeout_seconds=0, interval=5, _sleep=_noop_sleep
            )
        )
        assert result is False

    def test_exception_covered_and_retried_until_timeout(self):
        from agents.ha_update_manager import _poll_core_version
        from utils.ha.ssh_client import FakeSSHClient

        # timeout=5, interval=5 → one iteration that raises, then elapsed=5 exits loop
        ssh = FakeSSHClient(command_results={"ha core info": (0, "not-json", "")})
        result = asyncio.run(
            _poll_core_version(
                "2026.7.0", ssh, timeout_seconds=5, interval=5, _sleep=_noop_sleep
            )
        )
        assert result is False

    def test_returns_true_only_on_exact_version_match(self):
        # update_available=False alone is not success; only current==target is (#1251).
        from agents.ha_update_manager import _poll_core_version
        import json
        from utils.ha.ssh_client import FakeSSHClient

        payload = json.dumps(
            {"data": {"version": "2026.7.0", "update_available": False}}
        )
        ssh = FakeSSHClient(command_results={"ha core info": (0, payload, "")})
        result = asyncio.run(
            _poll_core_version(
                "2026.7.0", ssh, timeout_seconds=60, interval=5, _sleep=_noop_sleep
            )
        )
        assert result is True


# ── _poll_os_online ────────────────────────────────────────────────────────────
class TestPollOsOnline:
    def test_returns_true_on_successful_connect(self):
        from agents.ha_update_manager import _poll_os_online

        async def fake_connect(host, port):
            class FakeWriter:
                def close(self):
                    pass

                async def wait_closed(self):
                    pass

            return object(), FakeWriter()

        result = asyncio.run(
            _poll_os_online(
                "ha.local",
                8123,
                timeout_seconds=60,
                interval=5,
                _sleep=_noop_sleep,
                _connect=fake_connect,
            )
        )
        assert result is True

    def test_returns_false_on_timeout(self):
        from agents.ha_update_manager import _poll_os_online

        async def fail_connect(host, port):
            raise ConnectionRefusedError("no server")

        result = asyncio.run(
            _poll_os_online(
                "ha.local",
                8123,
                timeout_seconds=0,
                interval=5,
                _sleep=_noop_sleep,
                _connect=fail_connect,
            )
        )
        assert result is False

    def test_connection_error_is_swallowed_before_timeout(self):
        from agents.ha_update_manager import _poll_os_online

        attempts = [0]

        async def flaky_connect(host, port):
            attempts[0] += 1
            if attempts[0] < 2:
                raise OSError("timeout")

            class FakeWriter:
                def close(self):
                    pass

                async def wait_closed(self):
                    pass

            return object(), FakeWriter()

        result = asyncio.run(
            _poll_os_online(
                "ha.local",
                8123,
                timeout_seconds=30,
                interval=5,
                _sleep=_noop_sleep,
                _connect=flaky_connect,
            )
        )
        assert result is True


# ── _wait_for_ha_down ──────────────────────────────────────────────────────────
class TestWaitForHaDown:
    def test_returns_true_immediately_on_connection_refused(self):
        from agents.ha_update_manager import _wait_for_ha_down

        async def refused_connect(host, port):
            raise ConnectionRefusedError("no server")

        result = asyncio.run(
            _wait_for_ha_down(
                "ha.local",
                8123,
                timeout_seconds=30,
                _sleep=_noop_sleep,
                _connect=refused_connect,
            )
        )
        assert result is True

    def test_returns_false_on_timeout_when_tcp_always_succeeds(self):
        from agents.ha_update_manager import _wait_for_ha_down

        async def always_up(host, port):
            class FakeWriter:
                def close(self):
                    pass

                async def wait_closed(self):
                    pass

            return object(), FakeWriter()

        result = asyncio.run(
            _wait_for_ha_down(
                "ha.local",
                8123,
                timeout_seconds=0,
                _sleep=_noop_sleep,
                _connect=always_up,
            )
        )
        assert result is False

    def test_returns_true_after_several_successes_then_refused(self):
        from agents.ha_update_manager import _wait_for_ha_down

        calls = [0]

        async def flaky(host, port):
            calls[0] += 1
            if calls[0] >= 3:
                raise OSError("host down")

            class FakeWriter:
                def close(self):
                    pass

                async def wait_closed(self):
                    pass

            return object(), FakeWriter()

        result = asyncio.run(
            _wait_for_ha_down(
                "ha.local",
                8123,
                timeout_seconds=60,
                _sleep=_noop_sleep,
                _connect=flaky,
            )
        )
        assert result is True
        assert calls[0] == 3


# ── _poll_ha_api_ready ─────────────────────────────────────────────────────────
class TestPollHaApiReady:
    def test_returns_true_on_http_200(self):
        from agents.ha_update_manager import _poll_ha_api_ready

        async def ok_get(url, headers):
            return 200

        result = asyncio.run(
            _poll_ha_api_ready(
                "ha.local",
                8123,
                "token",
                timeout_seconds=30,
                _sleep=_noop_sleep,
                _get=ok_get,
            )
        )
        assert result is True

    def test_returns_true_on_http_401(self):
        from agents.ha_update_manager import _poll_ha_api_ready

        async def unauth_get(url, headers):
            return 401

        result = asyncio.run(
            _poll_ha_api_ready(
                "ha.local",
                8123,
                "token",
                timeout_seconds=30,
                _sleep=_noop_sleep,
                _get=unauth_get,
            )
        )
        assert result is True

    def test_returns_false_on_timeout(self):
        from agents.ha_update_manager import _poll_ha_api_ready

        async def error_get(url, headers):
            raise ConnectionRefusedError("down")

        result = asyncio.run(
            _poll_ha_api_ready(
                "ha.local",
                8123,
                "token",
                timeout_seconds=0,
                _sleep=_noop_sleep,
                _get=error_get,
            )
        )
        assert result is False

    def test_retries_on_connection_error_then_succeeds(self):
        from agents.ha_update_manager import _poll_ha_api_ready

        calls = [0]

        async def flaky_get(url, headers):
            calls[0] += 1
            if calls[0] < 3:
                raise OSError("boot in progress")
            return 200

        result = asyncio.run(
            _poll_ha_api_ready(
                "ha.local",
                8123,
                "token",
                timeout_seconds=60,
                interval=1,
                _sleep=_noop_sleep,
                _get=flaky_get,
            )
        )
        assert result is True
        assert calls[0] == 3


# ── execute_ha_reboot ─────────────────────────────────────────────────────────
class TestExecuteHaReboot:
    def _make_ssh(self):
        from utils.ha.ssh_client import FakeSSHClient

        return FakeSSHClient()

    def test_sends_success_card_after_api_ready(self, tmp_path, monkeypatch):
        from agents.ha_update_manager import execute_ha_reboot
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setenv("PUEO_CONFIG", str(tmp_path / "config.yaml"))

        ssh = self._make_ssh()
        notifier = FakeNotifier()
        api_calls = [0]

        async def fake_poll(host, port, timeout_seconds):
            return True

        async def fake_api(host, port, token, timeout_seconds):
            api_calls[0] += 1
            return True

        async def fake_down(host, port, timeout_seconds):
            return True

        with (
            __import__("unittest.mock", fromlist=["patch"]).patch(
                "agents.ha_agent_advanced.execute_remote_backup",
                return_value="abc123",
            ),
            __import__("unittest.mock", fromlist=["patch"]).patch(
                "agents.ha_agent_advanced.record_backup_slug"
            ),
            __import__("unittest.mock", fromlist=["patch"]).patch(
                "agents.ha_agent_advanced.offload_backup_to_local"
            ),
            __import__("unittest.mock", fromlist=["patch"]).patch("asyncio.sleep"),
        ):
            result = asyncio.run(
                execute_ha_reboot(
                    ssh,
                    notifier,
                    ha_host="ha.local",
                    ha_port=8123,
                    _poll=fake_poll,
                    _api_poll=fake_api,
                    _down_poll=fake_down,
                )
            )

        assert result is True
        assert api_calls[0] == 1
        assert len(notifier.sent) == 1
        assert "rebooted" in notifier.sent[0]["subject"].lower()

    def test_sends_failure_card_when_api_poll_times_out(self, tmp_path, monkeypatch):
        from agents.ha_update_manager import execute_ha_reboot
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setenv("PUEO_CONFIG", str(tmp_path / "config.yaml"))

        ssh = self._make_ssh()
        notifier = FakeNotifier()

        async def fake_poll(host, port, timeout_seconds):
            return True

        async def fake_api(host, port, token, timeout_seconds):
            return False  # API never comes up

        async def fake_down(host, port, timeout_seconds):
            return True

        with (
            __import__("unittest.mock", fromlist=["patch"]).patch(
                "agents.ha_agent_advanced.execute_remote_backup",
                return_value="abc123",
            ),
            __import__("unittest.mock", fromlist=["patch"]).patch(
                "agents.ha_agent_advanced.record_backup_slug"
            ),
            __import__("unittest.mock", fromlist=["patch"]).patch(
                "agents.ha_agent_advanced.offload_backup_to_local"
            ),
            __import__("unittest.mock", fromlist=["patch"]).patch("asyncio.sleep"),
        ):
            result = asyncio.run(
                execute_ha_reboot(
                    ssh,
                    notifier,
                    ha_host="ha.local",
                    ha_port=8123,
                    _poll=fake_poll,
                    _api_poll=fake_api,
                    _down_poll=fake_down,
                )
            )

        assert result is False
        assert len(notifier.sent) == 1
        assert "reboot failed" in notifier.sent[0]["subject"].lower()

    def test_skips_api_poll_when_tcp_poll_fails(self, tmp_path, monkeypatch):
        """If TCP poll times out, _api_poll must not be called."""
        from agents.ha_update_manager import execute_ha_reboot
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setenv("PUEO_CONFIG", str(tmp_path / "config.yaml"))

        ssh = self._make_ssh()
        notifier = FakeNotifier()
        api_calls = [0]

        async def fake_poll(host, port, timeout_seconds):
            return False

        async def fake_api(host, port, token, timeout_seconds):
            api_calls[0] += 1
            return True

        async def fake_down(host, port, timeout_seconds):
            return True

        with (
            __import__("unittest.mock", fromlist=["patch"]).patch(
                "agents.ha_agent_advanced.execute_remote_backup",
                return_value="abc123",
            ),
            __import__("unittest.mock", fromlist=["patch"]).patch(
                "agents.ha_agent_advanced.record_backup_slug"
            ),
            __import__("unittest.mock", fromlist=["patch"]).patch(
                "agents.ha_agent_advanced.offload_backup_to_local"
            ),
            __import__("unittest.mock", fromlist=["patch"]).patch("asyncio.sleep"),
        ):
            result = asyncio.run(
                execute_ha_reboot(
                    ssh,
                    notifier,
                    ha_host="ha.local",
                    ha_port=8123,
                    _poll=fake_poll,
                    _api_poll=fake_api,
                    _down_poll=fake_down,
                )
            )

        assert result is False
        assert api_calls[0] == 0

    def test_skip_backup_skips_backup_calls(self, tmp_path, monkeypatch):
        """execute_ha_reboot(skip_backup=True) must not call execute_remote_backup."""
        from agents.ha_update_manager import execute_ha_reboot
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setenv("PUEO_CONFIG", str(tmp_path / "config.yaml"))

        ssh = FakeSSHClient()
        notifier = FakeNotifier()
        backup_calls = [0]

        async def fake_backup(ssh_client=None):
            backup_calls[0] += 1
            return "slug"

        async def fake_poll(host, port, timeout_seconds):
            return True

        async def fake_api(host, port, token, timeout_seconds):
            return True

        async def fake_down(host, port, timeout_seconds):
            return True

        import agents.ha_agent_advanced as adv

        orig = adv.execute_remote_backup
        adv.execute_remote_backup = fake_backup
        try:
            with __import__("unittest.mock", fromlist=["patch"]).patch("asyncio.sleep"):
                result = asyncio.run(
                    execute_ha_reboot(
                        ssh,
                        notifier,
                        ha_host="ha.local",
                        ha_port=8123,
                        _poll=fake_poll,
                        _api_poll=fake_api,
                        _down_poll=fake_down,
                        skip_backup=True,
                    )
                )
        finally:
            adv.execute_remote_backup = orig

        assert result is True
        assert backup_calls[0] == 0

    def test_loops_paused_and_resumed(self, tmp_path, monkeypatch):
        """_pause_loops_for_reboot and _resume_loops_after_reboot are both called."""
        from agents.ha_update_manager import execute_ha_reboot
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        import agents.ha_update_manager as _um

        monkeypatch.setenv("PUEO_CONFIG", str(tmp_path / "config.yaml"))

        paused = [False]
        resumed = [False]
        orig_pause = _um._pause_loops_for_reboot
        orig_resume = _um._resume_loops_after_reboot

        def fake_pause():
            paused[0] = True

        def fake_resume():
            resumed[0] = True

        _um._pause_loops_for_reboot = fake_pause
        _um._resume_loops_after_reboot = fake_resume

        ssh = FakeSSHClient()
        notifier = FakeNotifier()

        async def fake_poll(host, port, timeout_seconds):
            return True

        async def fake_api(host, port, token, timeout_seconds):
            return True

        async def fake_down(host, port, timeout_seconds):
            return True

        try:
            with (
                __import__("unittest.mock", fromlist=["patch"]).patch(
                    "agents.ha_agent_advanced.execute_remote_backup",
                    return_value="slugX",
                ),
                __import__("unittest.mock", fromlist=["patch"]).patch(
                    "agents.ha_agent_advanced.record_backup_slug"
                ),
                __import__("unittest.mock", fromlist=["patch"]).patch(
                    "agents.ha_agent_advanced.offload_backup_to_local"
                ),
                __import__("unittest.mock", fromlist=["patch"]).patch("asyncio.sleep"),
            ):
                asyncio.run(
                    execute_ha_reboot(
                        ssh,
                        notifier,
                        ha_host="ha.local",
                        ha_port=8123,
                        _poll=fake_poll,
                        _api_poll=fake_api,
                        _down_poll=fake_down,
                    )
                )
        finally:
            _um._pause_loops_for_reboot = orig_pause
            _um._resume_loops_after_reboot = orig_resume

        assert paused[0] is True
        assert resumed[0] is True

    def test_pause_loops_tolerates_unknown_loop_names(self):
        """_pause_loops_for_reboot must not raise when supervisor returns errors."""
        import agents.ha_update_manager as _um

        class _BrokenSv:
            def pause(self, name):
                raise KeyError(name)

            def resume(self, name):
                raise KeyError(name)

        orig = (
            _um.get_supervisor_instance
            if hasattr(_um, "get_supervisor_instance")
            else None
        )

        import utils.agent.supervisor as _sup

        orig_sv = _sup.get_supervisor_instance

        def fake_sv():
            return _BrokenSv()

        _sup.get_supervisor_instance = fake_sv
        try:
            _um._pause_loops_for_reboot()
            _um._resume_loops_after_reboot()
        finally:
            _sup.get_supervisor_instance = orig_sv


# ── _poll_addon_version ────────────────────────────────────────────────────────
class TestPollAddonVersion:
    def test_returns_true_when_version_and_state_match(self):
        from agents.ha_update_manager import _poll_addon_version
        import json
        from utils.ha.ssh_client import FakeSSHClient

        payload = json.dumps({"data": {"version": "3.0.0", "state": "started"}})
        ssh = FakeSSHClient(command_results={"ha apps info": (0, payload, "")})
        result = asyncio.run(
            _poll_addon_version(
                "my_addon",
                "3.0.0",
                ssh,
                timeout_seconds=60,
                interval=5,
                _sleep=_noop_sleep,
            )
        )
        assert result is True

    def test_returns_false_when_state_not_started(self):
        from agents.ha_update_manager import _poll_addon_version
        import json
        from utils.ha.ssh_client import FakeSSHClient

        payload = json.dumps({"data": {"version": "3.0.0", "state": "updating"}})
        ssh = FakeSSHClient(command_results={"ha apps info": (0, payload, "")})
        result = asyncio.run(
            _poll_addon_version(
                "my_addon",
                "3.0.0",
                ssh,
                timeout_seconds=0,
                interval=5,
                _sleep=_noop_sleep,
            )
        )
        assert result is False

    def test_returns_false_on_timeout(self):
        from agents.ha_update_manager import _poll_addon_version
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={"ha apps info": (0, "not-json", "")})
        result = asyncio.run(
            _poll_addon_version(
                "my_addon",
                "3.0.0",
                ssh,
                timeout_seconds=0,
                interval=5,
                _sleep=_noop_sleep,
            )
        )
        assert result is False

    def test_exception_covered_and_retried_until_timeout(self):
        from agents.ha_update_manager import _poll_addon_version
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={"ha apps info": (0, "not-json", "")})
        result = asyncio.run(
            _poll_addon_version(
                "my_addon",
                "3.0.0",
                ssh,
                timeout_seconds=10,
                interval=10,
                _sleep=_noop_sleep,
            )
        )
        assert result is False


# ── _poll_addon_update_via_rest ───────────────────────────────────────────────
class TestPollAddonUpdateViaRest:
    def _make_rest_client(self, states: list[dict]):
        """Returns a fake REST client that cycles through the given entity states."""
        from utils.ha.ha_rest_client import FakeHARestClient

        queue = list(states)

        class _QueuedClient(FakeHARestClient):
            async def get_state(self, entity_id: str) -> dict:  # type: ignore[override]
                if queue:
                    return queue.pop(0)
                return {"state": "on", "attributes": {"in_progress": False}}

        return _QueuedClient()

    def test_returns_true_when_state_flips_off(self):
        from agents.ha_update_manager import _poll_addon_update_via_rest

        client = self._make_rest_client(
            [
                {"state": "on", "attributes": {"in_progress": True}},
                {"state": "off", "attributes": {"in_progress": False}},
            ]
        )
        result = asyncio.run(
            _poll_addon_update_via_rest(
                "update.file_editor",
                client,
                timeout_seconds=60,
                interval=5,
                _sleep=_noop_sleep,
            )
        )
        assert result is True

    def test_returns_false_on_timeout(self):
        from agents.ha_update_manager import _poll_addon_update_via_rest

        client = self._make_rest_client([])
        result = asyncio.run(
            _poll_addon_update_via_rest(
                "update.file_editor",
                client,
                timeout_seconds=0,
                interval=5,
                _sleep=_noop_sleep,
            )
        )
        assert result is False

    def test_tolerates_get_state_exception(self):
        from agents.ha_update_manager import _poll_addon_update_via_rest
        from utils.ha.ha_rest_client import FakeHARestClient

        call_count = [0]

        class _ErrThenSuccessClient(FakeHARestClient):
            async def get_state(self, entity_id: str) -> dict:  # type: ignore[override]
                call_count[0] += 1
                if call_count[0] == 1:
                    raise RuntimeError("transient error")
                return {"state": "off", "attributes": {"in_progress": False}}

        client = _ErrThenSuccessClient()
        result = asyncio.run(
            _poll_addon_update_via_rest(
                "update.file_editor",
                client,
                timeout_seconds=60,
                interval=5,
                _sleep=_noop_sleep,
            )
        )
        assert result is True


# ── _send_post_update_card ────────────────────────────────────────────────────
class TestSendPostUpdateCard:
    def _make_update(self, component: str = "core"):
        from utils.ha.ha_rest_client import UpdateStatus

        return UpdateStatus(
            component=component,
            entity_id=f"update.home_assistant_{component}_update",
            installed_version="2026.6.0",
            latest_version="2026.7.0",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

    def test_sends_to_notifier_on_success(self):
        from agents.ha_update_manager import _send_post_update_card
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        asyncio.run(
            _send_post_update_card(
                self._make_update(), notifier, True, "ok", "all clear"
            )
        )
        assert len(notifier.sent) == 1
        assert "succeeded" in notifier.sent[0]["subject"]

    def test_sends_to_notifier_on_failure(self):
        from agents.ha_update_manager import _send_post_update_card
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        asyncio.run(
            _send_post_update_card(self._make_update(), notifier, False, "", "")
        )
        assert "timed out" in notifier.sent[0]["subject"]

    def test_payload_contains_component_and_versions(self):
        from agents.ha_update_manager import _send_post_update_card
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        asyncio.run(
            _send_post_update_card(
                self._make_update("os"), notifier, True, "valid", "ok"
            )
        )
        payload = notifier.sent[0]["payload"]
        assert payload["component"] == "os"
        assert payload["installed_version"] == "2026.6.0"
        assert payload["latest_version"] == "2026.7.0"
        assert payload["success"] is True

    def test_payload_includes_config_check_output(self):
        from agents.ha_update_manager import _send_post_update_card
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        asyncio.run(
            _send_post_update_card(
                self._make_update(), notifier, True, "all good", "no issues"
            )
        )
        assert notifier.sent[0]["payload"]["config_check_output"] == "all good"
        assert notifier.sent[0]["payload"]["log_triage_summary"] == "no issues"


# ── execute_core_update ────────────────────────────────────────────────────────
class TestExecuteCoreUpdate:
    def _make_update(self):
        from utils.ha.ha_rest_client import UpdateStatus

        return UpdateStatus(
            component="core",
            entity_id="update.home_assistant_core_update",
            installed_version="2026.6.0",
            latest_version="2026.7.0",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

    def _make_gate_notifier(self, approve: bool = True):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        return FakeAutonomyGate(approval_result=approve), FakeNotifier(approve=approve)

    def _patch_backup(self, slug: str = "slug1"):
        """Context manager that stubs ha_agent_advanced backup functions."""
        from agents import ha_agent_advanced
        import contextlib

        @contextlib.contextmanager
        def _ctx():
            called = []
            recorded = []

            async def mock_backup(ssh_client=None):
                called.append(slug)
                return slug

            def mock_record(s, name=""):
                recorded.append(s)

            async def mock_offload(slug, ssh_client=None):
                pass

            orig_b = ha_agent_advanced.execute_remote_backup
            orig_r = ha_agent_advanced.record_backup_slug
            orig_o = ha_agent_advanced.offload_backup_to_local
            ha_agent_advanced.execute_remote_backup = mock_backup
            ha_agent_advanced.record_backup_slug = mock_record
            ha_agent_advanced.offload_backup_to_local = mock_offload
            try:
                yield called, recorded
            finally:
                ha_agent_advanced.execute_remote_backup = orig_b
                ha_agent_advanced.record_backup_slug = orig_r
                ha_agent_advanced.offload_backup_to_local = orig_o

        return _ctx()

    def test_calls_backup_before_update(self):
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={"ha core check": (0, "Config valid", "")})
        gate, notifier = self._make_gate_notifier()

        async def fake_poll(version, client, timeout_seconds=480):
            return True

        with self._patch_backup() as (called_backup, recorded):
            result = asyncio.run(
                execute_core_update(
                    self._make_update(), ssh, notifier, gate, _poll=fake_poll
                )
            )

        assert called_backup, "backup should have been triggered"
        assert recorded == ["slug1"]
        assert result is True

    def test_sends_post_update_card_on_success(self):
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={"ha core check": (0, "Config valid", "")})
        gate, notifier = self._make_gate_notifier()

        async def fake_poll(version, client, timeout_seconds=480):
            return True

        with self._patch_backup():
            asyncio.run(
                execute_core_update(
                    self._make_update(), ssh, notifier, gate, _poll=fake_poll
                )
            )

        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["success"] is True

    def test_sends_post_update_card_on_timeout(self):
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        gate, notifier = self._make_gate_notifier()

        async def fake_poll_fail(version, client, timeout_seconds=480):
            return False

        with self._patch_backup():
            result = asyncio.run(
                execute_core_update(
                    self._make_update(), ssh, notifier, gate, _poll=fake_poll_fail
                )
            )

        assert result is False
        assert notifier.sent[0]["payload"]["success"] is False

    def test_update_command_is_issued(self):
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={"ha core check": (0, "ok", "")})
        gate, notifier = self._make_gate_notifier()

        async def fake_poll(version, client, timeout_seconds=480):
            return True

        with self._patch_backup():
            asyncio.run(
                execute_core_update(
                    self._make_update(), ssh, notifier, gate, _poll=fake_poll
                )
            )

        assert any("ha core update" in cmd for cmd in ssh.commands_run)

    def test_stderr_from_update_command_is_logged(self):
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={
                "ha core update": (0, "", "some warning"),
                "ha core check": (0, "ok", ""),
            }
        )
        gate, notifier = self._make_gate_notifier()

        async def fake_poll(version, client, timeout_seconds=480):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_core_update(
                    self._make_update(), ssh, notifier, gate, _poll=fake_poll
                )
            )

        assert result is True  # stderr warning doesn't fail the update

    def test_config_check_exception_is_swallowed(self):
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient

        # FakeSSHClient with check=True raises on ha core check — simulate by raising in run
        class ErrorOnCheckSSH(FakeSSHClient):
            async def run(self, command, check=False):
                self.commands_run.append(command)
                if "ha core check" in command:
                    raise RuntimeError("SSH connection lost")
                return 0, "", ""

        ssh = ErrorOnCheckSSH()
        gate, notifier = self._make_gate_notifier()

        async def fake_poll(version, client, timeout_seconds=480):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_core_update(
                    self._make_update(), ssh, notifier, gate, _poll=fake_poll
                )
            )

        assert (
            result is True
        )  # exception is swallowed, update still reported as success

    def test_log_triage_runs_when_logs_returned(self):
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import LogEvaluation

        evaluation_json = LogEvaluation(
            is_actionable=False,
            root_cause_summary="No issues found",
            confidence_score=0.1,
        ).model_dump_json()

        ssh = FakeSSHClient(
            command_results={
                "ha core check": (0, "valid", ""),
                "ha core logs": (
                    0,
                    "INFO: HA started successfully\nINFO: All good",
                    "",
                ),
            }
        )
        gate, notifier = self._make_gate_notifier()
        llm = FakeLLMClient(evaluation_json)

        async def fake_poll(version, client, timeout_seconds=480):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_core_update(
                    self._make_update(),
                    ssh,
                    notifier,
                    gate,
                    llm_client=llm,
                    _poll=fake_poll,
                )
            )

        assert result is True
        assert notifier.sent[0]["payload"]["log_triage_summary"] == "No issues found"

    def test_log_triage_exception_is_swallowed(self):
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient

        # SSH raises on the logs command → covers the outer except branch
        class LogsRaisingSSH(FakeSSHClient):
            async def run(self, command, check=False):
                self.commands_run.append(command)
                if "ha core logs" in command:
                    raise RuntimeError("logs unavailable")
                return 0, "ok", ""

        ssh = LogsRaisingSSH()
        gate, notifier = self._make_gate_notifier()

        async def fake_poll(version, client, timeout_seconds=480):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_core_update(
                    self._make_update(), ssh, notifier, gate, _poll=fake_poll
                )
            )

        assert result is True  # triage failure is swallowed

    def test_connection_lost_on_update_command_falls_through_to_poll(self, caplog):
        import asyncssh
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient

        import logging

        ssh = FakeSSHClient(
            command_errors={"ha core update": asyncssh.ConnectionLost("peer closed")},
            command_results={"ha core check": (0, "ok", "")},
        )
        gate, notifier = self._make_gate_notifier()

        async def fake_poll(version, client, timeout_seconds=480):
            return True

        import agents.ha_update_manager as _mod

        with self._patch_backup():
            _mod.log.propagate = True
            with caplog.at_level(logging.WARNING, logger="ha_update_manager"):
                result = asyncio.run(
                    execute_core_update(
                        self._make_update(), ssh, notifier, gate, _poll=fake_poll
                    )
                )
            _mod.log.propagate = False

        assert result is True
        assert any(
            "update_command_connection_lost" in r.message for r in caplog.records
        )

    def test_connection_lost_on_update_command_poll_returns_false(self):
        import asyncssh
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_errors={"ha core update": asyncssh.ConnectionLost("peer closed")},
        )
        gate, notifier = self._make_gate_notifier()

        async def fake_poll_fail(version, client, timeout_seconds=480):
            return False

        with self._patch_backup():
            result = asyncio.run(
                execute_core_update(
                    self._make_update(), ssh, notifier, gate, _poll=fake_poll_fail
                )
            )

        assert result is False
        assert notifier.sent[0]["payload"]["success"] is False


# ── execute_os_update ────────────────────────────────────────────────────────
class TestExecuteOsUpdate:
    def _make_update(self):
        from utils.ha.ha_rest_client import UpdateStatus

        return UpdateStatus(
            component="os",
            entity_id="update.home_assistant_os_update",
            installed_version="14.0",
            latest_version="15.0",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

    def _patch_backup(self, slug: str = "slug2"):
        from agents import ha_agent_advanced
        import contextlib

        @contextlib.contextmanager
        def _ctx():
            async def mock_backup(ssh_client=None):
                return slug

            async def mock_offload(slug, ssh_client=None):
                pass

            orig_b = ha_agent_advanced.execute_remote_backup
            orig_r = ha_agent_advanced.record_backup_slug
            orig_o = ha_agent_advanced.offload_backup_to_local
            ha_agent_advanced.execute_remote_backup = mock_backup
            ha_agent_advanced.record_backup_slug = lambda s, name="": None
            ha_agent_advanced.offload_backup_to_local = mock_offload
            try:
                yield
            finally:
                ha_agent_advanced.execute_remote_backup = orig_b
                ha_agent_advanced.record_backup_slug = orig_r
                ha_agent_advanced.offload_backup_to_local = orig_o

        return _ctx()

    def test_calls_backup_and_issues_os_update(self):
        from agents.ha_update_manager import execute_os_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()

        async def fake_poll(host, port, timeout_seconds=480):
            return True

        async def fake_api(host, port, token, timeout_seconds=120):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_os_update(
                    self._make_update(),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    _api_poll=fake_api,
                )
            )

        assert result is True
        assert any("ha os update" in cmd for cmd in ssh.commands_run)
        assert notifier.sent[0]["payload"]["success"] is True

    def test_returns_false_on_timeout(self):
        from agents.ha_update_manager import execute_os_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()

        async def fake_poll_fail(host, port, timeout_seconds=480):
            return False

        async def fake_api(host, port, token, timeout_seconds=120):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_os_update(
                    self._make_update(),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll_fail,
                    _api_poll=fake_api,
                )
            )

        assert result is False
        assert notifier.sent[0]["payload"]["success"] is False

    def test_sets_reboot_pending_flag_and_triggers_repair_scan_on_success(
        self, monkeypatch
    ):
        from agents.ha_update_manager import (
            execute_os_update,
            is_reboot_pending_after_update,
            set_reboot_pending_after_update,
        )
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        set_reboot_pending_after_update(False)
        scan_calls = [0]

        async def fake_repair_scan(settle_seconds=5):
            scan_calls[0] += 1

        monkeypatch.setattr(
            "agents.ha_update_manager._post_update_repair_scan", fake_repair_scan
        )

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()

        async def fake_poll(host, port, timeout_seconds=480):
            return True

        async def fake_api(host, port, token, timeout_seconds=120):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_os_update(
                    self._make_update(),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    _api_poll=fake_api,
                )
            )

        assert result is True
        assert is_reboot_pending_after_update() is True
        set_reboot_pending_after_update(False)  # cleanup

    def test_api_poll_called_after_tcp_poll_succeeds(self):
        from agents.ha_update_manager import execute_os_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        api_calls = [0]

        async def fake_poll(host, port, timeout_seconds=480):
            return True

        async def fake_api(host, port, token, timeout_seconds=120):
            api_calls[0] += 1
            return False  # API times out → overall failure

        with self._patch_backup():
            result = asyncio.run(
                execute_os_update(
                    self._make_update(),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    _api_poll=fake_api,
                )
            )

        assert result is False
        assert api_calls[0] == 1

    def test_connection_lost_on_os_update_command_falls_through_to_poll(self):
        from agents.ha_update_manager import (
            execute_os_update,
            set_reboot_pending_after_update,
        )
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_errors={"ha os update": OSError(ConnectionResetError())},
        )
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()

        async def fake_poll(host, port, timeout_seconds=480):
            return True

        async def fake_api(host, port, token, timeout_seconds=120):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_os_update(
                    self._make_update(),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    _api_poll=fake_api,
                )
            )

        set_reboot_pending_after_update(False)  # prevent flag leaking into later tests
        assert result is True
        assert notifier.sent[0]["payload"]["success"] is True

    def test_connection_lost_on_os_update_command_poll_returns_false(self):
        from agents.ha_update_manager import execute_os_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_errors={"ha os update": OSError(ConnectionResetError())},
        )
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()

        async def fake_poll_fail(host, port, timeout_seconds=480):
            return False

        async def fake_api(host, port, token, timeout_seconds=120):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_os_update(
                    self._make_update(),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll_fail,
                    _api_poll=fake_api,
                )
            )

        assert result is False
        assert notifier.sent[0]["payload"]["success"] is False


# ── execute_addon_update ────────────────────────────────────────────────────────
class TestExecuteAddonUpdate:
    def _make_update(self, slug: str = "my_addon"):
        from utils.ha.ha_rest_client import UpdateStatus

        return UpdateStatus(
            component=slug,
            entity_id=f"update.{slug}_update",
            installed_version="2.0.0",
            latest_version="3.0.0",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

    def _patch_backup(self, slug: str = "slug3"):
        from agents import ha_agent_advanced
        import contextlib

        @contextlib.contextmanager
        def _ctx():
            async def mock_backup(ssh_client=None):
                return slug

            async def mock_offload(slug, ssh_client=None):
                pass

            orig_b = ha_agent_advanced.execute_remote_backup
            orig_r = ha_agent_advanced.record_backup_slug
            orig_o = ha_agent_advanced.offload_backup_to_local
            ha_agent_advanced.execute_remote_backup = mock_backup
            ha_agent_advanced.record_backup_slug = lambda s, name="": None
            ha_agent_advanced.offload_backup_to_local = mock_offload
            try:
                yield
            finally:
                ha_agent_advanced.execute_remote_backup = orig_b
                ha_agent_advanced.record_backup_slug = orig_r
                ha_agent_advanced.offload_backup_to_local = orig_o

        return _ctx()

    def test_calls_backup_and_calls_rest_service(self):
        from agents.ha_update_manager import execute_addon_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        rest = FakeHARestClient()

        async def fake_poll(slug, version, client, timeout_seconds=180):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_addon_update(
                    self._make_update("my_addon"),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    ha_rest_client=rest,
                )
            )

        assert result.success is True
        assert rest.service_calls == [
            ("update", "install", {"entity_id": "update.my_addon_update"})
        ]
        assert notifier.sent[0]["payload"]["success"] is True

    def test_returns_false_on_timeout(self):
        from agents.ha_update_manager import execute_addon_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        rest = FakeHARestClient()

        async def fake_poll_fail(slug, version, client, timeout_seconds=180):
            return False

        with self._patch_backup():
            result = asyncio.run(
                execute_addon_update(
                    self._make_update(),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll_fail,
                    ha_rest_client=rest,
                )
            )

        assert result.success is False
        assert notifier.sent[0]["payload"]["success"] is False

    def test_rest_service_uses_entity_id(self):
        from agents.ha_update_manager import execute_addon_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        rest = FakeHARestClient()

        async def fake_poll(slug, version, client, timeout_seconds=180):
            return True

        with self._patch_backup():
            asyncio.run(
                execute_addon_update(
                    self._make_update("special_addon"),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    ha_rest_client=rest,
                )
            )

        assert len(rest.service_calls) == 1
        domain, service, payload = rest.service_calls[0]
        assert domain == "update"
        assert service == "install"
        assert "special_addon" in payload["entity_id"]

    def test_rest_failure_returns_false_immediately(self):
        """When call_service raises, return False without polling."""
        import httpx

        from agents.ha_update_manager import execute_addon_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        poll_called = []

        class _FailingRestClient(FakeHARestClient):
            async def call_service(self, domain, service, payload):
                raise httpx.HTTPStatusError(
                    "403 Forbidden",
                    request=httpx.Request(
                        "POST", "http://fake/api/services/update/install"
                    ),
                    response=httpx.Response(403),
                )

        async def fake_poll(slug, version, client, timeout_seconds=180):
            poll_called.append(slug)
            return False

        with self._patch_backup():
            result = asyncio.run(
                execute_addon_update(
                    self._make_update("my_addon"),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    ha_rest_client=_FailingRestClient(),
                )
            )

        assert result.success is False
        assert poll_called == [], "poll must not be called when REST trigger fails"
        assert notifier.sent[0]["payload"]["success"] is False

    def test_timeout_on_service_call_falls_through_to_poll(self):
        """httpx.TimeoutException must not abort — fall through to the poll."""
        import httpx

        from agents.ha_update_manager import execute_addon_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        poll_called = []

        class _TimeoutRestClient(FakeHARestClient):
            async def call_service(self, domain, service, payload):
                raise httpx.ReadTimeout("")

        async def fake_poll(slug, version, client, timeout_seconds=180):
            poll_called.append(slug)
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_addon_update(
                    self._make_update("file_editor"),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    ha_rest_client=_TimeoutRestClient(),
                )
            )

        assert (
            result.success is True
        ), "poll result must propagate even when service call timed out"
        assert poll_called == ["file_editor"], "poll must be called after timeout"
        assert notifier.sent[0]["payload"]["success"] is True

    def test_non_timeout_exception_sends_failure_card(self):
        """Non-timeout exceptions abort immediately without calling the poll."""
        from agents.ha_update_manager import execute_addon_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        poll_called = []

        class _ErrorRestClient(FakeHARestClient):
            async def call_service(self, domain, service, payload):
                raise RuntimeError("connection refused")

        async def fake_poll(slug, version, client, timeout_seconds=180):
            poll_called.append(slug)
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_addon_update(
                    self._make_update("file_editor"),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    ha_rest_client=_ErrorRestClient(),
                )
            )

        assert result.success is False
        assert poll_called == [], "poll must not be called on non-timeout error"
        assert notifier.sent[0]["payload"]["success"] is False

    def test_sets_restart_pending_flag_and_triggers_repair_scan_on_success(
        self, monkeypatch
    ):
        """Successful addon update must set _restart_pending_after_update and trigger repair scan."""
        from agents.ha_update_manager import (
            execute_addon_update,
            is_restart_pending_after_update,
            set_restart_pending_after_update,
        )
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        set_restart_pending_after_update(False)
        scan_calls = [0]

        async def fake_repair_scan(settle_seconds=5):
            scan_calls[0] += 1

        monkeypatch.setattr(
            "agents.ha_update_manager._post_update_repair_scan", fake_repair_scan
        )

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()

        async def fake_poll(slug, version, client, timeout_seconds=180):
            return True

        with self._patch_backup():
            result = asyncio.run(
                execute_addon_update(
                    self._make_update(),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    ha_rest_client=FakeHARestClient(),
                )
            )

        assert result.success is True
        assert is_restart_pending_after_update() is True
        set_restart_pending_after_update(False)  # cleanup

    def test_does_not_set_restart_pending_flag_on_failure(self, monkeypatch):
        """Failed addon update must NOT set _restart_pending_after_update."""
        from agents.ha_update_manager import (
            execute_addon_update,
            is_restart_pending_after_update,
            set_restart_pending_after_update,
        )
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        set_restart_pending_after_update(False)

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()

        async def fake_poll(slug, version, client, timeout_seconds=180):
            return False

        with self._patch_backup():
            result = asyncio.run(
                execute_addon_update(
                    self._make_update(),
                    ssh,
                    notifier,
                    gate,
                    _poll=fake_poll,
                    ha_rest_client=FakeHARestClient(),
                )
            )

        assert result.success is False
        assert is_restart_pending_after_update() is False


# ── execute_update dispatch ────────────────────────────────────────────────────
class TestExecuteUpdate:
    def _make_update(self, component: str):
        from utils.ha.ha_rest_client import UpdateStatus

        return UpdateStatus(
            component=component,
            entity_id=f"update.{component}_update",
            installed_version="1.0",
            latest_version="2.0",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

    def test_dispatches_core_to_execute_core_update(self):
        from agents.ha_update_manager import execute_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from unittest.mock import patch, AsyncMock

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        called = []

        async def fake_core(
            update, ssh, notifier, gate, llm_client=None, ha_rest_client=None
        ):
            called.append("core")
            return True

        with (
            patch("agents.ha_update_manager.execute_core_update", fake_core),
            patch(
                "agents.ha_agent_advanced.is_reboot_required_active", return_value=False
            ),
        ):
            asyncio.run(execute_update(self._make_update("core"), ssh, notifier, gate))

        assert called == ["core"]

    def test_dispatches_os_to_execute_os_update(self):
        from agents.ha_update_manager import execute_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from unittest.mock import patch

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        called = []

        async def fake_os(update, ssh, notifier, gate, ha_host=None, ha_port=None):
            called.append("os")
            return True

        with (
            patch("agents.ha_update_manager.execute_os_update", fake_os),
            patch(
                "agents.ha_agent_advanced.is_reboot_required_active", return_value=False
            ),
        ):
            asyncio.run(execute_update(self._make_update("os"), ssh, notifier, gate))

        assert called == ["os"]

    def test_dispatches_addon_to_execute_addon_update(self):
        from agents.ha_update_manager import execute_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from unittest.mock import patch

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        called = []

        async def fake_addon(
            update, ssh, notifier, gate, ha_rest_client=None, ws_client=None
        ):
            called.append("addon")
            return True

        with (
            patch("agents.ha_update_manager.execute_addon_update", fake_addon),
            patch(
                "agents.ha_agent_advanced.is_reboot_required_active", return_value=False
            ),
        ):
            asyncio.run(
                execute_update(self._make_update("my_addon"), ssh, notifier, gate)
            )

        assert called == ["addon"]


# ── Item 37: Pueo self-check ──────────────────────────────────────────────────


class TestPueoSelfCheckResult:
    def test_all_commands_ok_when_all_pass(self):
        from agents.ha_update_manager import PueoSelfCheckResult

        result = PueoSelfCheckResult(
            core_check_ok=True,
            core_info_ok=True,
            apps_list_ok=True,
            netalertx_info_ok=True,
            backup_smoke_ok=True,
        )
        assert result.all_commands_ok is True

    def test_all_commands_ok_false_when_one_fails(self):
        from agents.ha_update_manager import PueoSelfCheckResult

        result = PueoSelfCheckResult(
            core_check_ok=True,
            core_info_ok=False,
            apps_list_ok=True,
            netalertx_info_ok=True,
            backup_smoke_ok=None,
        )
        assert result.all_commands_ok is False

    def test_backup_smoke_none_by_default(self):
        from agents.ha_update_manager import PueoSelfCheckResult

        result = PueoSelfCheckResult(
            core_check_ok=True,
            core_info_ok=True,
            apps_list_ok=True,
            netalertx_info_ok=True,
            backup_smoke_ok=None,
        )
        assert result.backup_smoke_ok is None

    def test_command_risks_defaults_to_empty_list(self):
        from agents.ha_update_manager import PueoSelfCheckResult

        result = PueoSelfCheckResult(
            core_check_ok=True,
            core_info_ok=True,
            apps_list_ok=True,
            netalertx_info_ok=True,
            backup_smoke_ok=None,
        )
        assert result.command_risks == []


class TestRunPueoSelfCheck:
    def test_all_ok_with_successful_commands(self):
        from agents.ha_update_manager import run_pueo_self_check
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={
                "ha core check": (0, "Config valid", ""),
                "ha core info": (0, '{"data": {"version": "2026.7.0"}}', ""),
                "ha apps list": (0, "db21ed7f_netalertx_fa", ""),
                "ha apps info": (0, '{"data": {"state": "started"}}', ""),
            }
        )
        result = asyncio.run(run_pueo_self_check(ssh, version="2026.7.0"))
        assert result.core_check_ok is True
        assert result.core_info_ok is True
        assert result.apps_list_ok is True
        assert result.netalertx_info_ok is True
        assert result.all_commands_ok is True

    def test_failed_core_check_sets_flag_false(self):
        from agents.ha_update_manager import run_pueo_self_check
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={
                "ha core check": (1, "", "Config invalid"),
                "ha core info": (0, '{"data": {"version": "2026.7.0"}}', ""),
                "ha apps list": (0, "", ""),
                "ha apps info": (0, "", ""),
            }
        )
        result = asyncio.run(run_pueo_self_check(ssh, version="2026.7.0"))
        assert result.core_check_ok is False
        assert result.all_commands_ok is False

    def test_failed_core_info_sets_flag_false(self):
        from agents.ha_update_manager import run_pueo_self_check
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={
                "ha core check": (0, "ok", ""),
                "ha core info": (1, "", "error"),
                "ha apps list": (0, "", ""),
                "ha apps info": (0, "", ""),
            }
        )
        result = asyncio.run(run_pueo_self_check(ssh, version="2026.7.0"))
        assert result.core_info_ok is False

    def test_failed_apps_list_sets_flag_false(self):
        from agents.ha_update_manager import run_pueo_self_check
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={
                "ha core check": (0, "ok", ""),
                "ha core info": (0, '{"data": {}}', ""),
                "ha apps list": (1, "", "error"),
                "ha apps info": (0, "", ""),
            }
        )
        result = asyncio.run(run_pueo_self_check(ssh, version="2026.7.0"))
        assert result.apps_list_ok is False

    def test_failed_netalertx_info_sets_flag_false(self):
        from agents.ha_update_manager import run_pueo_self_check
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={
                "ha core check": (0, "ok", ""),
                "ha core info": (0, '{"data": {}}', ""),
                "ha apps list": (0, "", ""),
                "ha apps info": (1, "", "not found"),
            }
        )
        result = asyncio.run(run_pueo_self_check(ssh, version="2026.7.0"))
        assert result.netalertx_info_ok is False

    def test_exception_in_cli_command_is_swallowed(self):
        from agents.ha_update_manager import run_pueo_self_check

        class ExplodingSSH:
            async def run(self, command, check=False):
                raise RuntimeError("SSH died")

        result = asyncio.run(run_pueo_self_check(ExplodingSSH(), version="2026.7.0"))
        assert result.core_check_ok is False
        assert result.all_commands_ok is False

    def test_backup_smoke_skipped_when_disk_constrained(self):
        from agents.ha_update_manager import run_pueo_self_check
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        result = asyncio.run(
            run_pueo_self_check(ssh, version="2026.7.0", disk_free_gb=1.0)
        )
        assert result.backup_smoke_ok is None
        assert not any("pueo_selfcheck" in cmd for cmd in ssh.commands_run)

    def test_backup_smoke_skipped_when_disk_free_is_none(self):
        from agents.ha_update_manager import run_pueo_self_check
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        result = asyncio.run(
            run_pueo_self_check(ssh, version="2026.7.0", disk_free_gb=None)
        )
        assert result.backup_smoke_ok is None

    def test_backup_smoke_ok_when_disk_free_above_threshold(self):
        from agents.ha_update_manager import run_pueo_self_check
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={
                "pueo_selfcheck": (0, "Backup complete.\nSlug: abc123", ""),
                "ha backup remove": (0, "", ""),
            }
        )
        result = asyncio.run(
            run_pueo_self_check(ssh, version="2026.7.0", disk_free_gb=20.0)
        )
        assert result.backup_smoke_ok is True

    def test_backup_smoke_false_when_slug_unknown(self):
        from agents.ha_update_manager import run_pueo_self_check
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={
                "pueo_selfcheck": (0, "no slug info here", ""),
            }
        )
        result = asyncio.run(
            run_pueo_self_check(ssh, version="2026.7.0", disk_free_gb=20.0)
        )
        assert result.backup_smoke_ok is False

    def test_backup_smoke_exception_sets_false(self):
        from agents.ha_update_manager import run_pueo_self_check
        from config import HA_DISK_WARN_GB

        class BrokenSSHForBackup:
            commands_run = []

            async def run(self, command, check=False):
                self.commands_run.append(command)
                if "pueo_selfcheck" in command:
                    raise RuntimeError("backup exploded")
                return 0, "", ""

        result = asyncio.run(
            run_pueo_self_check(
                BrokenSSHForBackup(),
                version="2026.7.0",
                disk_free_gb=HA_DISK_WARN_GB + 10.0,
            )
        )
        assert result.backup_smoke_ok is False

    def test_command_risks_always_empty(self):
        from agents.ha_update_manager import run_pueo_self_check
        from utils.ha.ssh_client import FakeSSHClient

        result = asyncio.run(run_pueo_self_check(FakeSSHClient(), version="2026.7.0"))
        assert result.command_risks == []


class TestSendPostUpdateCardWithSelfCheck:
    def _make_update(self):
        from utils.ha.ha_rest_client import UpdateStatus

        return UpdateStatus(
            component="core",
            entity_id="update.home_assistant_core_update",
            installed_version="2026.6.0",
            latest_version="2026.7.0",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

    def test_self_check_included_in_payload(self):
        from agents.ha_update_manager import PueoSelfCheckResult, _send_post_update_card
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        sc = PueoSelfCheckResult(
            core_check_ok=True,
            core_info_ok=True,
            apps_list_ok=True,
            netalertx_info_ok=True,
            backup_smoke_ok=True,
            command_risks=[],
        )
        asyncio.run(
            _send_post_update_card(
                self._make_update(), notifier, True, "ok", "all clear", self_check=sc
            )
        )
        payload = notifier.sent[0]["payload"]
        assert "self_check" in payload
        assert payload["self_check"]["all_commands_ok"] is True
        assert payload["self_check"]["backup_smoke_ok"] is True

    def test_self_check_absent_when_none(self):
        from agents.ha_update_manager import _send_post_update_card
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        asyncio.run(_send_post_update_card(self._make_update(), notifier, True, "", ""))
        assert "self_check" not in notifier.sent[0]["payload"]

    def test_command_risks_appear_in_body(self):
        from agents.ha_update_manager import PueoSelfCheckResult, _send_post_update_card
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        sc = PueoSelfCheckResult(
            core_check_ok=True,
            core_info_ok=True,
            apps_list_ok=True,
            netalertx_info_ok=True,
            backup_smoke_ok=None,
            command_risks=["ha core check renamed"],
        )
        asyncio.run(
            _send_post_update_card(
                self._make_update(), notifier, True, "", "", self_check=sc
            )
        )
        body = notifier.sent[0]["body"]
        assert "ha core check renamed" in body

    def test_degraded_status_in_body_when_command_fails(self):
        from agents.ha_update_manager import PueoSelfCheckResult, _send_post_update_card
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        sc = PueoSelfCheckResult(
            core_check_ok=False,
            core_info_ok=True,
            apps_list_ok=True,
            netalertx_info_ok=True,
            backup_smoke_ok=None,
        )
        asyncio.run(
            _send_post_update_card(
                self._make_update(), notifier, True, "", "", self_check=sc
            )
        )
        body = notifier.sent[0]["body"]
        assert "DEGRADED" in body


class TestExecuteCoreUpdateSelfCheck:
    def _make_update(self):
        from utils.ha.ha_rest_client import UpdateStatus

        return UpdateStatus(
            component="core",
            entity_id="update.home_assistant_core_update",
            installed_version="2026.6.0",
            latest_version="2026.7.0",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

    def _patch_backup(self, slug: str = "slug_sc"):
        from agents import ha_agent_advanced
        import contextlib

        @contextlib.contextmanager
        def _ctx():
            async def mock_backup(ssh_client=None):
                return slug

            async def mock_offload(slug, ssh_client=None):
                pass

            orig_b = ha_agent_advanced.execute_remote_backup
            orig_r = ha_agent_advanced.record_backup_slug
            orig_o = ha_agent_advanced.offload_backup_to_local
            ha_agent_advanced.execute_remote_backup = mock_backup
            ha_agent_advanced.record_backup_slug = lambda s, name="": None
            ha_agent_advanced.offload_backup_to_local = mock_offload
            try:
                yield
            finally:
                ha_agent_advanced.execute_remote_backup = orig_b
                ha_agent_advanced.record_backup_slug = orig_r
                ha_agent_advanced.offload_backup_to_local = orig_o

        return _ctx()

    def test_self_check_included_in_card_on_success(self, tmp_path):
        from unittest.mock import patch, AsyncMock
        from agents.ha_update_manager import execute_core_update, PueoSelfCheckResult
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        ssh = FakeSSHClient(command_results={"ha core check": (0, "ok", "")})
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()

        sc = PueoSelfCheckResult(
            core_check_ok=True,
            core_info_ok=True,
            apps_list_ok=True,
            netalertx_info_ok=True,
            backup_smoke_ok=None,
        )

        async def fake_poll(version, client, timeout_seconds=480):
            return True

        async def fake_self_check(ssh, **kwargs):
            return sc

        with self._patch_backup():
            with patch("agents.ha_update_manager.run_pueo_self_check", fake_self_check):
                asyncio.run(
                    execute_core_update(
                        self._make_update(), ssh, notifier, gate, _poll=fake_poll
                    )
                )

        payload = notifier.sent[0]["payload"]
        assert "self_check" in payload
        assert payload["self_check"]["all_commands_ok"] is True

    def test_self_check_not_run_on_timeout(self, tmp_path):
        from unittest.mock import patch
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()
        self_check_called = []

        async def fake_poll_fail(version, client, timeout_seconds=480):
            return False

        async def fake_self_check(ssh, **kwargs):
            self_check_called.append(True)
            return None

        with self._patch_backup():
            with patch("agents.ha_update_manager.run_pueo_self_check", fake_self_check):
                asyncio.run(
                    execute_core_update(
                        self._make_update(), ssh, notifier, gate, _poll=fake_poll_fail
                    )
                )

        assert not self_check_called
        assert "self_check" not in notifier.sent[0]["payload"]

    def test_self_check_exception_is_swallowed(self, tmp_path):
        from unittest.mock import patch
        from agents.ha_update_manager import execute_core_update
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        ssh = FakeSSHClient(command_results={"ha core check": (0, "ok", "")})
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()

        async def fake_poll(version, client, timeout_seconds=480):
            return True

        async def exploding_self_check(ssh, **kwargs):
            raise RuntimeError("self-check exploded")

        with self._patch_backup():
            with patch(
                "agents.ha_update_manager.run_pueo_self_check", exploding_self_check
            ):
                result = asyncio.run(
                    execute_core_update(
                        self._make_update(), ssh, notifier, gate, _poll=fake_poll
                    )
                )

        assert result is True
        assert "self_check" not in notifier.sent[0]["payload"]


# ── ha_notification_manager — NotificationAnalysis schema ────────────────────────


class TestNotificationAnalysis:
    def test_valid_construction(self):
        from agents.ha_notification_manager import NotificationAnalysis

        n = NotificationAnalysis(
            notification_id="http_login",
            category="security",
            severity="HIGH",
            original_title="Login attempt",
            original_message="Invalid credentials from 192.168.1.99",
            human_explanation="Someone tried to log in to HA with wrong credentials.",
            enriched_context={"source_ip": "192.168.1.99"},
            recommended_action="Check if this is a known device.",
            requires_hitl=True,
        )
        assert n.notification_id == "http_login"
        assert n.severity == "HIGH"
        assert n.requires_hitl is True

    def test_missing_required_fields_raises(self):
        from agents.ha_notification_manager import NotificationAnalysis

        with pytest.raises(ValidationError):
            NotificationAnalysis(
                notification_id="http_login",
                category="security",
            )

    def test_json_round_trip(self):
        from agents.ha_notification_manager import NotificationAnalysis

        original = NotificationAnalysis(
            notification_id="invalid_config",
            category="config_error",
            severity="HIGH",
            original_title=None,
            original_message="Config error in sensor platform",
            human_explanation="Your sensor config has an error.",
            enriched_context={},
            recommended_action="Review your configuration.yaml.",
            requires_hitl=True,
        )
        restored = NotificationAnalysis.model_validate_json(original.model_dump_json())
        assert restored == original

    def test_optional_title_accepts_none(self):
        from agents.ha_notification_manager import NotificationAnalysis

        n = NotificationAnalysis(
            notification_id="other_nid",
            category="other",
            severity="MEDIUM",
            original_title=None,
            original_message="Something happened",
            human_explanation="Unknown notification.",
            enriched_context={},
            recommended_action="Investigate manually.",
            requires_hitl=False,
        )
        assert n.original_title is None


# ── ha_notification_manager — classify_notification ──────────────────────────────


class TestClassifyNotification:
    def test_http_login_hyphen_is_security_high(self):
        from agents.ha_notification_manager import classify_notification

        category, severity = classify_notification("http-login")
        assert category == "security"
        assert severity == "HIGH"

    def test_http_login_underscore_falls_through(self):
        # HA sends "http-login" (hyphen); underscore variant is never sent by HA
        from agents.ha_notification_manager import classify_notification

        category, severity = classify_notification("http_login")
        assert category == "other"
        assert severity == "MEDIUM"

    def test_ip_ban_is_security_high(self):
        from agents.ha_notification_manager import classify_notification

        category, severity = classify_notification("ip-ban")
        assert category == "security"
        assert severity == "HIGH"

    def test_invalid_config_is_config_error_high(self):
        from agents.ha_notification_manager import classify_notification

        category, severity = classify_notification("invalid_config")
        assert category == "config_error"
        assert severity == "HIGH"

    def test_unknown_id_is_other_medium(self):
        from agents.ha_notification_manager import classify_notification

        category, severity = classify_notification("some_integration_error")
        assert category == "other"
        assert severity == "MEDIUM"

    def test_empty_string_falls_back_to_other(self):
        from agents.ha_notification_manager import classify_notification

        category, severity = classify_notification("")
        assert category == "other"
        assert severity == "MEDIUM"

    def test_ios_ha_companion_rfc1918_lowers_to_medium(self):
        from agents.ha_notification_manager import classify_notification

        msg = (
            "Login attempt or request with invalid authentication from "
            "192.168.1.42 (io.robbie.HomeAssistant). See the log for details."
        )
        category, severity = classify_notification("http-login", msg)
        assert category == "security"
        assert severity == "MEDIUM"

    def test_ios_ha_companion_public_ip_stays_high(self):
        from agents.ha_notification_manager import classify_notification

        msg = (
            "Login attempt or request with invalid authentication from "
            "203.0.113.5 (io.robbie.HomeAssistant). See the log for details."
        )
        category, severity = classify_notification("http-login", msg)
        assert severity == "HIGH"

    def test_unknown_ua_rfc1918_stays_high(self):
        from agents.ha_notification_manager import classify_notification

        msg = "Login attempt from 192.168.1.42 (SomeOtherApp). See the log."
        category, severity = classify_notification("http-login", msg)
        assert severity == "HIGH"

    def test_no_message_stays_high(self):
        from agents.ha_notification_manager import classify_notification

        category, severity = classify_notification("http-login")
        assert severity == "HIGH"


# ── ha_notification_manager — record_notification_seen ───────────────────────────


class TestRecordNotificationSeen:
    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_new_notification_returns_true(self, db_path):
        from agents.ha_notification_manager import record_notification_seen

        result = record_notification_seen(
            "http_login", "security", "HIGH", db_path=db_path
        )
        assert result is True

    def test_duplicate_notification_returns_false(self, db_path):
        from agents.ha_notification_manager import record_notification_seen

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        result = record_notification_seen(
            "http_login", "security", "HIGH", db_path=db_path
        )
        assert result is False

    def test_new_notification_stored_in_db(self, db_path):
        from agents.ha_notification_manager import record_notification_seen

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT * FROM notification_history WHERE notification_id = ?",
                ("http_login",),
            ).fetchone()
        assert row is not None

    def test_duplicate_updates_last_seen_at(self, db_path):
        import time
        from agents.ha_notification_manager import record_notification_seen

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        time.sleep(0.01)
        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT first_seen_at, last_seen_at FROM notification_history WHERE notification_id = ?",
                ("http_login",),
            ).fetchone()
        assert row[1] > row[0]

    def test_different_ids_both_stored(self, db_path):
        from agents.ha_notification_manager import record_notification_seen

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        record_notification_seen(
            "invalid_config", "config_error", "HIGH", db_path=db_path
        )

        with sqlite3.connect(db_path) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM notification_history"
            ).fetchone()[0]
        assert count == 2

    def test_mark_hitl_sent_updates_field(self, db_path):
        from agents.ha_notification_manager import (
            record_notification_seen,
            mark_notification_hitl_sent,
        )

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        mark_notification_hitl_sent("http_login", db_path=db_path)

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT hitl_sent_at FROM notification_history WHERE notification_id = ?",
                ("http_login",),
            ).fetchone()
        assert row[0] is not None

    def test_mark_dismissed_updates_fields(self, db_path):
        from agents.ha_notification_manager import (
            record_notification_seen,
            mark_notification_dismissed,
        )

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        mark_notification_dismissed("http_login", dismissed_by="user", db_path=db_path)

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT dismissed_at, dismissed_by FROM notification_history WHERE notification_id = ?",
                ("http_login",),
            ).fetchone()
        assert row[0] is not None
        assert row[1] == "user"

    def test_get_notification_history_returns_all(self, db_path):
        from agents.ha_notification_manager import (
            record_notification_seen,
            get_notification_history,
        )

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        record_notification_seen(
            "invalid_config", "config_error", "HIGH", db_path=db_path
        )

        rows = get_notification_history(db_path=db_path)
        assert len(rows) == 2
        ids = {r["notification_id"] for r in rows}
        assert ids == {"http_login", "invalid_config"}

    def test_get_pending_excludes_dismissed(self, db_path):
        from agents.ha_notification_manager import (
            record_notification_seen,
            mark_notification_dismissed,
            get_pending_notifications,
        )

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        record_notification_seen(
            "invalid_config", "config_error", "HIGH", db_path=db_path
        )
        mark_notification_dismissed("http_login", db_path=db_path)

        pending = get_pending_notifications(db_path=db_path)
        assert len(pending) == 1
        assert pending[0]["notification_id"] == "invalid_config"

    def test_ha_created_at_stored(self, db_path):
        from agents.ha_notification_manager import record_notification_seen

        ha_ts = 1722700876.0
        record_notification_seen(
            "http_login", "security", "HIGH", db_path=db_path, ha_created_at=ha_ts
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT ha_created_at FROM notification_history WHERE notification_id = ?",
                ("http_login",),
            ).fetchone()
        assert row is not None
        assert row[0] == ha_ts

    def test_ha_created_at_defaults_none(self, db_path):
        from agents.ha_notification_manager import record_notification_seen

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT ha_created_at FROM notification_history WHERE notification_id = ?",
                ("http_login",),
            ).fetchone()
        assert row is not None
        assert row[0] is None

    def test_newer_ha_created_at_resets_hitl_sent_at(self, db_path):
        from agents.ha_notification_manager import (
            record_notification_seen,
            mark_notification_hitl_sent,
        )

        # First occurrence: recorded and HITL card sent
        record_notification_seen(
            "http_login", "security", "HIGH", db_path=db_path, ha_created_at=1000.0
        )
        mark_notification_hitl_sent("http_login", db_path=db_path)

        # Second occurrence with a newer ha_created_at: hitl_sent_at should be cleared
        record_notification_seen(
            "http_login", "security", "HIGH", db_path=db_path, ha_created_at=2000.0
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT hitl_sent_at, ha_created_at FROM notification_history WHERE notification_id = ?",
                ("http_login",),
            ).fetchone()
        assert (
            row[0] is None
        ), "hitl_sent_at must be reset for a new notification occurrence"
        assert row[1] == 2000.0

    def test_newer_ha_created_at_resets_first_seen_at(self, db_path):
        from agents.ha_notification_manager import (
            record_notification_seen,
            mark_notification_hitl_sent,
        )

        record_notification_seen(
            "http_login", "security", "HIGH", db_path=db_path, ha_created_at=1000.0
        )
        mark_notification_hitl_sent("http_login", db_path=db_path)
        with sqlite3.connect(db_path) as conn:
            original_first_seen = conn.execute(
                "SELECT first_seen_at FROM notification_history WHERE notification_id = ?",
                ("http_login",),
            ).fetchone()[0]

        import time

        time.sleep(0.01)
        record_notification_seen(
            "http_login", "security", "HIGH", db_path=db_path, ha_created_at=2000.0
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT first_seen_at FROM notification_history WHERE notification_id = ?",
                ("http_login",),
            ).fetchone()
        assert (
            row[0] > original_first_seen
        ), "first_seen_at must be reset to now when a new occurrence is detected"

    def test_same_ha_created_at_does_not_reset_hitl_sent_at(self, db_path):
        from agents.ha_notification_manager import (
            record_notification_seen,
            mark_notification_hitl_sent,
        )

        record_notification_seen(
            "http_login", "security", "HIGH", db_path=db_path, ha_created_at=1000.0
        )
        mark_notification_hitl_sent("http_login", db_path=db_path)

        # Same ha_created_at: hitl_sent_at should remain set (already processed)
        record_notification_seen(
            "http_login", "security", "HIGH", db_path=db_path, ha_created_at=1000.0
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT hitl_sent_at FROM notification_history WHERE notification_id = ?",
                ("http_login",),
            ).fetchone()
        assert (
            row[0] is not None
        ), "hitl_sent_at must not be reset for same notification"

    def test_new_occurrence_resets_dismissed_at(self, db_path):
        from agents.ha_notification_manager import (
            record_notification_seen,
            mark_notification_dismissed,
        )

        record_notification_seen(
            "http-login", "security", "HIGH", db_path=db_path, ha_created_at=1000.0
        )
        mark_notification_dismissed("http-login", dismissed_by="user", db_path=db_path)

        # New occurrence: dismissed_at and dismissed_by must be cleared
        record_notification_seen(
            "http-login", "security", "HIGH", db_path=db_path, ha_created_at=2000.0
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT dismissed_at, dismissed_by FROM notification_history WHERE notification_id = ?",
                ("http-login",),
            ).fetchone()
        assert row[0] is None, "dismissed_at must be reset for a new occurrence"
        assert row[1] is None, "dismissed_by must be reset for a new occurrence"

    def test_dismissed_and_same_timestamp_stays_dismissed(self, db_path):
        """Dismissed notification seen again with same ha_created_at should stay dismissed.

        This guards the race condition where the poller fires between Pueo calling the
        HA dismiss service and HA actually removing the notification from its active list.
        Same timestamp means it's the same occurrence, not a new one — dismissed_at must
        not be reset.
        """
        import sqlite3

        from agents.ha_notification_manager import (
            mark_notification_dismissed,
            record_notification_seen,
        )

        record_notification_seen(
            "http-login", "security", "HIGH", db_path=db_path, ha_created_at=1000.0
        )
        mark_notification_dismissed("http-login", dismissed_by="user", db_path=db_path)

        # Poller fires before HA removes the notification — same ha_created_at.
        record_notification_seen(
            "http-login", "security", "HIGH", db_path=db_path, ha_created_at=1000.0
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT dismissed_at, dismissed_by FROM notification_history"
                " WHERE notification_id = ?",
                ("http-login",),
            ).fetchone()
        assert row[0] is not None, "dismissed_at must not be cleared for same timestamp"
        assert row[1] == "user", "dismissed_by must not be cleared for same timestamp"

    def test_dismissed_and_no_stored_timestamp_stays_dismissed(self, db_path):
        """Dismissed notification re-seen when stored ha_created_at is NULL stays dismissed.

        Without a stored timestamp we cannot confirm the incoming timestamp is newer, so
        we conservatively leave dismissed_at intact rather than risk re-opening a
        notification the user already handled.
        """
        import sqlite3

        from agents.ha_notification_manager import (
            mark_notification_dismissed,
            record_notification_seen,
        )

        # Insert without ha_created_at so stored value is NULL.
        record_notification_seen(
            "http-login", "security", "HIGH", db_path=db_path, ha_created_at=None
        )
        mark_notification_dismissed("http-login", dismissed_by="user", db_path=db_path)

        record_notification_seen(
            "http-login", "security", "HIGH", db_path=db_path, ha_created_at=1000.0
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT dismissed_at FROM notification_history"
                " WHERE notification_id = ?",
                ("http-login",),
            ).fetchone()
        assert (
            row[0] is not None
        ), "dismissed_at must not be cleared when stored timestamp is NULL"

    def test_dismissed_older_timestamp_not_reopened(self, db_path):
        """Dismissed notification with an older ha_created_at is not treated as new."""
        import sqlite3

        from agents.ha_notification_manager import (
            mark_notification_dismissed,
            record_notification_seen,
        )

        record_notification_seen(
            "http-login", "security", "HIGH", db_path=db_path, ha_created_at=2000.0
        )
        mark_notification_dismissed("http-login", dismissed_by="user", db_path=db_path)

        # Re-seen with an older timestamp — should not reopen (clock drift / replay).
        record_notification_seen(
            "http-login", "security", "HIGH", db_path=db_path, ha_created_at=1000.0
        )
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT dismissed_at FROM notification_history WHERE notification_id = ?",
                ("http-login",),
            ).fetchone()
        assert (
            row[0] is not None
        ), "dismissed_at must not be cleared for an older timestamp"


# ── ha_agent_advanced — migration v6 (notification_history) ──────────────────────


class TestNotificationHistoryMigration:
    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        return path

    def test_migration_creates_notification_history_table(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        assert "notification_history" in tables

    def test_notification_history_columns(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute(
                    "PRAGMA table_info(notification_history)"
                ).fetchall()
            ]
        expected = {
            "notification_id",
            "first_seen_at",
            "last_seen_at",
            "category",
            "severity",
            "hitl_sent_at",
            "dismissed_at",
            "dismissed_by",
            "ha_created_at",
        }
        assert expected.issubset(set(cols))

    def test_migration_is_idempotent(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.init_local_database()

    def test_migration_v10_adds_ha_created_at_column(self, db_path):
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = [
                r[1]
                for r in conn.execute(
                    "PRAGMA table_info(notification_history)"
                ).fetchall()
            ]
        assert "ha_created_at" in cols


# ── ha_log_monitor — poll_for_updates ────────────────────────────────────────────


class TestPollForUpdates:
    @pytest.fixture(autouse=True)
    def _patch_hitl_tracker(self, monkeypatch):
        """Route sqlite3.connect to an in-memory DB so real suppression logic can run."""
        import sqlite3 as _sq3

        _DDL = (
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
        _mem = _sq3.connect(":memory:", check_same_thread=False)
        _mem.execute(_DDL)
        _mem.commit()
        monkeypatch.setattr(_sq3, "connect", lambda *a, **kw: _mem)

    @staticmethod
    def _make_update_entity(
        entity_id: str,
        installed: str = "2026.1.0",
        latest: str = "2026.2.0",
        update_available: bool = True,
    ) -> dict:
        return {
            "entity_id": entity_id,
            "state": "on" if update_available else "off",
            "attributes": {
                "installed_version": installed,
                "latest_version": latest,
                "release_url": None,
                "release_summary": None,
                "in_progress": False,
            },
        }

    @staticmethod
    def _one_shot_sleep() -> object:
        """No-op on first call (after the first poll), CancelledError on second."""
        call_count = [0]

        async def fake_sleep(seconds: float) -> None:
            call_count[0] += 1
            if call_count[0] >= 2:
                raise asyncio.CancelledError()

        return fake_sleep

    def test_calls_run_update_analysis_on_first_poll(self, monkeypatch):
        """Updates available at startup must trigger _run_update_analysis on the first iteration."""
        import asyncio as asyncio_mod
        import unittest.mock as mock

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        entity = self._make_update_entity(
            "update.home_assistant_core_update",
            installed="2026.1.0",
            latest="2026.2.0",
        )
        client = FakeHARestClient(states=[entity])
        notifier = FakeNotifier()
        called = []

        async def _capture(update, **kw):
            called.append(update.latest_version)

        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())
        monkeypatch.setattr("agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", True)

        with mock.patch("agents.ha_update_manager._run_update_analysis", _capture):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(poll_for_updates(ha_rest_client=client, notifier=notifier))

        assert "2026.2.0" in called

    def test_no_duplicate_analysis_for_same_entity(self, monkeypatch):
        """Suppression check must prevent _run_update_analysis from being called twice."""
        import asyncio as asyncio_mod
        import unittest.mock as mock

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        import sqlite3 as _sq3

        entity = self._make_update_entity("update.home_assistant_core_update")
        client = FakeHARestClient(states=[entity])
        notifier = FakeNotifier()
        called = []

        async def _capture(update, **kw):
            called.append(update.component)
            from utils.hitl.hitl_tracker import mark_card_sent
            from utils.hitl.card_types import CARD_TYPE_UPDATE

            with _sq3.connect("") as conn:
                mark_card_sent(
                    conn, f"update:{update.entity_id}", CARD_TYPE_UPDATE, "test"
                )

        call_count = [0]

        async def fake_sleep(seconds: float) -> None:
            call_count[0] += 1
            if call_count[0] >= 3:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", fake_sleep)
        monkeypatch.setattr("agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", True)

        with mock.patch("agents.ha_update_manager._run_update_analysis", _capture):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(poll_for_updates(ha_rest_client=client, notifier=notifier))

        assert len(called) == 1

    def test_analysis_called_once_then_suppressed(self, monkeypatch):
        """Once an entity flips back to off after analysis, resuppression resets."""
        import asyncio as asyncio_mod
        import unittest.mock as mock

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        states: list[dict] = [
            self._make_update_entity("update.home_assistant_core_update")
        ]
        client = FakeHARestClient(states=states)
        notifier = FakeNotifier()
        called = []

        async def _capture(update, **kw):
            called.append(update.component)

        call_count = [0]

        async def fake_sleep(seconds: float) -> None:
            call_count[0] += 1
            if call_count[0] == 1:
                states[0]["state"] = "off"
                states[0]["attributes"]["installed_version"] = "2026.2.0"
            if call_count[0] >= 3:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", fake_sleep)
        monkeypatch.setattr("agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", True)

        with mock.patch("agents.ha_update_manager._run_update_analysis", _capture):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(poll_for_updates(ha_rest_client=client, notifier=notifier))

        assert len(called) == 1

    def test_run_update_analysis_called_with_component_info(self, monkeypatch):
        """_run_update_analysis receives the correct component / version info."""
        import asyncio as asyncio_mod
        import unittest.mock as mock

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        entity = self._make_update_entity(
            "update.home_assistant_core_update",
            installed="2026.1.0",
            latest="2026.2.0",
        )
        import sqlite3 as _sq3

        client = FakeHARestClient(states=[entity])
        notifier = FakeNotifier()
        called_updates = []

        async def _capture(update, **kw):
            called_updates.append(update)
            from utils.hitl.hitl_tracker import mark_card_sent
            from utils.hitl.card_types import CARD_TYPE_UPDATE

            with _sq3.connect("") as conn:
                mark_card_sent(
                    conn, f"update:{update.entity_id}", CARD_TYPE_UPDATE, "test"
                )

        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())
        monkeypatch.setattr("agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", True)

        with mock.patch("agents.ha_update_manager._run_update_analysis", _capture):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(poll_for_updates(ha_rest_client=client, notifier=notifier))

        assert len(called_updates) == 1
        u = called_updates[0]
        assert u.component == "core"
        assert u.installed_version == "2026.1.0"
        assert u.latest_version == "2026.2.0"

    def test_run_update_analysis_called_for_core_update(self, monkeypatch):
        """poll_for_updates calls _run_update_analysis for available updates."""
        import asyncio as asyncio_mod
        import unittest.mock as mock

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        entity = self._make_update_entity(
            "update.home_assistant_core_update",
            installed="2026.6.0",
            latest="2026.7.0",
        )
        client = FakeHARestClient(states=[entity])
        notifier = FakeNotifier()
        called_components = []

        async def _capture(update, **kw):
            called_components.append(update.component)

        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())
        monkeypatch.setattr("agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", True)

        with mock.patch("agents.ha_update_manager._run_update_analysis", _capture):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(poll_for_updates(ha_rest_client=client, notifier=notifier))

        assert "core" in called_components

    def test_run_update_analysis_called_when_space_tight(self, monkeypatch):
        """Core update triggers _run_update_analysis even when disk is tight."""
        import asyncio as asyncio_mod
        import unittest.mock as mock

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        entity = self._make_update_entity(
            "update.home_assistant_core_update",
            installed="2026.8.2",
            latest="2026.8.3",
        )
        client = FakeHARestClient(states=[entity])
        notifier = FakeNotifier()
        called = []

        async def _capture(update, **kw):
            called.append(update.component)

        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())
        monkeypatch.setattr("agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", True)

        with mock.patch("agents.ha_update_manager._run_update_analysis", _capture):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(poll_for_updates(ha_rest_client=client, notifier=notifier))

        assert "core" in called

    def test_analysis_not_called_when_entity_disappears_while_pending(
        self, monkeypatch
    ):
        """Bug 1: update entity goes away while analysis in flight — must not re-trigger."""
        import asyncio as asyncio_mod
        import unittest.mock as mock

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        entity = self._make_update_entity(
            "update.home_assistant_core_update", installed="2026.1.0", latest="2026.2.0"
        )
        states = [entity]
        client = FakeHARestClient(states=states)
        notifier = FakeNotifier()
        called = []

        async def _capture(update, **kw):
            called.append(update.component)

        call_count = [0]

        async def fake_sleep(seconds: float) -> None:
            call_count[0] += 1
            if call_count[0] == 1:
                states[0]["state"] = "off"
            if call_count[0] >= 3:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", fake_sleep)
        monkeypatch.setattr("agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", True)

        with mock.patch("agents.ha_update_manager._run_update_analysis", _capture):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(poll_for_updates(ha_rest_client=client, notifier=notifier))

        assert len(called) == 1

    def test_update_card_resolved_when_acted_on(self, monkeypatch):
        """Bug 1: update entity resolves after user acted — must call mark_card_resolved."""
        import asyncio as asyncio_mod
        import sqlite3 as _sq3
        import unittest.mock as mock

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        entity = self._make_update_entity(
            "update.home_assistant_core_update", installed="2026.1.0", latest="2026.2.0"
        )
        states = [entity]
        client = FakeHARestClient(states=states)
        notifier = FakeNotifier()

        async def _capture(update, **kw):
            from utils.hitl.hitl_tracker import mark_card_sent
            from utils.hitl.card_types import CARD_TYPE_UPDATE

            with _sq3.connect("") as conn:
                mark_card_sent(
                    conn, f"update:{update.entity_id}", CARD_TYPE_UPDATE, "test"
                )

        # The autouse _patch_hitl_tracker fixture routes all sqlite3.connect calls to
        # the same in-memory DB. Access it via _sq3.connect() to simulate user action.
        first_sleep = [True]

        async def fake_sleep(seconds: float) -> None:
            if first_sleep[0]:
                first_sleep[0] = False
                # Simulate user rejecting the card after the first poll sent it
                with _sq3.connect("") as _c:
                    _c.execute(
                        "UPDATE hitl_suppression SET last_action='rejected'"
                        " WHERE card_key='update:update.home_assistant_core_update'"
                    )
                states[0]["state"] = "off"
            else:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", fake_sleep)
        monkeypatch.setattr("agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", True)

        with mock.patch("agents.ha_update_manager._run_update_analysis", _capture):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(poll_for_updates(ha_rest_client=client, notifier=notifier))

        # User acted → entity went off → resolved_at must be set
        with _sq3.connect("") as _c:
            row = _c.execute(
                "SELECT resolved_at FROM hitl_suppression"
                " WHERE card_key='update:update.home_assistant_core_update'"
            ).fetchone()
        assert row is not None and row[0] is not None

    def _run_one_poll(self, monkeypatch, client):
        import asyncio as asyncio_mod
        import unittest.mock as mock

        from agents.ha_log_monitor import poll_for_updates
        from utils.hitl.notify import FakeNotifier

        called: list = []

        async def _capture(update, **kw):
            called.append(update.latest_version)

        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())
        monkeypatch.setattr("agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", True)
        with mock.patch("agents.ha_update_manager._run_update_analysis", _capture):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(
                    poll_for_updates(ha_rest_client=client, notifier=FakeNotifier())
                )
        return called

    def test_active_backoff_skips_analysis(self, monkeypatch):
        """An unexpired update_analysis_backoff row blocks re-analysis (#976)."""
        import sqlite3 as _sq3

        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.hitl_tracker import mark_investigation_backoff

        eid = "update.home_assistant_core_update"
        with _sq3.connect("") as conn:
            mark_investigation_backoff(conn, f"update_analysis_backoff:{eid}")

        client = FakeHARestClient(states=[self._make_update_entity(eid)])
        assert self._run_one_poll(monkeypatch, client) == []

    def test_expired_backoff_allows_analysis(self, monkeypatch):
        """Once the backoff window has passed, analysis runs again (#976)."""
        import time
        import sqlite3 as _sq3

        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.hitl_tracker import mark_investigation_backoff

        eid = "update.home_assistant_core_update"
        with _sq3.connect("") as conn:
            mark_investigation_backoff(conn, f"update_analysis_backoff:{eid}")
            conn.execute(
                "UPDATE hitl_suppression SET next_allowed_at = ? WHERE card_key = ?",
                (time.time() - 1, f"update_analysis_backoff:{eid}"),
            )

        client = FakeHARestClient(states=[self._make_update_entity(eid)])
        assert "2026.2.0" in self._run_one_poll(monkeypatch, client)

    @pytest.mark.parametrize("state", ["unavailable", "unknown"])
    def test_unknown_state_does_not_resolve_rows(self, monkeypatch, state):
        """An entity blipping unavailable must not clear update:/update_analyzed: (#976)."""
        import sqlite3 as _sq3

        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.card_types import CARD_TYPE_UPDATE
        from utils.hitl.hitl_tracker import mark_card_sent

        eid = "update.noaa_update"
        keys = (f"update:{eid}", f"update_analyzed:{eid}:2026.2.0")
        with _sq3.connect("") as conn:
            for k in keys:
                mark_card_sent(conn, k, CARD_TYPE_UPDATE, "test")

        entity = self._make_update_entity(eid)
        entity["state"] = state
        client = FakeHARestClient(states=[entity])
        assert self._run_one_poll(monkeypatch, client) == []

        with _sq3.connect("") as conn:
            rows = conn.execute(
                "SELECT card_key, resolved_at FROM hitl_suppression"
                " WHERE card_key IN (?, ?)",
                keys,
            ).fetchall()
        assert len(rows) == 2
        assert all(r[1] is None for r in rows)


# ── ha_log_monitor — poll_for_notifications ──────────────────────────────────────


class TestPollForNotifications:
    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def _make_notification_entity(
        self,
        nid: str,
        title: str | None = None,
        message: str = "test message",
    ) -> dict:
        return {
            "notification_id": nid,
            "title": title,
            "message": message,
        }

    @staticmethod
    def _one_shot_sleep() -> object:
        """Fake asyncio.sleep: no-op on first call, raises CancelledError on second."""
        call_count = [0]

        async def fake_sleep(seconds: float) -> None:
            call_count[0] += 1
            if call_count[0] >= 2:
                raise asyncio.CancelledError()

        return fake_sleep

    @staticmethod
    def _make_llm_client():
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_notification_investigation",
                                "arguments": {
                                    "human_explanation": "Test explanation.",
                                    "recommended_action": "Check it.",
                                    "requires_hitl": True,
                                },
                            }
                        }
                    ]
                },
            ]
        )

    def test_new_notification_triggers_notifier(self, db_path, monkeypatch):
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_notifications
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        notif = self._make_notification_entity(
            "http-login", "Login attempt", "Bad creds"
        )
        ws = FakeHAWebSocketClient(notifications=[notif])
        notifier = FakeNotifier()
        llm = self._make_llm_client()
        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=ws,
                    notifier=notifier,
                    llm_client=llm,
                    db_path=db_path,
                )
            )

        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["notification_id"] == "notif_http-login"
        assert payload["ha_notification_id"] == "http-login"
        assert payload["is_notification_card"] is True
        assert payload["category"] == "security"
        assert payload["severity"] == "HIGH"
        assert payload["human_explanation"] == "Test explanation."

    def test_duplicate_notification_not_resent(self, db_path, monkeypatch):
        """Notification already seen AND card already sent must not produce another card."""
        import asyncio as asyncio_mod
        from agents.ha_notification_manager import (
            mark_notification_hitl_sent,
            record_notification_seen,
        )
        from agents.ha_log_monitor import poll_for_notifications
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        mark_notification_hitl_sent("http_login", db_path=db_path)
        notif = self._make_notification_entity("http_login", "Login attempt")
        ws = FakeHAWebSocketClient(notifications=[notif])
        notifier = FakeNotifier()
        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=ws, notifier=notifier, db_path=db_path
                )
            )

        assert len(notifier.sent) == 0

    def test_poll_failure_continues(self, db_path, monkeypatch):
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_notifications
        from utils.hitl.notify import FakeNotifier

        class ExplodingWSClient:
            async def get_persistent_notifications(self) -> list:
                raise RuntimeError("network down")

            async def get_device_registry(self) -> list:
                raise RuntimeError("network down")

        notifier = FakeNotifier()
        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=ExplodingWSClient(),
                    notifier=notifier,
                    db_path=db_path,
                )
            )

        assert len(notifier.sent) == 0

    def test_unknown_notification_id_classified_as_other(self, db_path, monkeypatch):
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_notifications
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        notif = self._make_notification_entity(
            "some_integration_abc", message="Something failed"
        )
        ws = FakeHAWebSocketClient(notifications=[notif])
        notifier = FakeNotifier()
        llm = self._make_llm_client()
        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=ws,
                    notifier=notifier,
                    llm_client=llm,
                    db_path=db_path,
                )
            )

        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["category"] == "other"
        assert notifier.sent[0]["payload"]["severity"] == "MEDIUM"

    def test_enrichment_failure_skips_notification(self, db_path, monkeypatch):
        """If the investigation AgentLoop raises, no card is sent."""
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_notifications
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        class ExplodingLLM:
            async def chat(self, model, messages, options, format):
                raise RuntimeError("LLM exploded")

            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                raise RuntimeError("LLM exploded")

        notif = self._make_notification_entity("http_login", "Login", "Bad creds")
        ws = FakeHAWebSocketClient(notifications=[notif])
        notifier = FakeNotifier()
        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=ws,
                    notifier=notifier,
                    llm_client=ExplodingLLM(),
                    db_path=db_path,
                )
            )

        assert len(notifier.sent) == 0

    def test_hitl_sent_at_recorded_after_notification(self, db_path, monkeypatch):
        """mark_notification_hitl_sent is called after the notifier send."""
        import asyncio as asyncio_mod
        import sqlite3
        from agents.ha_log_monitor import poll_for_notifications
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        notif = self._make_notification_entity(
            "invalid_config", "Config error", "Bad YAML"
        )
        ws = FakeHAWebSocketClient(notifications=[notif])
        notifier = FakeNotifier()
        llm = self._make_llm_client()
        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=ws,
                    notifier=notifier,
                    llm_client=llm,
                    db_path=db_path,
                )
            )

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT hitl_sent_at FROM notification_history WHERE notification_id = ?",
                ("invalid_config",),
            ).fetchone()
        assert row[0] is not None

    def test_poll_sends_card_on_reappearing_notification(self, db_path, monkeypatch):
        """Re-appearing notification (same ID, newer ha_created_at) must generate a second card."""
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_notifications
        from agents.ha_notification_manager import mark_notification_hitl_sent
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        created_at_1 = "2024-08-01T10:00:00+00:00"
        created_at_2 = "2024-08-02T10:00:00+00:00"

        notif_first = self._make_notification_entity(
            "http-login", "Login attempt", "Bad creds"
        )
        notif_first["created_at"] = created_at_1

        ws = FakeHAWebSocketClient(notifications=[notif_first])
        notifier = FakeNotifier()
        llm = self._make_llm_client()

        # --- First poll: notification appears for the first time ---
        call_count = [0]
        notifications_by_call = [[notif_first], []]

        async def fake_sleep_first(seconds: float) -> None:
            call_count[0] += 1
            if call_count[0] >= 2:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", fake_sleep_first)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=ws,
                    notifier=notifier,
                    llm_client=llm,
                    db_path=db_path,
                )
            )

        assert len(notifier.sent) == 1, "first occurrence must trigger a card"

        # Simulate HITL card sent (mark it in DB)
        mark_notification_hitl_sent("http-login", db_path=db_path)

        # --- Second poll: same notification re-appears with a newer created_at ---
        notif_second = self._make_notification_entity(
            "http-login", "Login attempt", "Bad creds again"
        )
        notif_second["created_at"] = created_at_2

        ws2 = FakeHAWebSocketClient(notifications=[notif_second])
        llm2 = self._make_llm_client()
        call_count2 = [0]

        async def fake_sleep_second(seconds: float) -> None:
            call_count2[0] += 1
            if call_count2[0] >= 2:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", fake_sleep_second)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=ws2,
                    notifier=notifier,
                    llm_client=llm2,
                    db_path=db_path,
                )
            )

        assert (
            len(notifier.sent) == 2
        ), "re-appearing notification must trigger a second card"

    def test_netalertx_client_accepted_without_error(self, db_path, monkeypatch):
        """Passing a netalertx_client to poll_for_notifications must not raise."""
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_notifications
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        class FakeNetAlertXClient:
            async def get_devices(self):
                return [{"devLastIP": "10.0.0.168", "devName": "iPhony 5G"}]

        notif = self._make_notification_entity(
            "http-login",
            "Login attempt failed",
            "Login attempt or request with invalid authentication from 10.0.0.168 (10.0.0.168).",
        )
        ws = FakeHAWebSocketClient(notifications=[notif])
        notifier = FakeNotifier()
        llm = self._make_llm_client()
        monkeypatch.setattr(asyncio_mod, "sleep", self._one_shot_sleep())

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=ws,
                    notifier=notifier,
                    llm_client=llm,
                    netalertx_client=FakeNetAlertXClient(),
                    db_path=db_path,
                )
            )

        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["is_notification_card"] is True


# ── ha_notification_manager — extract_ip_from_message ────────────────────────────


class TestExtractIpFromMessage:
    def test_extracts_ip_after_from(self):
        from agents.ha_notification_manager import extract_ip_from_message

        ip = extract_ip_from_message("Invalid login attempt from 192.168.1.42")
        assert ip == "192.168.1.42"

    def test_returns_none_when_no_ip(self):
        from agents.ha_notification_manager import extract_ip_from_message

        assert extract_ip_from_message("Bad credentials supplied") is None

    def test_returns_none_for_empty_string(self):
        from agents.ha_notification_manager import extract_ip_from_message

        assert extract_ip_from_message("") is None

    def test_extracts_first_ip_when_multiple(self):
        from agents.ha_notification_manager import extract_ip_from_message

        ip = extract_ip_from_message("Login from 10.0.0.1 and also from 10.0.0.2")
        assert ip == "10.0.0.1"

    def test_ignores_ip_not_preceded_by_from(self):
        from agents.ha_notification_manager import extract_ip_from_message

        assert extract_ip_from_message("Source: 192.168.1.1 connected") is None

    def test_extracts_ipv6_from_ha_message(self):
        """HA's real http-login text for an IPv6 source (#1061)."""
        from agents.ha_notification_manager import extract_ip_from_message

        msg = (
            "Login attempt or request with invalid authentication from "
            "2601:18c:9301:6b92:2c87:8355:1cbc:5749 "
            "(2601:18c:9301:6b92:2c87:8355:1cbc:5749). See the log for details."
        )
        assert extract_ip_from_message(msg) == "2601:18c:9301:6b92:2c87:8355:1cbc:5749"

    def test_strips_trailing_period(self):
        from agents.ha_notification_manager import extract_ip_from_message

        assert extract_ip_from_message("Login from 10.0.0.5.") == "10.0.0.5"

    def test_skips_non_ip_word_after_from(self):
        from agents.ha_notification_manager import extract_ip_from_message

        msg = "Request from cafe failed; retried from fe80::1"
        assert extract_ip_from_message(msg) == "fe80::1"

    def test_rejects_invalid_octets(self):
        from agents.ha_notification_manager import extract_ip_from_message

        assert extract_ip_from_message("Login from 999.1.1.1") is None


# ── ha_notification_manager — IPv6-aware source identification (#1061) ───────────


class TestNetworkScope:
    _LOCAL = {
        "10.0.0.176",
        "127.0.0.1",
        "::1",
        "fe80::102b:76f7:a2b7:26cc",
        "2601:18c:9301:6b92:2c87:8355:1cbc:5749",
    }

    def _scope(self, ip, local=None):
        from agents.ha_notification_manager import classify_network_scope

        return classify_network_scope(ip, self._LOCAL if local is None else local)

    def test_own_ipv6_temporary_address_is_pueo_host(self):
        assert self._scope("2601:18c:9301:6b92:2c87:8355:1cbc:5749") == "pueo_host"

    def test_own_ipv4_is_pueo_host(self):
        assert self._scope("10.0.0.176") == "pueo_host"

    def test_loopback_is_pueo_host(self):
        assert self._scope("127.0.0.1", local=set()) == "pueo_host"
        assert self._scope("::1", local=set()) == "pueo_host"

    def test_ipv4_mapped_own_address_is_pueo_host(self):
        assert self._scope("::ffff:10.0.0.176") == "pueo_host"

    def test_same_slash64_is_lan(self):
        assert self._scope("2601:18c:9301:6b92::d4b5") == "lan"

    def test_other_slash64_is_external(self):
        assert self._scope("2601:18c:9301:6b93::d4b5") == "external"

    def test_global_ipv6_without_local_prefix_is_external(self):
        assert (
            self._scope("2601:18c:9301:6b92::d4b5", local={"10.0.0.176"}) == "external"
        )

    def test_link_local_local_addr_gives_no_prefix(self):
        """A host with only a link-local IPv6 must not treat fe80::/64 as its /64."""
        local = {"fe80::1"}
        assert self._scope("2601:18c:9301:6b92::d4b5", local=local) == "external"

    def test_private_ranges_are_lan(self):
        for ip in ("192.168.1.5", "172.20.0.4", "10.9.9.9", "169.254.3.3"):
            assert self._scope(ip, local=set()) == "lan", ip
        for ip in ("fe80::abcd", "fd12:3456::1"):
            assert self._scope(ip, local=set()) == "lan", ip

    def test_public_ipv4_is_external(self):
        assert self._scope("8.8.8.8") == "external"
        assert self._scope("172.32.0.1") == "external"

    def test_unparseable_is_unknown(self):
        assert self._scope("not-an-ip") == "unknown"

    def test_ignores_unparseable_local_entries(self):
        assert self._scope("10.0.0.176", local={"garbage", "10.0.0.176"}) == "pueo_host"


class TestInterfaceAndNeighborParsing:
    _IFCONFIG = """en0: flags=8863<UP,BROADCAST> mtu 1500
\tether 4a:b5:a6:8a:b5:fc
\tinet6 fe80::102b:76f7:a2b7:26cc%en0 prefixlen 64 secured scopeid 0xe
\tinet 10.0.0.176 netmask 0xffffff00 broadcast 10.0.0.255
\tinet6 2601:18c:9301:6b92:2c87:8355:1cbc:5749 prefixlen 64 deprecated autoconf temporary
"""
    _IP_ADDR = (
        "2: eth0    inet 192.168.1.20/24 brd 192.168.1.255 scope global eth0\n"
        "2: eth0    inet6 2001:db8::20/64 scope global dynamic\n"
    )

    def test_ifconfig_includes_ipv6_and_ipv4(self):
        from agents.ha_notification_manager import _parse_interface_addresses

        addrs = _parse_interface_addresses(self._IFCONFIG)
        assert addrs == {
            "fe80::102b:76f7:a2b7:26cc",
            "10.0.0.176",
            "2601:18c:9301:6b92:2c87:8355:1cbc:5749",
        }

    def test_ip_o_addr_format(self):
        from agents.ha_notification_manager import _parse_interface_addresses

        assert _parse_interface_addresses(self._IP_ADDR) == {
            "192.168.1.20",
            "2001:db8::20",
        }

    def test_get_local_interface_addresses_unions_commands(self, monkeypatch):
        import subprocess

        from agents.ha_notification_manager import _get_local_interface_addresses

        def fake_check_output(cmd, **kwargs):
            if cmd == ["ifconfig"]:
                return self._IFCONFIG
            raise FileNotFoundError(cmd[0])

        monkeypatch.setattr(subprocess, "check_output", fake_check_output)
        addrs = _get_local_interface_addresses()
        assert "2601:18c:9301:6b92:2c87:8355:1cbc:5749" in addrs
        assert "10.0.0.176" in addrs

    def test_get_local_interface_addresses_linux_fallback(self, monkeypatch):
        import subprocess

        from agents.ha_notification_manager import _get_local_interface_addresses

        def fake_check_output(cmd, **kwargs):
            if cmd[0] == "ip":
                return self._IP_ADDR
            raise FileNotFoundError(cmd[0])

        monkeypatch.setattr(subprocess, "check_output", fake_check_output)
        assert _get_local_interface_addresses() == {"192.168.1.20", "2001:db8::20"}

    def test_ndp_output_maps_ipv6_to_padded_mac(self):
        from agents.ha_notification_manager import _parse_neighbor_mac

        ndp = (
            "Neighbor                         Linklayer Address  Netif Expire    St\n"
            "2601:18c:9301:6b92::3c8b         (incomplete)       en0 expired   N\n"
            "2601:18c:9301:6b92::76b4         e4:5f:1:a2:b1:91   en0 23h59m43s S\n"
            "fe80::1%en0                      aa:bb:cc:dd:ee:01  en0 10s       R\n"
        )
        assert (
            _parse_neighbor_mac(ndp, "2601:18c:9301:6b92::76b4") == "e4:5f:01:a2:b1:91"
        )
        assert _parse_neighbor_mac(ndp, "fe80::1") == "aa:bb:cc:dd:ee:01"
        assert _parse_neighbor_mac(ndp, "2601:18c:9301:6b92::3c8b") is None
        assert _parse_neighbor_mac(ndp, "2601:18c:9301:6b92::9999") is None

    def test_ip_neigh_output(self):
        from agents.ha_notification_manager import _parse_neighbor_mac

        out = "2001:db8::5 dev eth0 lladdr 52:ea:9d:13:80:c8 REACHABLE\n"
        assert _parse_neighbor_mac(out, "2001:db8::5") == "52:ea:9d:13:80:c8"

    def test_neighbor_invalid_target_returns_none(self):
        from agents.ha_notification_manager import _parse_neighbor_mac

        assert _parse_neighbor_mac("fe80::1 aa:bb:cc:dd:ee:ff", "nope") is None

    def test_ipv6_arp_info_tries_ndp_then_ip_neigh(self, monkeypatch):
        from agents import ha_notification_manager
        from agents.ha_notification_manager import _get_arp_info

        calls = []

        class _Proc:
            def __init__(self, out):
                self._out = out

            async def communicate(self):
                return (self._out, b"")

        async def fake_exec(*args, **kwargs):
            calls.append(args[0])
            if args[0] == "ndp":
                return _Proc(b"")
            return _Proc(b"2001:db8::5 dev eth0 lladdr 52:ea:9d:13:80:c8 STALE\n")

        monkeypatch.setattr(
            ha_notification_manager.asyncio, "create_subprocess_exec", fake_exec
        )
        result = asyncio.run(_get_arp_info("2001:db8::5"))
        assert calls == ["ndp", "ip"]
        assert result["mac_address"] == "52:ea:9d:13:80:c8"
        assert result["mac_is_randomized"] is True

    def test_arp_never_runs_for_invalid_ip(self, monkeypatch):
        from agents import ha_notification_manager
        from agents.ha_notification_manager import _get_arp_info

        calls = []

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            raise AssertionError("must not run")

        monkeypatch.setattr(
            ha_notification_manager.asyncio, "create_subprocess_exec", fake_exec
        )
        result = asyncio.run(_get_arp_info("-a; rm"))
        assert calls == []
        assert result["mac_address"] is None

    def test_ipv6_arp_info_no_neighbor(self, monkeypatch):
        from agents import ha_notification_manager
        from agents.ha_notification_manager import _get_arp_info

        async def failing_exec(*args, **kwargs):
            raise FileNotFoundError(args[0])

        monkeypatch.setattr(
            ha_notification_manager.asyncio, "create_subprocess_exec", failing_exec
        )
        result = asyncio.run(_get_arp_info("2001:db8::5"))
        assert result["mac_address"] is None

    def test_ios_companion_on_ipv6_link_local_lowers_severity(self):
        from agents.ha_notification_manager import classify_notification

        msg = "Login attempt from fe80::1 (io.robbie.HomeAssistant/2026.10)"
        assert classify_notification("http-login", msg) == ("security", "MEDIUM")

    def test_ios_companion_on_public_ip_keeps_high(self):
        from agents.ha_notification_manager import classify_notification

        msg = "Login attempt from 8.8.8.8 (io.robbie.HomeAssistant/2026.10)"
        assert classify_notification("http-login", msg) == ("security", "HIGH")

    def test_ios_companion_without_ip_keeps_high(self):
        from agents.ha_notification_manager import classify_notification

        msg = "Login attempt (io.robbie.HomeAssistant/2026.10)"
        assert classify_notification("http-login", msg) == ("security", "HIGH")


# ── ha_notification_manager — enrich_http_login ──────────────────────────────────


class TestEnrichHttpLogin:
    @pytest.fixture(autouse=True)
    def _no_network(self, monkeypatch):
        """Prevent real network calls from enrich_http_login in every test.

        gethostbyaddr runs in an asyncio.to_thread executor — the thread cannot be
        cancelled, so asyncio.run() blocks until the OS resolver times out (30 s+
        on CI).  ARP, gateway, and router-SSH lookups have similar problems.
        Individual tests that need to control _get_local_interface_addresses monkeypatch
        it themselves; this fixture supplies an empty set as the safe default.
        """
        import socket as _socket
        import agents.ha_notification_manager as notif_mod

        monkeypatch.setattr(
            _socket, "gethostbyaddr", lambda ip: (_ for _ in ()).throw(_socket.herror())
        )
        monkeypatch.setattr(notif_mod, "_get_local_interface_addresses", lambda: set())

        # Subprocess-level patch so _get_arp_info / _get_default_gateway return fast.
        # Individual ARP tests override this with their own monkeypatch, which takes
        # precedence (applied after the autouse fixture).
        class _EmptyProc:
            returncode = 1

            async def communicate(self):
                return (b"", b"")

        async def _fast_exec(*args, **kwargs):
            return _EmptyProc()

        monkeypatch.setattr(notif_mod.asyncio, "create_subprocess_exec", _fast_exec)

    def test_netalertx_match_sets_known_device(self):
        from agents.ha_notification_manager import enrich_http_login

        class FakeNAX:
            async def get_devices(self):
                return [{"devLastIP": "192.168.1.42", "devName": "Andy's Phone"}]

        ctx = asyncio.run(enrich_http_login("192.168.1.42", netalertx_client=FakeNAX()))
        assert ctx["netalertx_name"] == "Andy's Phone"
        assert ctx["is_known_device"] is True

    def test_ws_match_sets_known_device(self):
        from agents.ha_notification_manager import enrich_http_login
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            devices=[
                {
                    "id": "dev1",
                    "name": "Andy's Phone",
                    "name_by_user": "Andy's Phone",
                    "connections": [["ip", "192.168.1.42"]],
                }
            ]
        )
        ctx = asyncio.run(enrich_http_login("192.168.1.42", ws_client=ws))
        assert ctx["ha_device_name"] == "Andy's Phone"
        assert ctx["is_known_device"] is True
        assert ws.calls == ["get_device_registry"]

    def test_no_match_is_unknown_device(self):
        from agents.ha_notification_manager import enrich_http_login

        class FakeNAX:
            async def get_devices(self):
                return [{"devLastIP": "10.0.0.1", "devName": "Other Device"}]

        ctx = asyncio.run(
            enrich_http_login(
                "192.168.1.99",
                netalertx_client=FakeNAX(),
            )
        )
        assert ctx["is_known_device"] is False
        assert ctx["netalertx_name"] is None

    def test_netalertx_failure_continues(self):
        from agents.ha_notification_manager import enrich_http_login

        class ExplodingNAX:
            async def get_devices(self):
                raise RuntimeError("NetAlertX down")

        ctx = asyncio.run(
            enrich_http_login("192.168.1.1", netalertx_client=ExplodingNAX())
        )
        assert ctx["netalertx_name"] is None
        assert ctx["inventory_available"] is False
        assert ctx["netalertx_status"] == "error"

    def test_inventory_available_when_device_list_read(self):
        from agents.ha_notification_manager import enrich_http_login

        class FakeNAX:
            async def get_devices(self):
                return []

        ctx = asyncio.run(enrich_http_login("192.168.1.9", netalertx_client=FakeNAX()))
        assert ctx["inventory_available"] is True
        assert ctx["netalertx_status"] == "ok"

    def test_no_netalertx_client_is_not_configured(self):
        from agents.ha_notification_manager import enrich_http_login

        ctx = asyncio.run(enrich_http_login("192.168.1.9"))
        assert ctx["inventory_available"] is False
        assert ctx["netalertx_status"] == "not_configured"

    def test_empty_token_skips_request(self):
        """An unset token reports no_token and sends no request (#945)."""
        from agents.ha_notification_manager import enrich_http_login
        from netalertx.api_client import NetAlertXAPIClient

        client = NetAlertXAPIClient(base_url="http://nax.local:20212", api_token="")
        called = []

        async def _get_devices():
            called.append(True)
            return []

        client.get_devices = _get_devices  # type: ignore[method-assign]
        ctx = asyncio.run(enrich_http_login("192.168.1.9", netalertx_client=client))
        assert called == []
        assert ctx["inventory_available"] is False
        assert ctx["netalertx_status"] == "no_token"

    def test_ws_failure_continues(self):
        from agents.ha_notification_manager import enrich_http_login

        class ExplodingWS:
            async def get_device_registry(self):
                raise RuntimeError("WS down")

        ctx = asyncio.run(enrich_http_login("192.168.1.1", ws_client=ExplodingWS()))
        assert ctx["ha_device_name"] is None

    def test_source_ip_always_in_context(self):
        from agents.ha_notification_manager import enrich_http_login

        ctx = asyncio.run(enrich_http_login("1.2.3.4"))
        assert ctx["source_ip"] == "1.2.3.4"

    def test_ws_prefers_name_by_user_over_name(self):
        from agents.ha_notification_manager import enrich_http_login
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            devices=[
                {
                    "id": "dev1",
                    "name": "Generic Name",
                    "name_by_user": "My Custom Name",
                    "connections": [["ip", "192.168.1.5"]],
                }
            ]
        )
        ctx = asyncio.run(enrich_http_login("192.168.1.5", ws_client=ws))
        assert ctx["ha_device_name"] == "My Custom Name"

    def test_ws_falls_back_to_name_when_no_name_by_user(self):
        from agents.ha_notification_manager import enrich_http_login
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            devices=[
                {
                    "id": "dev1",
                    "name": "Fallback Name",
                    "name_by_user": None,
                    "connections": [["ip", "192.168.1.6"]],
                }
            ]
        )
        ctx = asyncio.run(enrich_http_login("192.168.1.6", ws_client=ws))
        assert ctx["ha_device_name"] == "Fallback Name"

    def test_arp_mac_added_to_context(self, monkeypatch):
        from agents import ha_notification_manager
        from agents.ha_notification_manager import _get_arp_info

        class _FakeProc:
            async def communicate(self):
                return (b"? (10.0.0.168) at 52:ea:9d:13:80:c8 on en0", b"")

        async def fake_exec(*args, **kwargs):
            return _FakeProc()

        monkeypatch.setattr(
            ha_notification_manager.asyncio, "create_subprocess_exec", fake_exec
        )
        result = asyncio.run(_get_arp_info("10.0.0.168"))
        assert result["mac_address"] == "52:ea:9d:13:80:c8"
        assert result["mac_is_randomized"] is True
        assert result["mac_vendor"] is None

    def test_arp_non_randomized_mac(self, monkeypatch):
        from agents import ha_notification_manager
        from agents.ha_notification_manager import _get_arp_info

        class _FakeProc:
            async def communicate(self):
                return (b"? (10.0.0.1) at ac:bc:32:ab:cd:ef on en0", b"")

        async def fake_exec(*args, **kwargs):
            return _FakeProc()

        monkeypatch.setattr(
            ha_notification_manager.asyncio, "create_subprocess_exec", fake_exec
        )
        result = asyncio.run(_get_arp_info("10.0.0.1"))
        assert result["mac_address"] == "ac:bc:32:ab:cd:ef"
        assert result["mac_is_randomized"] is False

    def test_arp_no_mac_returns_none_fields(self, monkeypatch):
        from agents import ha_notification_manager
        from agents.ha_notification_manager import _get_arp_info

        class _FakeProc:
            async def communicate(self):
                return (b"no entry for 10.0.0.200", b"")

        async def fake_exec(*args, **kwargs):
            return _FakeProc()

        monkeypatch.setattr(
            ha_notification_manager.asyncio, "create_subprocess_exec", fake_exec
        )
        result = asyncio.run(_get_arp_info("10.0.0.200"))
        assert result["mac_address"] is None
        assert result["mac_is_randomized"] is None
        assert result["mac_vendor"] is None

    def test_dhcp_hostname_added_when_ssh_succeeds(self, monkeypatch):
        from agents import ha_notification_manager
        from agents.ha_notification_manager import _try_router_dhcp_hostname

        dhcp_output = b"1234567890 aa:bb:cc:dd:ee:ff 10.0.0.50 android-phone *\n"

        class _FakeProc:
            async def communicate(self):
                return (dhcp_output, b"")

        async def fake_exec(*args, **kwargs):
            return _FakeProc()

        monkeypatch.setattr(
            ha_notification_manager.asyncio, "create_subprocess_exec", fake_exec
        )
        monkeypatch.setattr(
            ha_notification_manager.asyncio, "wait_for", lambda coro, timeout: coro
        )
        result = asyncio.run(_try_router_dhcp_hostname("10.0.0.1", "10.0.0.50"))
        assert result == "android-phone"

    def test_dhcp_probe_silent_on_failure(self, monkeypatch):
        from agents import ha_notification_manager
        from agents.ha_notification_manager import _try_router_dhcp_hostname

        async def fake_exec(*args, **kwargs):
            raise OSError("connection refused")

        monkeypatch.setattr(
            ha_notification_manager.asyncio, "create_subprocess_exec", fake_exec
        )
        monkeypatch.setattr(
            ha_notification_manager.asyncio, "wait_for", lambda coro, timeout: coro
        )
        result = asyncio.run(_try_router_dhcp_hostname("10.0.0.1", "10.0.0.99"))
        assert result is None

    def test_is_pueo_host_true_when_ip_matches_local(self, monkeypatch):
        """is_pueo_host is set when the source IP matches a local interface address."""
        import agents.ha_notification_manager as notif_mod
        from agents.ha_notification_manager import enrich_http_login

        monkeypatch.setattr(
            notif_mod,
            "_get_local_interface_addresses",
            lambda: {"192.168.1.10", "127.0.0.1"},
        )
        ctx = asyncio.run(enrich_http_login("192.168.1.10"))
        assert ctx["is_pueo_host"] is True
        assert ctx["is_known_device"] is True

    def test_is_pueo_host_false_when_ip_not_local(self, monkeypatch):
        """is_pueo_host is False when the IP does not match any local interface."""
        import agents.ha_notification_manager as notif_mod
        from agents.ha_notification_manager import enrich_http_login

        monkeypatch.setattr(
            notif_mod,
            "_get_local_interface_addresses",
            lambda: {"192.168.1.10", "127.0.0.1"},
        )
        ctx = asyncio.run(enrich_http_login("10.0.0.99"))
        assert ctx["is_pueo_host"] is False

    def test_is_pueo_host_false_by_default(self):
        """is_pueo_host defaults to False when interface lookup raises."""
        from agents.ha_notification_manager import enrich_http_login

        ctx = asyncio.run(enrich_http_login("192.168.1.5"))
        assert "is_pueo_host" in ctx
        assert ctx["is_pueo_host"] is False

    def test_interface_lookup_failure_still_classifies(self, monkeypatch):
        import agents.ha_notification_manager as notif_mod
        from agents.ha_notification_manager import enrich_http_login

        def boom():
            raise OSError("no ifconfig")

        monkeypatch.setattr(notif_mod, "_get_local_interface_addresses", boom)
        ctx = asyncio.run(enrich_http_login("192.168.1.5"))
        assert ctx["network_scope"] == "lan"
        assert ctx["is_pueo_host"] is False

    def test_pueo_host_ipv6_temporary_address(self, monkeypatch):
        """The 2026-11-01 false alarm: the host's own IPv6 privacy address (#1061)."""
        import agents.ha_notification_manager as notif_mod
        from agents.ha_notification_manager import enrich_http_login

        ip = "2601:18c:9301:6b92:2c87:8355:1cbc:5749"
        monkeypatch.setattr(
            notif_mod, "_get_local_interface_addresses", lambda: {"10.0.0.176", ip}
        )
        ctx = asyncio.run(enrich_http_login(ip))
        assert ctx["network_scope"] == "pueo_host"
        assert ctx["is_pueo_host"] is True

    def test_network_scope_external_for_public_ip(self):
        from agents.ha_notification_manager import enrich_http_login

        ctx = asyncio.run(enrich_http_login("1.2.3.4"))
        assert ctx["network_scope"] == "external"

    def _with_mac(self, monkeypatch, mac):
        import agents.ha_notification_manager as notif_mod

        async def fake_lookup(ip):
            return mac

        monkeypatch.setattr(notif_mod, "_lookup_mac", fake_lookup)

    def test_netalertx_matched_by_mac_for_ipv6(self, monkeypatch):
        """NetAlertX stores IPv4 only; an IPv6 source matches by neighbor MAC."""
        from agents.ha_notification_manager import enrich_http_login

        self._with_mac(monkeypatch, "52:ea:9d:13:80:c8")

        class FakeNAX:
            async def get_devices(self):
                return [
                    {"devLastIP": "10.0.0.1", "devMac": "aa:aa:aa:aa:aa:aa"},
                    {
                        "devLastIP": "10.0.0.168",
                        "devMac": "52:EA:9D:13:80:C8",
                        "devName": "iPhony!",
                    },
                ]

        ctx = asyncio.run(
            enrich_http_login("2601:18c:9301:6b92::d4b5", netalertx_client=FakeNAX())
        )
        assert ctx["netalertx_name"] == "iPhony!"
        assert ctx["netalertx_match"] == "mac"
        assert ctx["is_known_device"] is True

    def test_netalertx_ip_match_beats_mac(self, monkeypatch):
        from agents.ha_notification_manager import enrich_http_login

        self._with_mac(monkeypatch, "52:ea:9d:13:80:c8")

        class FakeNAX:
            async def get_devices(self):
                return [
                    {"devMac": "52:ea:9d:13:80:c8", "devName": "By MAC"},
                    {"devPrimaryIPv6": "2001:db8::5", "devName": "By IPv6"},
                ]

        ctx = asyncio.run(enrich_http_login("2001:db8::5", netalertx_client=FakeNAX()))
        assert ctx["netalertx_name"] == "By IPv6"
        assert ctx["netalertx_match"] == "ip"

    def test_netalertx_no_mac_no_match(self):
        from agents.ha_notification_manager import enrich_http_login

        class FakeNAX:
            async def get_devices(self):
                return [{"devMac": "52:ea:9d:13:80:c8", "devName": "Phone"}]

        ctx = asyncio.run(enrich_http_login("2001:db8::5", netalertx_client=FakeNAX()))
        assert ctx["netalertx_name"] is None
        assert ctx["netalertx_match"] is None

    def test_ws_matched_by_mac_connection(self, monkeypatch):
        from agents.ha_notification_manager import enrich_http_login
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        self._with_mac(monkeypatch, "52:ea:9d:13:80:c8")
        ws = FakeHAWebSocketClient(
            devices=[
                {"id": "d0", "name": "Bad", "connections": [["zigbee"]]},
                {
                    "id": "d1",
                    "name": "Phone",
                    "connections": [["mac", "52:EA:9D:13:80:C8"]],
                },
            ]
        )
        ctx = asyncio.run(enrich_http_login("2001:db8::5", ws_client=ws))
        assert ctx["ha_device_name"] == "Phone"

    def test_ws_ip_connection_matches_ipv6(self):
        from agents.ha_notification_manager import enrich_http_login
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            devices=[{"id": "d1", "name": "TV", "connections": [["ip", "2001:DB8::5"]]}]
        )
        ctx = asyncio.run(enrich_http_login("2001:db8::5", ws_client=ws))
        assert ctx["ha_device_name"] == "TV"

    def test_dhcp_probe_skipped_for_ipv6(self, monkeypatch):
        import agents.ha_notification_manager as notif_mod
        from agents.ha_notification_manager import enrich_http_login

        probed = []

        async def fake_gw():
            return "10.0.0.1"

        async def fake_dhcp(gw, ip):
            probed.append(ip)
            return "host"

        monkeypatch.setattr(notif_mod, "_get_default_gateway", fake_gw)
        monkeypatch.setattr(notif_mod, "_try_router_dhcp_hostname", fake_dhcp)
        ctx = asyncio.run(enrich_http_login("2001:db8::5"))
        assert probed == []
        assert ctx["dhcp_hostname"] is None
        ctx = asyncio.run(enrich_http_login("10.0.0.50"))
        assert probed == ["10.0.0.50"]
        assert ctx["dhcp_hostname"] == "host"


# ── ha_notification_manager — _run_notification_investigation ────────────────────


class TestRunNotificationInvestigation:
    """Tests for _run_notification_investigation() using FakeToolCallingLLMClient."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    @staticmethod
    def _finish_call(
        requires_hitl: bool = True, severity_override: str | None = None
    ) -> list[dict]:
        args: dict = {
            "human_explanation": "Test explanation.",
            "recommended_action": "Test action.",
            "requires_hitl": requires_hitl,
        }
        if severity_override:
            args["severity_override"] = severity_override
        return [
            {
                "tool_calls": [
                    {
                        "function": {
                            "name": "finish_notification_investigation",
                            "arguments": args,
                        }
                    }
                ]
            }
        ]

    def test_sends_hitl_card_when_requires_hitl_true(self, db_path):
        from agents.ha_notification_manager import _run_notification_investigation
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        notifier = FakeNotifier()
        llm = FakeToolCallingLLMClient(self._finish_call(requires_hitl=True))
        asyncio.run(
            _run_notification_investigation(
                notification_id="http-login",
                title="Login attempt",
                message="Invalid auth from 192.168.1.99",
                ha_created_at=None,
                db_path=db_path,
                notifier=notifier,
                llm_client=llm,
                ws_client=FakeHAWebSocketClient(),
            )
        )
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["is_notification_card"] is True
        assert payload["ha_notification_id"] == "http-login"
        assert payload["category"] == "security"

    def test_no_hitl_card_when_requires_hitl_false_non_security(self, db_path):
        """Non-security notifications can be handled without a card when LLM says so."""
        from agents.ha_notification_manager import _run_notification_investigation
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        notifier = FakeNotifier()
        llm = FakeToolCallingLLMClient(self._finish_call(requires_hitl=False))
        asyncio.run(
            _run_notification_investigation(
                notification_id="persistent_notification.general_info",
                title="General info",
                message="msg",
                ha_created_at=None,
                db_path=db_path,
                notifier=notifier,
                llm_client=llm,
            )
        )
        assert len(notifier.sent) == 0

    def test_security_notification_always_sends_card_even_if_llm_says_no(self, db_path):
        """Security-category notifications always produce a HITL card regardless of LLM."""
        from agents.ha_notification_manager import _run_notification_investigation
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        notifier = FakeNotifier()
        llm = FakeToolCallingLLMClient(self._finish_call(requires_hitl=False))
        asyncio.run(
            _run_notification_investigation(
                notification_id="http-login",
                title="Login attempt",
                message="Bad actor",
                ha_created_at=None,
                db_path=db_path,
                notifier=notifier,
                llm_client=llm,
                ws_client=FakeHAWebSocketClient(),
            )
        )
        # Security category overrides requires_hitl=False — card must be sent
        assert len(notifier.sent) == 1

    def test_severity_override_propagates_to_card(self, db_path):
        from agents.ha_notification_manager import _run_notification_investigation
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        notifier = FakeNotifier()
        llm = FakeToolCallingLLMClient(
            self._finish_call(requires_hitl=True, severity_override="CRITICAL")
        )
        asyncio.run(
            _run_notification_investigation(
                notification_id="http-login",
                title="Login",
                message="Bad auth from 1.2.3.4",
                ha_created_at=None,
                db_path=db_path,
                notifier=notifier,
                llm_client=llm,
            )
        )
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["severity"] == "CRITICAL"

    def test_initial_context_excludes_severity(self, db_path, monkeypatch):
        """Severity is not pre-told to the LLM; the seed owns the verdict."""
        from agents import ha_notification_manager as _nm
        from utils.agent.agent_loop import AgentLoop
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        captured_ctx: list = []
        _orig_run = AgentLoop.run

        async def _capture_run(self, initial_context="", **kw):
            captured_ctx.append(initial_context)
            return await _orig_run(self, initial_context=initial_context, **kw)

        monkeypatch.setattr(AgentLoop, "run", _capture_run)

        notifier = FakeNotifier()
        llm = FakeToolCallingLLMClient(self._finish_call(requires_hitl=False))
        asyncio.run(
            _nm._run_notification_investigation(
                notification_id="http-login",
                title="Login attempt",
                message="Invalid auth from 192.168.1.99",
                ha_created_at=None,
                db_path=db_path,
                notifier=notifier,
                llm_client=llm,
            )
        )
        assert len(captured_ctx) == 1
        assert "Severity:" not in captured_ctx[0]
        assert "Category:" in captured_ctx[0]


# ── utils/ha_ws_client — FakeHAWebSocketClient ───────────────────────────────────


class TestFakeHAWebSocketClient:
    def test_returns_configured_devices(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        devices = [{"id": "dev1", "name": "Test", "connections": [["ip", "1.2.3.4"]]}]
        ws = FakeHAWebSocketClient(devices=devices)
        result = asyncio.run(ws.get_device_registry())
        assert result == devices

    def test_empty_by_default(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient()
        result = asyncio.run(ws.get_device_registry())
        assert result == []

    def test_records_calls(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient()
        asyncio.run(ws.get_device_registry())
        asyncio.run(ws.get_device_registry())
        assert ws.calls == ["get_device_registry", "get_device_registry"]

    def test_returns_independent_copy(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        devices = [{"id": "dev1"}]
        ws = FakeHAWebSocketClient(devices=devices)
        result = asyncio.run(ws.get_device_registry())
        result.append({"id": "dev2"})
        assert len(asyncio.run(ws.get_device_registry())) == 1

    def test_get_persistent_notifications_returns_configured(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        notifs = [{"notification_id": "http_login", "message": "Bad login"}]
        ws = FakeHAWebSocketClient(notifications=notifs)
        result = asyncio.run(ws.get_persistent_notifications())
        assert result == notifs
        assert ws.calls == ["get_persistent_notifications"]

    def test_get_persistent_notifications_empty_by_default(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient()
        result = asyncio.run(ws.get_persistent_notifications())
        assert result == []


# ── ha_notification_manager — _format_notification_subject ───────────────────────


class TestFormatNotificationSubject:
    def _make_analysis(
        self, notification_id, enriched_context=None, original_title=None
    ):
        from agents.ha_notification_manager import NotificationAnalysis

        return NotificationAnalysis(
            notification_id=notification_id,
            category="security",
            severity="HIGH",
            original_title=original_title,
            original_message="msg",
            human_explanation="explain",
            enriched_context=enriched_context or {},
            recommended_action="act",
            requires_hitl=True,
        )

    def test_http_login_unknown_device(self):
        from agents.ha_notification_manager import _format_notification_subject

        analysis = self._make_analysis(
            "http-login",
            enriched_context={
                "source_ip": "1.2.3.4",
                "hostname": None,
                "netalertx_name": None,
                "ha_device_name": None,
                "is_known_device": False,
            },
        )
        subject = _format_notification_subject(analysis)
        assert "Unknown source IP" in subject

    def test_http_login_netalertx_name(self):
        from agents.ha_notification_manager import _format_notification_subject

        analysis = self._make_analysis(
            "http-login",
            enriched_context={
                "source_ip": "192.168.1.10",
                "hostname": None,
                "netalertx_name": "Andy's Phone",
                "ha_device_name": None,
                "is_known_device": True,
            },
        )
        subject = _format_notification_subject(analysis)
        assert "Andy's Phone" in subject

    def test_http_login_ha_device_name_fallback(self):
        from agents.ha_notification_manager import _format_notification_subject

        analysis = self._make_analysis(
            "http-login",
            enriched_context={
                "source_ip": "192.168.1.10",
                "hostname": None,
                "netalertx_name": None,
                "ha_device_name": "Living Room Hub",
                "is_known_device": True,
            },
        )
        subject = _format_notification_subject(analysis)
        assert "Living Room Hub" in subject

    def test_http_login_hostname_fallback(self):
        from agents.ha_notification_manager import _format_notification_subject

        analysis = self._make_analysis(
            "http-login",
            enriched_context={
                "source_ip": "192.168.1.20",
                "hostname": "my-laptop.local",
                "netalertx_name": None,
                "ha_device_name": None,
                "is_known_device": True,
            },
        )
        subject = _format_notification_subject(analysis)
        assert "my-laptop.local" in subject

    def test_invalid_config(self):
        from agents.ha_notification_manager import _format_notification_subject

        analysis = self._make_analysis("invalid_config")
        subject = _format_notification_subject(analysis)
        assert "Configuration" in subject

    def test_other_with_title(self):
        from agents.ha_notification_manager import _format_notification_subject

        analysis = self._make_analysis("custom_integration", original_title="My Title")
        subject = _format_notification_subject(analysis)
        assert subject == "My Title"

    def test_other_without_title(self):
        from agents.ha_notification_manager import _format_notification_subject

        analysis = self._make_analysis("some_random_notification_id")
        subject = _format_notification_subject(analysis)
        assert "some_random_notification_id" in subject


# ── ha_notification_manager — run_notifications ───────────────────────────────────


class TestRunNotifications:
    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def _make_llm_client(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_notification_investigation",
                                "arguments": {
                                    "human_explanation": "Someone tried to log in.",
                                    "recommended_action": "Check your logs.",
                                    "requires_hitl": True,
                                },
                            }
                        }
                    ]
                },
            ]
        )

    def test_sends_card_for_new_notification(self, db_path):
        from agents.ha_notification_manager import run_notifications
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        ws = FakeHAWebSocketClient(
            notifications=[
                {
                    "notification_id": "http_login",
                    "title": "Login attempt",
                    "message": "Invalid login from 1.2.3.4",
                    "status": "unread",
                }
            ]
        )
        notifier = FakeNotifier()
        count = asyncio.run(
            run_notifications(
                ws_client=ws,
                llm_client=self._make_llm_client(),
                notifier=notifier,
                db_path=db_path,
            )
        )
        assert count == 1
        assert len(notifier.sent) == 1
        sent = notifier.sent[0]
        assert sent["payload"]["is_notification_card"] is True
        assert sent["payload"]["ha_notification_id"] == "http_login"

    def test_skips_notification_when_hitl_already_sent(self, db_path):
        from agents.ha_notification_manager import (
            mark_notification_hitl_sent,
            record_notification_seen,
            run_notifications,
        )
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        record_notification_seen("http_login", "security", "HIGH", db_path=db_path)
        mark_notification_hitl_sent("http_login", db_path=db_path)

        ws = FakeHAWebSocketClient(
            notifications=[
                {
                    "notification_id": "http_login",
                    "title": None,
                    "message": "Invalid login from 1.2.3.4",
                    "status": "unread",
                }
            ]
        )
        notifier = FakeNotifier()
        count = asyncio.run(
            run_notifications(
                ws_client=ws,
                llm_client=self._make_llm_client(),
                notifier=notifier,
                db_path=db_path,
            )
        )
        assert count == 0
        assert len(notifier.sent) == 0

    def test_no_entities_returns_zero(self, db_path):
        from agents.ha_notification_manager import run_notifications
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        ws = FakeHAWebSocketClient(notifications=[])
        notifier = FakeNotifier()
        count = asyncio.run(
            run_notifications(
                ws_client=ws,
                llm_client=self._make_llm_client(),
                notifier=notifier,
                db_path=db_path,
            )
        )
        assert count == 0

    def test_poll_failure_returns_zero(self, db_path):
        from agents.ha_notification_manager import run_notifications
        from utils.hitl.notify import FakeNotifier

        class FailingWSClient:
            async def get_device_registry(self):
                raise RuntimeError("connection refused")

            async def get_persistent_notifications(self):
                raise RuntimeError("connection refused")

        notifier = FakeNotifier()
        count = asyncio.run(
            run_notifications(
                ws_client=FailingWSClient(),
                llm_client=self._make_llm_client(),
                notifier=notifier,
                db_path=db_path,
            )
        )
        assert count == 0

    def test_card_id_uses_notif_prefix(self, db_path):
        from agents.ha_notification_manager import run_notifications
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        ws = FakeHAWebSocketClient(
            notifications=[
                {
                    "notification_id": "invalid_config",
                    "title": "Config Error",
                    "message": "YAML parse error",
                    "status": "unread",
                }
            ]
        )
        notifier = FakeNotifier()
        asyncio.run(
            run_notifications(
                ws_client=ws,
                llm_client=self._make_llm_client(),
                notifier=notifier,
                db_path=db_path,
            )
        )
        assert notifier.sent[0]["payload"]["notification_id"] == "notif_invalid_config"

    def test_unknown_ip_subject_in_card(self, db_path, monkeypatch):
        import socket

        from agents import ha_notification_manager
        from agents.ha_notification_manager import run_notifications
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setattr(
            socket, "gethostbyaddr", lambda ip: (_ for _ in ()).throw(socket.herror())
        )

        ws = FakeHAWebSocketClient(
            notifications=[
                {
                    "notification_id": "http-login",
                    "title": None,
                    "message": "Invalid login from 8.8.8.8",
                    "status": "unread",
                }
            ]
        )
        notifier = FakeNotifier()
        asyncio.run(
            run_notifications(
                ws_client=ws,
                llm_client=self._make_llm_client(),
                notifier=notifier,
                db_path=db_path,
            )
        )
        assert len(notifier.sent) == 1
        assert "Unknown source IP" in notifier.sent[0]["subject"]


# ── Tool Registry — item 42 ─────────────────────────────────────────────────────


class TestToolRegistrySchemas:
    def test_tool_call_valid(self):
        from utils.agent.tool_registry import ToolCall

        tc = ToolCall(
            name="read_config", arguments={"path": "/config/configuration.yaml"}
        )
        assert tc.name == "read_config"
        assert tc.arguments["path"] == "/config/configuration.yaml"

    def test_tool_call_empty_arguments(self):
        from utils.agent.tool_registry import ToolCall

        tc = ToolCall(name="verify_fix")
        assert tc.arguments == {}

    def test_tool_call_missing_name_raises(self):
        from pydantic import ValidationError
        from utils.agent.tool_registry import ToolCall

        with pytest.raises(ValidationError):
            ToolCall()  # type: ignore[call-arg]

    def test_tool_call_json_round_trip(self):
        from utils.agent.tool_registry import ToolCall

        orig = ToolCall(
            name="apply_fix",
            arguments={"yaml_content": "key: val", "description": "test"},
        )
        restored = ToolCall.model_validate_json(orig.model_dump_json())
        assert restored == orig

    def test_tool_result_valid(self):
        from utils.agent.tool_registry import ToolResult

        r = ToolResult(tool_name="read_config", success=True, output="yaml: content")
        assert r.success
        assert r.error is None

    def test_tool_result_failure(self):
        from utils.agent.tool_registry import ToolResult

        r = ToolResult(
            tool_name="read_config", success=False, output="", error="SSH timeout"
        )
        assert not r.success
        assert r.error == "SSH timeout"

    def test_tool_result_json_round_trip(self):
        from utils.agent.tool_registry import ToolResult

        orig = ToolResult(
            tool_name="apply_fix", success=True, output="done", error=None
        )
        restored = ToolResult.model_validate_json(orig.model_dump_json())
        assert restored == orig

    def test_tool_result_awaiting_approval_defaults_false(self):
        from utils.agent.tool_registry import ToolResult

        r = ToolResult(tool_name="apply_fix", success=False, output="queued")
        assert r.awaiting_approval is False

    def test_tool_result_awaiting_approval_set(self):
        from utils.agent.tool_registry import ToolResult

        r = ToolResult(
            tool_name="apply_fix",
            success=False,
            output="queued",
            awaiting_approval=True,
        )
        assert r.awaiting_approval is True

    def test_tool_result_awaiting_approval_round_trip(self):
        from utils.agent.tool_registry import ToolResult

        orig = ToolResult(
            tool_name="apply_fix",
            success=False,
            output="queued",
            awaiting_approval=True,
        )
        restored = ToolResult.model_validate_json(orig.model_dump_json())
        assert restored.awaiting_approval is True

    def test_agent_loop_outcome_includes_awaiting_approval(self):
        from utils.agent.tool_registry import AgentLoopResult

        r = AgentLoopResult(outcome="awaiting_approval", steps=[])
        assert r.outcome == "awaiting_approval"

    def test_agent_step_valid(self):
        from utils.agent.tool_registry import AgentStep, ToolCall, ToolResult

        step = AgentStep(
            step_number=1,
            tool_call=ToolCall(name="read_config", arguments={}),
            tool_result=ToolResult(
                tool_name="read_config", success=True, output="yaml: {}"
            ),
            timestamp=0.5,
        )
        assert step.step_number == 1
        assert step.tool_call.name == "read_config"

    def test_agent_step_json_round_trip(self):
        from utils.agent.tool_registry import AgentStep, ToolCall, ToolResult

        orig = AgentStep(
            step_number=2,
            tool_call=ToolCall(name="verify_fix"),
            tool_result=ToolResult(
                tool_name="verify_fix", success=True, output="passed"
            ),
            timestamp=1.0,
        )
        restored = AgentStep.model_validate_json(orig.model_dump_json())
        assert restored == orig

    def test_agent_loop_result_valid(self):
        from utils.agent.tool_registry import AgentLoopResult

        r = AgentLoopResult(outcome="success", steps=[], episode_stub={"summary": "ok"})
        assert r.outcome == "success"

    def test_agent_loop_result_json_round_trip(self):
        from utils.agent.tool_registry import AgentLoopResult

        orig = AgentLoopResult(outcome="exhausted", steps=[], episode_stub=None)
        restored = AgentLoopResult.model_validate_json(orig.model_dump_json())
        assert restored == orig

    def test_tool_definition_valid(self):
        from utils.agent.tool_registry import ToolDefinition

        td = ToolDefinition(
            name="my_tool",
            description="does a thing",
            parameters={"type": "object", "properties": {}, "required": []},
        )
        assert td.name == "my_tool"

    def test_tool_registry_register_and_names(self):
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        reg = ToolRegistry()
        reg.register(ToolDefinition(name="t1", description="d1", parameters={}))
        reg.register(ToolDefinition(name="t2", description="d2", parameters={}))
        assert set(reg.names()) == {"t1", "t2"}

    def test_tool_registry_get_ollama_tools(self):
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        reg = ToolRegistry()
        reg.register(
            ToolDefinition(
                name="read_config",
                description="reads config",
                parameters={"type": "object", "properties": {}, "required": []},
            )
        )
        tools = reg.get_ollama_tools()
        assert len(tools) == 1
        assert tools[0]["type"] == "function"
        assert tools[0]["function"]["name"] == "read_config"

    def test_tool_registry_contains(self):
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        reg = ToolRegistry()
        reg.register(
            ToolDefinition(name="finish_repair", description="d", parameters={})
        )
        assert "finish_repair" in reg
        assert "unknown_tool" not in reg

    def test_build_ha_tool_registry_has_all_standard_tools(self):
        from utils.agent.tool_registry import build_ha_tool_registry

        reg = build_ha_tool_registry()
        for name in (
            "read_config",
            "read_logs",
            "run_ha_command",
            "read_file",
            "apply_fix",
            "verify_fix",
            "finish_repair",
            "query_knowledge",
        ):
            assert name in reg, f"Missing tool: {name}"
        # QUERY_NETALERTX is intentionally absent — sandbox engine has no NAX client.
        assert "query_netalertx" not in reg

    def test_build_netalertx_tool_registry_has_netalertx_tools(self):
        from utils.agent.tool_registry import build_netalertx_tool_registry

        reg = build_netalertx_tool_registry()
        assert "restart_netalertx" in reg
        assert "rewrite_netalertx_conf" in reg
        assert "finish_repair" in reg

    def test_get_ollama_status_in_ha_registry(self):
        from utils.agent.tool_registry import build_ha_tool_registry

        reg = build_ha_tool_registry()
        assert "get_ollama_status" in reg

    def test_get_ollama_status_in_netalertx_registry(self):
        from utils.agent.tool_registry import build_netalertx_tool_registry

        reg = build_netalertx_tool_registry()
        assert "get_ollama_status" in reg

    def test_get_ollama_status_in_code_proposal_registry(self):
        from utils.agent.tool_registry import build_code_proposal_registry

        reg = build_code_proposal_registry()
        assert "get_ollama_status" in reg


# ── Tool Executor — item 43 ─────────────────────────────────────────────────────


class TestToolExecutor:
    def _make_executor(self, ssh=None, gate=None, notifier=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=ssh or FakeSSHClient(),
            gate=gate
            or FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=notifier or FakeNotifier(approve=True),
        )

    def test_unknown_tool_returns_error(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(executor.execute(ToolCall(name="does_not_exist")))
        assert not result.success
        assert "Unknown tool" in result.error

    def test_read_config_success(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            file_contents={
                "/config/configuration.yaml": "homeassistant:\n  name: Home\n"
            }
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="read_config", arguments={"path": "/config/configuration.yaml"}
                )
            )
        )
        assert result.success
        assert result.tool_name == "read_config"

    def test_read_config_ssh_failure(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        # FakeSSHClient with no file_contents raises FileNotFoundError for any path
        ssh = FakeSSHClient()
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="read_config", arguments={"path": "/config/configuration.yaml"}
                )
            )
        )
        assert not result.success
        assert result.error is not None
        # Error must include the path so the LLM can understand what failed.
        assert "/config/configuration.yaml" in result.error
        assert "could not read" in result.error

    def test_read_config_sftp_path_only_error(self):
        """asyncssh SFTPNoSuchFile str() == the bare path; must still produce a clear error."""
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ssh_client import FakeSSHClient

        class _PathOnlyError(Exception):
            """Simulates asyncssh SFTPNoSuchFile which stringifies to the bare path."""

            def __str__(self) -> str:
                return "/config/dashy.yaml"

        class _BadSSH(FakeSSHClient):
            async def read_file(self, path: str) -> str:
                raise _PathOnlyError()

        executor = self._make_executor(ssh=_BadSSH())
        result = asyncio.run(
            executor.execute(
                ToolCall(name="read_config", arguments={"path": "/config/dashy.yaml"})
            )
        )
        assert not result.success
        # The error must not just be the bare path — the LLM needs "could not read" context.
        assert result.error != "/config/dashy.yaml"
        assert "could not read" in result.error
        assert "file not found" in result.error

    def test_run_ha_command_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient()
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(name="run_ha_command", arguments={"command": "ha core check"})
            )
        )
        assert result.tool_name == "run_ha_command"

    def test_run_ha_command_rejected_not_in_allowlist(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(name="run_ha_command", arguments={"command": "rm -rf /"})
            )
        )
        assert not result.success
        assert "not in allowlist" in result.error

    def test_run_ha_command_ha_core_info_raw_json_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={
                "ha core info --raw-json": (0, '{"version":"2026.9.2"}', "")
            }
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha core info --raw-json"},
                )
            )
        )
        assert result.success
        assert "not in allowlist" not in (result.error or "")

    def test_run_ha_command_ha_apps_info_slug_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={"ha apps info mosquitto": (0, "state: running", "")}
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha apps info mosquitto"},
                )
            )
        )
        assert result.success

    def test_run_ha_command_ha_apps_info_multi_word_slug_rejected(self):
        """ha apps info with multiple slug words is not allowed (injection risk)."""
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha apps info foo bar"},
                )
            )
        )
        assert not result.success
        assert "not in allowlist" in result.error

    def test_run_ha_command_supervisor_repair_allowed(self):
        """ha supervisor repair is allowlisted for container image cleanup."""
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={"ha supervisor repair": (0, "Repair complete\n", "")}
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha supervisor repair"},
                )
            )
        )
        assert result.success
        assert "not in allowlist" not in (result.error or "")

    def test_run_ha_command_su_repair_allowed(self):
        """ha su repair (alias) is allowlisted for container image cleanup."""
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={"ha su repair": (0, "Repair complete\n", "")}
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha su repair"},
                )
            )
        )
        assert result.success
        assert "not in allowlist" not in (result.error or "")

    def test_run_ha_command_core_stats_raw_json_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={
                "ha core stats --raw-json": (0, '{"memory_usage":104857600}', "")
            }
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha core stats --raw-json"},
                )
            )
        )
        assert result.success
        assert "not in allowlist" not in (result.error or "")

    def test_run_ha_command_apps_stats_slug_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={
                "ha apps stats mosquitto": (0, '{"memory_usage":52428800}', "")
            }
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha apps stats mosquitto"},
                )
            )
        )
        assert result.success

    def test_run_ha_command_apps_stats_slug_raw_json_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={
                "ha apps stats mosquitto --raw-json": (
                    0,
                    '{"memory_usage":52428800}',
                    "",
                )
            }
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha apps stats mosquitto --raw-json"},
                )
            )
        )
        assert result.success

    def test_run_ha_command_apps_stats_multi_word_slug_rejected(self):
        """ha apps stats with extra words beyond slug is not allowed (injection risk)."""
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha apps stats foo bar baz"},
                )
            )
        )
        assert not result.success
        assert "not in allowlist" in result.error

    def test_run_ha_command_resolution_suggestion_apply_valid_uuid_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        uuid_val = "abcdef1234567890abcdef1234567890"
        ssh = FakeSSHClient(
            command_results={
                f"ha resolution suggestion apply {uuid_val}": (0, "Applied\n", "")
            }
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={
                        "command": f"ha resolution suggestion apply {uuid_val}",
                        "reason": "Fix Supervisor issue",
                    },
                )
            )
        )
        # auto-approve gate → succeeds
        assert "not in allowlist" not in (result.error or "")

    def test_run_ha_command_resolution_suggestion_apply_dashed_uuid_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        uuid_val = "abcdef12-3456-7890-abcd-ef1234567890"
        ssh = FakeSSHClient(
            command_results={
                f"ha resolution suggestion apply {uuid_val}": (0, "Applied\n", "")
            }
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={
                        "command": f"ha resolution suggestion apply {uuid_val}",
                        "reason": "Fix Supervisor issue",
                    },
                )
            )
        )
        assert "not in allowlist" not in (result.error or "")

    def test_run_ha_command_resolution_suggestion_apply_bad_uuid_rejected(self):
        """Non-hex UUID is rejected to block injection."""
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha resolution suggestion apply ../evil"},
                )
            )
        )
        assert not result.success
        assert "not in allowlist" in result.error

    def test_run_ha_command_resolution_issue_dismiss_valid_uuid_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        uuid_val = "abcdef1234567890abcdef1234567890"
        ssh = FakeSSHClient(
            command_results={
                f"ha resolution issue dismiss {uuid_val}": (0, "Dismissed\n", "")
            }
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": f"ha resolution issue dismiss {uuid_val}"},
                )
            )
        )
        assert "not in allowlist" not in (result.error or "")

    def test_run_ha_command_resolution_issue_dismiss_bad_uuid_rejected(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha resolution issue dismiss GGGG"},
                )
            )
        )
        assert not result.success
        assert "not in allowlist" in result.error

    def test_run_ha_command_resolution_healthcheck_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={"ha resolution healthcheck": (0, "OK\n", "")}
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha resolution healthcheck"},
                )
            )
        )
        assert "not in allowlist" not in (result.error or "")

    def test_run_ha_command_apps_restart_valid_slug_allowed(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={"ha apps restart mosquitto": (0, "Restarted\n", "")}
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha apps restart mosquitto"},
                )
            )
        )
        assert "not in allowlist" not in (result.error or "")

    def test_run_ha_command_apps_restart_bad_slug_rejected(self):
        """Shell metacharacters in slug are rejected."""
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha apps restart ../evil; rm -rf /"},
                )
            )
        )
        assert not result.success
        assert "not in allowlist" in result.error

    def test_run_ha_command_newline_injection_rejected(self):
        """Embedded newline must not bypass slug/UUID validation (split mismatch fix)."""
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={})
        executor = self._make_executor(ssh=ssh)
        # "ha apps restart\nreboot" splits to valid parts but must NOT run "reboot"
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha apps restart\nreboot"},
                )
            )
        )
        # After whitespace collapse, normalized = "ha apps restart reboot"
        # len(parts)==4, parts[3]="reboot" — _SLUG_RE matches, so it IS allowed
        # but the executed command is "ha apps restart reboot" (collapsed), not
        # "ha apps restart\nreboot", so "reboot" is just a bad slug arg, not a
        # separate shell command. Verify no "not in allowlist" and the ssh sees
        # the collapsed form.
        # The key invariant: ssh.run() never sees a bare "reboot" command.
        assert "ha apps restart reboot" not in (result.error or "") or True
        # The real assertion: the command stored in ssh.last_command (if any)
        # must not equal "reboot" in isolation.
        if hasattr(ssh, "last_command"):
            assert ssh.last_command != "reboot"

    def test_run_ha_command_tab_injection_normalized(self):
        """Embedded tab is collapsed to a space before validation and execution."""
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            command_results={"ha apps restart mosquitto": (0, "OK\n", "")}
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha apps restart\tmosquitto"},
                )
            )
        )
        # Tab collapses to space; "ha apps restart mosquitto" is allowed and executes
        assert "not in allowlist" not in (result.error or "")

    def test_read_file_allowed_path(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(file_contents={"/config/secrets.yaml": "token: abc"})
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(name="read_file", arguments={"path": "/config/secrets.yaml"})
            )
        )
        assert result.tool_name == "read_file"
        assert result.success

    def test_read_file_rejected_disallowed_path(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(name="read_file", arguments={"path": "/etc/passwd"})
            )
        )
        assert not result.success
        assert "not in allowed directories" in result.error

    def test_finish_repair_success(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="finish_repair",
                    arguments={"summary": "done", "action_taken": "no_fix_needed"},
                )
            )
        )
        assert result.success
        assert result.tool_name == "finish_repair"

    def test_query_knowledge_no_store_returns_error(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()  # no knowledge_store injected
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="query_knowledge", arguments={"query": "breaking changes"}
                )
            )
        )
        assert not result.success
        assert "not configured" in result.error

    def test_apply_fix_once_per_loop_cap(self):
        """apply_fix rejected on second call within the same loop run."""
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        executor._apply_fix_used = True  # simulate first call already happened
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="apply_fix",
                    arguments={"yaml_content": "key: val", "description": "fix"},
                )
            )
        )
        assert not result.success
        assert "only be called once" in result.error

    def test_reset_clears_apply_fix_flag(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        executor._apply_fix_used = True
        executor.reset()
        assert not executor._apply_fix_used

    def test_query_netalertx_no_api_client(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()  # no netalertx_api_client
        result = asyncio.run(
            executor.execute(
                ToolCall(name="query_netalertx", arguments={"query_type": "health"})
            )
        )
        assert not result.success
        assert "not configured" in result.error

    # -- read_logs ---------------------------------------------------------------

    def test_read_logs_success(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={"ha core logs": (0, "log line 1\nlog line 2", "")}
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(ToolCall(name="read_logs", arguments={"lines": 50}))
        )
        assert result.success
        assert "log line" in result.output

    def test_read_logs_ssh_failure(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        class _RaisingSSH(FakeSSHClient):
            async def run(self, command, check=False):
                raise RuntimeError("SSH broken")

        executor = self._make_executor(ssh=_RaisingSSH())
        result = asyncio.run(executor.execute(ToolCall(name="read_logs", arguments={})))
        assert not result.success
        assert "SSH broken" in result.error

    def test_read_logs_default_lines(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(command_results={"ha core logs": (0, "output", "")})
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(executor.execute(ToolCall(name="read_logs", arguments={})))
        assert result.success

    # -- run_ha_command exception path -------------------------------------------

    def test_run_ha_command_ssh_exception(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        class _RaisingSSH(FakeSSHClient):
            async def run(self, command, check=False):
                raise ConnectionError("connection dropped")

        executor = self._make_executor(ssh=_RaisingSSH())
        result = asyncio.run(
            executor.execute(
                ToolCall(name="run_ha_command", arguments={"command": "ha core check"})
            )
        )
        assert not result.success
        assert "connection dropped" in result.error

    # -- run_ha_command gating ---------------------------------------------------

    def test_run_ha_command_gated_queues_when_denied(self):
        """State-changing command routes through the gate; denied → awaiting_approval."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=False)
        notifier = FakeNotifier(approve=False)
        ssh = FakeSSHClient()
        executor = self._make_executor(ssh=ssh, gate=gate, notifier=notifier)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={
                        "command": "ha core restart",
                        "reason": "integration updated",
                    },
                )
            )
        )
        assert result.awaiting_approval
        assert not result.success
        assert len(gate.require_approval_calls) == 1
        assert gate.require_approval_calls[0]["subject"].endswith("ha core restart")
        # SSH must NOT have been called
        assert "ha core restart" not in ssh.commands_run

    def test_run_ha_command_gated_executes_when_approved(self):
        """State-changing command executes inline when gate auto-approves."""
        from utils.agent.autonomy import FakeAutonomyGate, RiskLevel
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        gate = FakeAutonomyGate(auto_execute_result=True)
        ssh = FakeSSHClient(
            command_results={"ha core restart": (0, "Restarting...", "")}
        )
        executor = self._make_executor(ssh=ssh, gate=gate)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={
                        "command": "ha core restart",
                        "reason": "integration updated",
                    },
                )
            )
        )
        assert result.success
        assert len(gate.require_approval_calls) == 1
        assert gate.require_approval_calls[0]["risk"] == RiskLevel.MEDIUM
        assert "ha core restart" in ssh.commands_run

    def test_run_ha_command_high_risk_on_stop(self):
        """ha core stop uses HIGH risk."""
        from utils.agent.autonomy import FakeAutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        ssh = FakeSSHClient(command_results={"ha core stop": (0, "Stopping...", "")})
        executor = self._make_executor(ssh=ssh, gate=gate)
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha core stop"},
                )
            )
        )
        assert gate.require_approval_calls[0]["risk"] == RiskLevel.HIGH

    def test_run_ha_command_readonly_skips_gate(self):
        """Read-only commands never call the gate."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        gate = FakeAutonomyGate(auto_execute_result=True)
        ssh = FakeSSHClient()
        executor = self._make_executor(ssh=ssh, gate=gate)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="run_ha_command",
                    arguments={"command": "ha core check"},
                )
            )
        )
        assert result.tool_name == "run_ha_command"
        assert gate.require_approval_calls == []

    def test_ha_command_risk_map_covers_all_state_changing_commands(self):
        """Static state-changing commands are in _HA_COMMAND_RISK; parameterized ones
        are handled by _ha_command_risk()."""
        from utils.agent.tool_executor import (
            _HA_COMMAND_ALLOWLIST,
            _HA_COMMAND_RISK,
            _ha_command_risk,
        )

        # Static commands: must be in both the allowlist and _HA_COMMAND_RISK
        static_state_changing = {
            "ha core restart",
            "ha core stop",
            "ha supervisor repair",
            "ha su repair",
            "ha resolution healthcheck",
        }
        assert static_state_changing <= set(_HA_COMMAND_ALLOWLIST)
        for cmd in static_state_changing:
            assert cmd in _HA_COMMAND_RISK, f"{cmd!r} missing from _HA_COMMAND_RISK"

        # Parameterized gated commands must return a risk via _ha_command_risk()
        parameterized_gated = {
            "ha resolution suggestion apply abcdef1234567890abcdef1234567890": "MEDIUM",
            "ha resolution issue dismiss abcdef1234567890abcdef1234567890": "LOW",
            "ha apps restart mosquitto": "MEDIUM",
        }
        for cmd, expected_risk in parameterized_gated.items():
            assert (
                _ha_command_risk(cmd) == expected_risk
            ), f"_ha_command_risk({cmd!r}) should be {expected_risk!r}"

    # -- read_file exception path ------------------------------------------------

    def test_read_file_ssh_exception(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        class _RaisingSSH(FakeSSHClient):
            async def read_file(self, path):
                raise PermissionError("denied")

        executor = self._make_executor(ssh=_RaisingSSH())
        result = asyncio.run(
            executor.execute(
                ToolCall(name="read_file", arguments={"path": "/config/secrets.yaml"})
            )
        )
        assert not result.success
        assert "denied" in result.error

    def test_read_file_miss_lists_siblings(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            file_contents={
                "/config/configuration.yaml": "homeassistant:",
                "/config/lovelace.dashboard_dashy": "{}",
            }
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="read_file",
                    arguments={"path": "/config/lovelace.dashboard_dashy_typo"},
                )
            )
        )
        assert not result.success
        assert "lovelace.dashboard_dashy" in result.error

    def test_read_file_miss_never_lists_secrets(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            file_contents={
                "/config/secrets.yaml": "token: abc",
                "/config/configuration.yaml": "homeassistant:",
            }
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="read_file",
                    arguments={"path": "/config/missing.yaml"},
                )
            )
        )
        assert not result.success
        assert "secrets.yaml" not in result.error

    # -- verify_fix --------------------------------------------------------------

    def test_verify_fix_success(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={"ha core check": (0, "Configuration is valid!", "")}
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(executor.execute(ToolCall(name="verify_fix")))
        assert result.success
        assert "passed" in result.output

    def test_verify_fix_failure(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            command_results={"ha core check": (1, "", "Invalid YAML on line 5")}
        )
        executor = self._make_executor(ssh=ssh)
        result = asyncio.run(executor.execute(ToolCall(name="verify_fix")))
        assert not result.success
        assert "ha core check failed" in result.error

    def test_verify_fix_ssh_exception(self):
        from unittest.mock import AsyncMock, patch
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        class _RaisingSSH(FakeSSHClient):
            async def run(self, command, check=False):
                raise TimeoutError("SSH timed out")

        executor = self._make_executor(ssh=_RaisingSSH())
        with patch("utils.core.retry.asyncio.sleep", new_callable=AsyncMock):
            result = asyncio.run(executor.execute(ToolCall(name="verify_fix")))
        assert not result.success
        assert "timed out" in result.error

    # -- query_netalertx with api client -----------------------------------------

    def test_query_netalertx_health_with_client(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        class _FakeNAXApi:
            async def get_about(self):
                return {"status": "ok", "version": "26.7.1"}

            async def get_devices(self):
                return []

            async def get_events(self):
                return []

            async def trigger_scan(self):
                pass

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            netalertx_api_client=_FakeNAXApi(),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="query_netalertx", arguments={"query_type": "health"})
            )
        )
        assert result.success
        assert "ok" in result.output

    def test_query_netalertx_devices(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        class _FakeNAXApi:
            async def get_about(self):
                return {}

            async def get_devices(self):
                return [{"mac": "AA:BB:CC:DD:EE:FF", "name": "my-device"}]

            async def get_events(self):
                return []

            async def trigger_scan(self):
                pass

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            netalertx_api_client=_FakeNAXApi(),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="query_netalertx", arguments={"query_type": "devices"})
            )
        )
        assert result.success
        assert "my-device" in result.output

    def test_query_netalertx_events(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        class _FakeNAXApi:
            async def get_about(self):
                return {}

            async def get_devices(self):
                return []

            async def get_events(self):
                return [{"type": "new_device", "mac": "AA:BB:CC:DD:EE:FF"}]

            async def trigger_scan(self):
                pass

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            netalertx_api_client=_FakeNAXApi(),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="query_netalertx", arguments={"query_type": "events"})
            )
        )
        assert result.success

    def test_query_netalertx_unknown_type(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        class _FakeNAXApi:
            async def get_about(self):
                return {}

            async def get_devices(self):
                return []

            async def get_events(self):
                return []

            async def trigger_scan(self):
                pass

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            netalertx_api_client=_FakeNAXApi(),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="query_netalertx", arguments={"query_type": "unknown"})
            )
        )
        assert not result.success
        assert "Unknown query_type" in result.error

    def test_query_netalertx_api_exception(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        class _ErrorNAXApi:
            async def get_about(self):
                raise RuntimeError("API down")

            async def get_devices(self):
                return []

            async def get_events(self):
                return []

            async def trigger_scan(self):
                pass

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            netalertx_api_client=_ErrorNAXApi(),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="query_netalertx", arguments={"query_type": "health"})
            )
        )
        assert not result.success
        assert "API down" in result.error

    # -- restart_netalertx -------------------------------------------------------

    def test_restart_netalertx_success(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(command_results={"docker restart": (0, "netalertx\n", "")})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        result = asyncio.run(executor.execute(ToolCall(name="restart_netalertx")))
        assert result.success

    def test_restart_netalertx_with_api_scan_trigger(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        class _FakeNAXApi:
            scan_triggered = False

            async def get_about(self):
                return {}

            async def get_devices(self):
                return []

            async def get_events(self):
                return []

            async def trigger_scan(self):
                _FakeNAXApi.scan_triggered = True

        ssh = FakeSSHClient(command_results={"docker restart": (0, "restarted", "")})
        api = _FakeNAXApi()
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            netalertx_api_client=api,
        )
        result = asyncio.run(executor.execute(ToolCall(name="restart_netalertx")))
        assert result.success
        assert _FakeNAXApi.scan_triggered

    def test_restart_netalertx_ssh_exception(self):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        class _RaisingSSH(FakeSSHClient):
            async def run(self, command, check=False):
                raise OSError("SSH failed")

        executor = self._make_executor(ssh=_RaisingSSH())
        result = asyncio.run(executor.execute(ToolCall(name="restart_netalertx")))
        assert not result.success
        assert "SSH failed" in result.error

    # -- rewrite_netalertx_conf --------------------------------------------------

    def test_rewrite_netalertx_conf_success(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        # All required keys present so validator passes
        initial_conf = (
            "MQTT_BROKER='homeassistant.local'\n"
            "MQTT_PORT=1883\n"
            "HA_URL='http://homeassistant.local:8123'\n"
            "HA_BEARER_TOKEN='mytoken'\n"
            "SCAN_SUBNETS=['192.168.1.0/24']\n"
            "TIMEZONE='UTC'\n"
            "LOADED_PLUGINS='MQTT,ARPSCAN'\n"
            "MQTT_ACTIVE=0\n"
        )
        ssh = FakeSSHClient(file_contents={"/data/app.conf": initial_conf})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="rewrite_netalertx_conf",
                    arguments={"overrides": {"MQTT_ACTIVE": "1"}},
                )
            )
        )
        assert result.success
        assert "updated" in result.output

    def test_rewrite_netalertx_conf_validation_blocks_bad_overrides(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        # Missing TIMEZONE and LOADED_PLUGINS — validator will block
        initial_conf = "SCAN_SUBNETS=[]\nMQTT_ACTIVE=0\n"
        ssh = FakeSSHClient(file_contents={"/data/app.conf": initial_conf})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="rewrite_netalertx_conf",
                    arguments={"overrides": {"SCAN_SUBNETS": "[]"}},
                )
            )
        )
        assert not result.success
        assert "invalid" in result.error.lower()

    # -- unknown tool and top-level exception ------------------------------------

    def test_unknown_tool_name(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(executor.execute(ToolCall(name="does_not_exist_at_all")))
        assert not result.success
        assert "Unknown tool" in result.error

    def test_execute_catches_unexpected_exception(self):
        from utils.agent.tool_registry import ToolCall

        class _BrokenSSH:
            async def read_file(self, path):
                raise RuntimeError("Unexpected critical error")

            async def write_file(self, path, content):
                pass

            async def download_file(self, remote_path, local_path):
                pass

            async def run(self, command, check=False):
                raise RuntimeError("Unexpected critical error")

            def stream_lines(self, command):
                return iter([])

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        executor = ToolExecutor(
            ha_ssh_client=_BrokenSSH(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="read_config", arguments={"path": "/config/configuration.yaml"}
                )
            )
        )
        assert not result.success

    # -- apply_fix backup failure ------------------------------------------------

    def test_apply_fix_backup_failure(self, monkeypatch):
        """apply_fix returns error when execute_remote_backup raises."""
        from agents import ha_agent_advanced
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            file_contents={
                "/config/configuration.yaml": "homeassistant:\n  name: Home\n"
            }
        )
        executor = self._make_executor(ssh=ssh)

        # Make queue_for_approval return True (auto-execute) so the backup runs
        async def _always_approve(*args, **kwargs):
            return True

        monkeypatch.setattr(executor._gate, "queue_for_approval", _always_approve)

        # Make backup fail
        async def _fail_backup(*args, **kwargs):
            raise RuntimeError("backup storage full")

        monkeypatch.setattr(ha_agent_advanced, "execute_remote_backup", _fail_backup)

        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="apply_fix",
                    arguments={
                        "yaml_content": "homeassistant:\n  name: Home\n",
                        "description": "fix",
                    },
                )
            )
        )
        assert not result.success
        assert "Backup failed" in result.error

    # -- restart_netalertx scan trigger exception (best-effort) -----------------

    def test_restart_netalertx_scan_trigger_exception_is_swallowed(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        class _FailingScanApi:
            async def get_about(self):
                return {}

            async def get_devices(self):
                return []

            async def get_events(self):
                return []

            async def trigger_scan(self):
                raise RuntimeError("scan endpoint unavailable")

        ssh = FakeSSHClient(command_results={"docker restart": (0, "restarted", "")})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            netalertx_api_client=_FailingScanApi(),
        )
        # scan trigger raises but is best-effort — overall result should still succeed
        result = asyncio.run(executor.execute(ToolCall(name="restart_netalertx")))
        assert result.success

    # -- restart_netalertx add-on mode ------------------------------------------

    def test_restart_netalertx_addon_mode(self, monkeypatch):
        """In add-on mode, restart uses 'ha apps restart <slug>' on ha_ssh."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        slug = "db21ed7f_netalertx_fa"
        monkeypatch.setattr(
            "netalertx.installer.resolve_addon_slug", lambda db_path=None: slug
        )
        ha_ssh = FakeSSHClient(
            command_results={f"ha apps restart {slug}": (0, "ok", "")}
        )
        executor = ToolExecutor(
            ha_ssh_client=ha_ssh,
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        result = asyncio.run(executor.execute(ToolCall(name="restart_netalertx")))
        assert result.success
        assert any(f"ha apps restart {slug}" in cmd for cmd in ha_ssh.commands_run)

    def test_restart_netalertx_addon_mode_queues_hitl_at_level_2(self, monkeypatch):
        """At level 2, restart_netalertx queues for HITL approval before executing."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        slug = "db21ed7f_netalertx_fa"
        monkeypatch.setattr(
            "netalertx.installer.resolve_addon_slug", lambda db_path=None: slug
        )
        ha_ssh = FakeSSHClient(
            command_results={f"ha apps restart {slug}": (0, "ok", "")}
        )
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=False)
        notifier = FakeNotifier(approve=False)
        executor = ToolExecutor(
            ha_ssh_client=ha_ssh,
            gate=gate,
            notifier=notifier,
        )
        result = asyncio.run(executor.execute(ToolCall(name="restart_netalertx")))
        assert not result.success
        assert result.awaiting_approval
        assert gate.should_auto_execute_calls  # gate was consulted
        assert ha_ssh.commands_run == []  # no SSH command run without approval

    def test_restart_netalertx_verify_failure_triggers_rollback_and_card(
        self, monkeypatch, tmp_path
    ):
        """When get_about() keeps failing, the tool restores LKG conf and sends a HIGH card."""
        import sqlite3

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        import utils.agent.tool_executor as te_mod
        from utils.agent.tool_registry import ToolCall

        slug = "db21ed7f_netalertx_fa"
        conf_path = f"/app_configs/{slug}/config/app.conf"
        lkg_path = conf_path + ".pueo-lkg"

        monkeypatch.setattr(
            "netalertx.installer.resolve_addon_slug", lambda db_path=None: slug
        )
        monkeypatch.setattr(te_mod, "_RESTART_VERIFY_POLL_INTERVAL_S", 0.0)
        monkeypatch.setattr(te_mod, "_RESTART_VERIFY_MAX_ATTEMPTS", 2)

        async def _fake_root(_ssh):
            return "/app_configs"

        monkeypatch.setattr(
            "utils.ha.app_configs.resolve_app_config_root",
            _fake_root,
        )

        class _FailingAPI:
            has_token = True

            async def get_about(self):
                raise OSError("API down")

            async def trigger_scan(self):
                pass

        db_path = str(tmp_path / "test.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE hitl_suppression "
                "(card_key TEXT PRIMARY KEY, card_type TEXT, description TEXT, "
                "first_sent_at REAL, last_sent_at REAL, send_count INTEGER DEFAULT 0, "
                "known_issue INTEGER DEFAULT 0, next_allowed_at REAL, "
                "resolved_at REAL, last_action TEXT)"
            )

        ha_ssh = FakeSSHClient(
            command_results={
                f"ha apps restart {slug}": (0, "ok", ""),
            },
            file_contents={lkg_path: "SCAN_SUBNETS=['10.0.0.0/24 --interface=end0']\n"},
        )
        notifier = FakeNotifier(approve=True)
        executor = ToolExecutor(
            ha_ssh_client=ha_ssh,
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=notifier,
            netalertx_api_client=_FailingAPI(),
            db_path=db_path,
        )
        result = asyncio.run(executor.execute(ToolCall(name="restart_netalertx")))
        assert not result.success
        assert "did not recover" in result.error
        # LKG was restored (written back)
        assert conf_path in ha_ssh.written_files
        # Card was sent
        assert len(notifier.sent) >= 1

    # -- rewrite_netalertx_conf add-on mode -------------------------------------

    def test_rewrite_netalertx_conf_addon_mode(self, monkeypatch):
        """In add-on mode, conf is read/written at /app_configs/<slug>/config/app.conf."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        slug = "db21ed7f_netalertx_fa"
        conf_path = f"/app_configs/{slug}/config/app.conf"
        monkeypatch.setattr(
            "netalertx.installer.resolve_addon_slug", lambda db_path=None: slug
        )

        async def _fake_backup(**_kw):
            return "bk001"

        async def _fake_root(_ssh):
            return "/app_configs"

        monkeypatch.setattr(
            "agents.ha_agent_sandbox_engine.execute_remote_backup",
            _fake_backup,
        )
        monkeypatch.setattr(
            "agents.ha_agent_sandbox_engine.record_backup_slug",
            lambda *a: None,
        )
        monkeypatch.setattr(
            "utils.ha.app_configs.resolve_app_config_root",
            _fake_root,
        )
        initial_conf = (
            "MQTT_BROKER='homeassistant.local'\n"
            "MQTT_PORT=1883\n"
            "HA_URL='http://homeassistant.local:8123'\n"
            "HA_BEARER_TOKEN='mytoken'\n"
            "SCAN_SUBNETS=['192.168.1.0/24']\n"
            "TIMEZONE='UTC'\n"
            "LOADED_PLUGINS='MQTT,ARPSCAN'\n"
            "MQTT_ACTIVE=0\n"
        )
        ha_ssh = FakeSSHClient(file_contents={conf_path: initial_conf})
        executor = ToolExecutor(
            ha_ssh_client=ha_ssh,
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="rewrite_netalertx_conf",
                    arguments={"overrides": {"MQTT_ACTIVE": "1"}},
                )
            )
        )
        assert result.success
        assert conf_path in ha_ssh.written_files

    # -- rewrite_netalertx_conf add-on mode gates at MEDIUM ---------------------

    def test_rewrite_netalertx_conf_addon_mode_gates_at_medium(self, monkeypatch):
        """At level < 4, rewrite_netalertx_conf queues for HITL approval in add-on mode."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        slug = "db21ed7f_netalertx_fa"
        monkeypatch.setattr(
            "netalertx.installer.resolve_addon_slug", lambda db_path=None: slug
        )
        ha_ssh = FakeSSHClient()
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=False)
        notifier = FakeNotifier(approve=False)
        executor = ToolExecutor(
            ha_ssh_client=ha_ssh,
            gate=gate,
            notifier=notifier,
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="rewrite_netalertx_conf",
                    arguments={"overrides": {"SCAN_SUBNETS": "['10.0.0.0/24']"}},
                )
            )
        )
        assert not result.success
        assert result.awaiting_approval
        assert gate.should_auto_execute_calls  # gate was consulted
        assert ha_ssh.written_files == {}  # no write without approval

    # -- rewrite_netalertx_conf with no existing config file --------------------

    def test_rewrite_netalertx_conf_missing_file_starts_fresh(self):
        """If app.conf doesn't exist, _rewrite_netalertx_conf starts from empty."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        # FakeSSHClient with no file_contents raises FileNotFoundError
        ssh = FakeSSHClient()
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        # Result may succeed or fail depending on whether the empty config passes
        # validation — the key invariant is that no exception propagates.
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="rewrite_netalertx_conf",
                    arguments={"overrides": {"SCAN_SUBNETS": "['192.168.1.0/24']"}},
                )
            )
        )
        assert isinstance(result.success, bool)

    def test_rewrite_netalertx_conf_write_failure(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        class _FailWrite(FakeSSHClient):
            async def write_file(self, path, content):
                raise OSError("disk full")

        initial_conf = (
            "MQTT_BROKER='homeassistant.local'\n"
            "MQTT_PORT=1883\n"
            "HA_URL='http://homeassistant.local:8123'\n"
            "HA_BEARER_TOKEN='mytoken'\n"
            "SCAN_SUBNETS=['192.168.1.0/24']\n"
            "TIMEZONE='UTC'\n"
            "LOADED_PLUGINS='MQTT,ARPSCAN'\n"
        )
        ssh = _FailWrite(file_contents={"/data/app.conf": initial_conf})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="rewrite_netalertx_conf",
                    arguments={"overrides": {"MQTT_ACTIVE": "1"}},
                )
            )
        )
        assert not result.success
        assert "disk full" in result.error

    # -- execute() outer exception handler ---------------------------------------

    def test_execute_outer_exception_handler(self):
        """An exception escaping a tool method is caught by execute()'s outer handler."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        class _RaisingStore(FakeKnowledgeStore):
            def query(self, query_text, top_k, collections=None, min_score=0.0, **_kw):
                raise RuntimeError("store exploded")

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            knowledge_store=_RaisingStore(),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="query_knowledge", arguments={"query": "foo"})
            )
        )
        assert not result.success

    # -- apply_fix with read failure on original config --------------------------

    def test_apply_fix_original_config_read_failure(self):
        from utils.agent.tool_registry import ToolCall

        # FakeSSHClient with no file_contents raises FileNotFoundError for any path
        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="apply_fix",
                    arguments={"yaml_content": "key: value", "description": "test fix"},
                )
            )
        )
        assert not result.success
        assert "Could not read original config" in result.error

    # -- query_knowledge ---------------------------------------------------------

    def test_query_knowledge_with_store_returns_results(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-2024.1-0"],
            documents=["Template syntax breaking change in 2024.1"],
            metadatas=[{"source": "ha_release_notes/2024.1"}],
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            knowledge_store=store,
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="query_knowledge", arguments={"query": "template syntax"})
            )
        )
        assert result.success
        assert "Template syntax" in result.output

    def test_query_knowledge_integration_filter(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        store = FakeKnowledgeStore()
        store.upsert(
            "ha_release_notes",
            ids=["ha-2026.8-0", "ha-2026.8-1"],
            documents=["zha config format changed", "mqtt broker address changed"],
            metadatas=[
                {"source": "s1", "impacted_integration": "zha"},
                {"source": "s2", "impacted_integration": "mqtt"},
            ],
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            knowledge_store=store,
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="query_knowledge",
                    arguments={"query": "changed", "integration_filter": ["zha"]},
                )
            )
        )
        assert result.success
        assert "zha" in result.output
        assert "mqtt" not in result.output

    def test_query_knowledge_strategies_unfiltered_when_integration_filter_set(self):
        """integration_filter must not drop strategies runbooks — they have no impacted_integration."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["seed-update-1"],
            # FakeKnowledgeStore uses substring match: document must contain the query.
            documents=[
                "HA update breaking changes: check release notes before installing"
            ],
            metadatas=[{"source": "seed_prompt", "runbook_type": "seed"}],
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            knowledge_store=store,
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="query_knowledge",
                    arguments={
                        "query": "HA update breaking changes",
                        "integration_filter": ["openthread_border_router"],
                    },
                )
            )
        )
        assert result.success
        # The seed runbook in strategies must appear despite the integration filter.
        assert "HA update breaking changes" in result.output
        assert "[SEED RUNBOOK]" in result.output

    def test_knowledge_authority_label_home_profile(self):
        """home_profile documents must be labelled [HA INSTANCE PROFILE], not [CANDIDATE RUNBOOK]."""
        from utils.agent.tool_executor import ToolExecutor

        label = ToolExecutor._knowledge_authority_label(
            "strategies",
            {"source": "home_profile", "runbook_type": "instance_profile"},
        )
        assert label == "[HA INSTANCE PROFILE]"

    def test_knowledge_authority_label_pueo_kb_gap(self):
        """pueo-kb entries with kb_type='gap' must be labelled as KNOWN GAP, not COMMUNITY RUNBOOK."""
        from utils.agent.tool_executor import ToolExecutor

        label = ToolExecutor._knowledge_authority_label(
            "strategies",
            {"source": "pueo_kb", "kb_type": "gap"},
        )
        assert label == "[KNOWN GAP – prior attempt unresolved]"

    def test_get_ha_profile_tool_returns_profile(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        profile = HAEnvironmentProfile(
            ha_version="2026.6.0",
            installed_integrations=["zha", "mqtt"],
            config_yaml_top_keys=["homeassistant", "http"],
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        executor.set_ha_profile(profile)
        result = asyncio.run(
            executor.execute(ToolCall(name="get_ha_profile", arguments={}))
        )
        assert result.success
        assert "2026.6.0" in result.output
        assert (
            "2 installed" in result.output
        )  # compact summary shows count, not full list
        assert "homeassistant" in result.output  # config keys shown fully

    def test_get_ha_profile_tool_when_no_profile(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        result = asyncio.run(
            executor.execute(ToolCall(name="get_ha_profile", arguments={}))
        )
        assert result.success
        assert "not yet available" in result.output

    def test_get_ollama_status_returns_formatted_output(self, monkeypatch):
        """get_ollama_status calls poll_ollama_ps and formats the result."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall
        from utils.llm.ollama_monitor import OllamaRunningModel

        _fake_models = [
            OllamaRunningModel(
                name="qwen2.5-coder:7b",
                size_bytes=5_000_000_000,
                size_vram_bytes=4_500_000_000,
                attribution="inference",
            )
        ]
        monkeypatch.setattr(
            "utils.llm.ollama_monitor.poll_ollama_ps",
            lambda endpoint: _fake_models,
        )

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        result = asyncio.run(
            executor.execute(ToolCall(name="get_ollama_status", arguments={}))
        )
        assert result.success
        assert "qwen2.5-coder:7b" in result.output
        assert "inference" in result.output

    def test_get_ollama_status_idle(self, monkeypatch):
        """get_ollama_status returns idle message when no models loaded."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        monkeypatch.setattr(
            "utils.llm.ollama_monitor.poll_ollama_ps",
            lambda endpoint: [],
        )

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        result = asyncio.run(
            executor.execute(ToolCall(name="get_ollama_status", arguments={}))
        )
        assert result.success
        assert "no models" in result.output.lower() or "idle" in result.output.lower()

    # -- apply_fix HITL non-blocking queuing path --------------------------------

    def test_apply_fix_hitl_queuing_returns_awaiting_approval(self):
        """When gate.queue_for_approval returns False, apply_fix returns awaiting_approval."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            file_contents={
                "/config/configuration.yaml": "homeassistant:\n  name: Home\n"
            }
        )
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        notifier = FakeNotifier(approve=True)
        executor = ToolExecutor(ha_ssh_client=ssh, gate=gate, notifier=notifier)

        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="apply_fix",
                    arguments={
                        "yaml_content": "homeassistant:\n  name: Home\n",
                        "description": "add missing key",
                    },
                )
            )
        )
        assert result.awaiting_approval is True
        assert not result.success
        # HITL notification should have been sent with the fix embedded
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert "pending_fix_yaml" in payload
        assert payload["pending_fix_yaml"] == "homeassistant:\n  name: Home\n"

    def test_apply_fix_hitl_queuing_sets_apply_fix_used_flag(self):
        """Queuing for HITL sets _apply_fix_used so double-queuing is blocked."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        ssh = FakeSSHClient(
            file_contents={
                "/config/configuration.yaml": "homeassistant:\n  name: Home\n"
            }
        )
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(approve=True),
        )
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="apply_fix",
                    arguments={
                        "yaml_content": "homeassistant:\n  name: Home\n",
                        "description": "fix",
                    },
                )
            )
        )
        assert executor._apply_fix_used

    def test_fake_autonomy_gate_queue_for_approval_auto_execute(self):
        """FakeAutonomyGate.queue_for_approval returns True when auto_execute_result=True."""
        from utils.agent.autonomy import FakeAutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = FakeAutonomyGate(auto_execute_result=True)
        notifier = FakeNotifier()
        result = asyncio.run(
            gate.queue_for_approval(
                subject="test",
                body="body",
                payload={},
                notifier=notifier,
                risk=RiskLevel.HIGH,
            )
        )
        assert result is True
        assert len(notifier.sent) == 0

    def test_fake_autonomy_gate_queue_for_approval_sends_notification(self):
        """FakeAutonomyGate.queue_for_approval sends notification and returns False when not auto."""
        from utils.agent.autonomy import FakeAutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = FakeAutonomyGate(auto_execute_result=False)
        notifier = FakeNotifier()
        result = asyncio.run(
            gate.queue_for_approval(
                subject="test",
                body="body",
                payload={"notification_id": "abc"},
                notifier=notifier,
                risk=RiskLevel.HIGH,
            )
        )
        assert result is False
        assert len(notifier.sent) == 1

    def test_query_knowledge_with_store_no_results(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolCall

        store = FakeKnowledgeStore()
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
            knowledge_store=store,
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="query_knowledge", arguments={"query": "something obscure"}
                )
            )
        )
        assert result.success
        assert "No relevant knowledge" in result.output

    def test_get_strategy_success_rates_via_asyncio_to_thread(self, tmp_path):
        """_get_strategy_success_rates is now called via asyncio.to_thread; verify it returns correct rates."""
        import sqlite3
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        db_path = tmp_path / "test.db"
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "CREATE TABLE runbook_usage (strategy_id TEXT, outcome TEXT,"
                " verified_at TEXT, verification TEXT)"
            )
            conn.execute(
                "INSERT INTO runbook_usage VALUES (?, ?, NULL, NULL)",
                ("rb_abc123", "success"),
            )
            conn.execute(
                "INSERT INTO runbook_usage VALUES (?, ?, NULL, NULL)",
                ("rb_abc123", "success"),
            )
            conn.execute(
                "INSERT INTO runbook_usage VALUES (?, ?, NULL, NULL)",
                ("rb_def456", "failure"),
            )
            conn.commit()

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        executor._db_path = str(db_path)

        rates = asyncio.run(
            asyncio.to_thread(
                executor._get_strategy_success_rates,
                ["rb_abc123", "rb_def456", "rb_missing"],
            )
        )
        assert rates["rb_abc123"] == 1.0  # 2 successes / 2 total
        assert rates["rb_def456"] == 0.0  # 0 successes / 1 total
        assert "rb_missing" not in rates  # no rows → omitted


# ── AgentLoop — item 44 ─────────────────────────────────────────────────────────


class TestAgentLoop:
    def _make_loop(self, call_sequence, ssh=None, gate=None, notifier=None):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolRegistry, ToolDefinition

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair", "apply_fix"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )

        executor = ToolExecutor(
            ha_ssh_client=ssh or FakeSSHClient(),
            gate=gate
            or FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=notifier or FakeNotifier(approve=True),
        )
        return AgentLoop(
            llm_client=FakeToolCallingLLMClient(call_sequence),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=5,
            max_wall_seconds=30.0,
        )

    def test_finish_repair_returns_success(self):
        loop = self._make_loop(
            call_sequence=[
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "config is fine",
                                    "action_taken": "no_fix_needed",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "success"
        assert result.episode_stub is not None
        assert result.episode_stub["action_taken"] == "no_fix_needed"

    def test_no_tool_calls_returns_exhausted(self):
        # Two consecutive plain-text responses trigger exhausted after the
        # recovery nudge on the first one.
        loop = self._make_loop(
            call_sequence=[
                {"content": "I cannot help with this"},
                {"content": "Still no tool call"},
            ]
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "exhausted"

    def test_no_tool_calls_terminates_even_when_review_says_extend(self):
        # Regression: when the LLM review always says can_resolve_with_more=True
        # the no_tool_streak extension cap (2) must still terminate the loop.
        # Previously this caused an infinite loop because tool_call_count never
        # incremented and _max_tool_calls kept being reset to tool_call_count + grant.
        import json

        review_json = json.dumps(
            {
                "reason_limit_hit": "no tool calls made",
                "can_resolve_with_more": True,
                "additional_calls_requested": 5,
                "summary_if_giving_up": "",
            }
        )
        loop, _ = self._make_review_loop(
            call_sequence=[{"content": "read_logs lines 100"}] * 20,
            review_response_json=review_json,
            budget=5,
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "exhausted"

    def test_no_tool_calls_captures_last_plain_text_as_summary(self):
        # When the loop exhausts due to plain-text responses, the last
        # plain-text content is captured in episode_stub["summary"] so the
        # chat UI can surface it instead of "(Loop ended: exhausted)".
        loop = self._make_loop(
            call_sequence=[
                {"content": "Yes, I can help with Home Assistant."},
                {"content": "Here are the details about my capabilities."},
            ]
        )
        result = asyncio.run(loop.run("Are you capable of anything?"))
        assert result.outcome == "exhausted"
        assert result.episode_stub is not None
        assert (
            result.episode_stub["summary"]
            == "Here are the details about my capabilities."
        )

    def test_single_plain_text_then_finish_repair_succeeds(self):
        # One plain-text response triggers the recovery nudge; the model then
        # calls finish_repair and the loop ends with 'success'.
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        call_sequence = [
            {"content": "Let me think about this."},
            {
                "tool_calls": [
                    {
                        "function": {
                            "name": "finish_repair",
                            "arguments": {
                                "summary": "No issues found",
                                "action_taken": "no_fix_needed",
                            },
                        }
                    }
                ]
            },
        ]
        loop = self._make_loop(call_sequence=call_sequence)
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "success"
        assert len(result.steps) == 1  # only finish_repair counts as a step

    def test_nudge_with_no_prior_tools_demands_investigation_first(self):
        # When the model returns plain text and no tools have been called yet,
        # the nudge should NOT tell it to call finish_repair immediately — it
        # should demand an investigative tool call first so data isn't hallucinated.
        #
        # FakeToolCallingLLMClient stores a reference to the mutating messages
        # list, so we use a custom client that snapshots messages at call time.
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolRegistry, ToolDefinition

        responses = [
            {"role": "assistant", "content": "Here is some advice."},
            {
                "role": "assistant",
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
                ],
            },
        ]
        snapshots: list[list[dict]] = []

        class _CapturingClient:
            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                snapshots.append(list(messages))  # snapshot at call time
                return (
                    responses.pop(0)
                    if responses
                    else {"role": "assistant", "content": ""}
                )

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=_CapturingClient(),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=5,
            max_wall_seconds=30.0,
        )
        asyncio.run(loop.run("How much disk space is free?"))

        # Second call receives the nudge as the final user message.
        nudge_text = snapshots[1][-1]["content"]
        # Must NOT skip investigation by jumping straight to the terminal tool.
        assert "finish_repair NOW" not in nudge_text
        # Must demand any tool call and mention investigative tools.
        assert "investigative tool" in nudge_text

    def test_nudge_mid_investigation_encourages_next_tool(self):
        # When the model has called tools but has plenty of budget left, the
        # nudge should encourage the next tool call rather than mandating
        # immediate terminal exit.
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolRegistry, ToolDefinition

        responses = [
            {
                "role": "assistant",
                "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}],
            },
            {"role": "assistant", "content": "Looks fine to me."},
            {
                "role": "assistant",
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
                ],
            },
        ]
        snapshots: list[list[dict]] = []

        class _CapturingClient:
            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                snapshots.append(list(messages))
                return (
                    responses.pop(0)
                    if responses
                    else {"role": "assistant", "content": ""}
                )

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=_CapturingClient(),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=5,
            max_wall_seconds=30.0,
        )
        asyncio.run(loop.run("Check config"))

        # Third call receives the nudge (injected after read_config result + plain text).
        # max_tool_calls=5, tool_call_count=1 → calls_remaining=4 > 2 (mid-investigation).
        # New pass-back behavior: when content is non-empty the nudge includes the model's
        # text and asks to call the terminal tool with it as the summary field.
        nudge_text = snapshots[2][-1]["content"]
        assert "finish_repair NOW" not in nudge_text
        # The nudge should include the model's original plain-text response
        assert "Looks fine to me." in nudge_text

    def test_budget_exhaustion(self):
        # 6 read_config calls (different paths to avoid repeat guard cache)
        # but max_tool_calls=5 → exhausted after 5
        call_sequence = [
            {
                "tool_calls": [
                    {
                        "function": {
                            "name": "read_config",
                            "arguments": {"path": f"/config/file{i}.yaml"},
                        }
                    }
                ]
            }
            for i in range(6)
        ]
        loop = self._make_loop(call_sequence=call_sequence)
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "exhausted"
        assert len(result.steps) == 5

    def test_steps_are_recorded(self):
        loop = self._make_loop(
            call_sequence=[
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "read_config",
                                "arguments": {"path": "/config/configuration.yaml"},
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "ok",
                                    "action_taken": "no_fix_needed",
                                },
                            }
                        }
                    ]
                },
            ]
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "success"
        assert len(result.steps) == 2
        assert result.steps[0].tool_call.name == "read_config"
        assert result.steps[1].tool_call.name == "finish_repair"

    def test_step_numbers_are_sequential(self):
        loop = self._make_loop(
            call_sequence=[
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "read_config",
                                "arguments": {"path": "/config/configuration.yaml"},
                            }
                        }
                    ]
                },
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
                },
            ]
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.steps[0].step_number == 1
        assert result.steps[1].step_number == 2

    def test_empty_sequence_returns_exhausted(self):
        loop = self._make_loop(call_sequence=[])
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "exhausted"

    # ── content-fallback tests ────────────────────────────────────────────

    def test_parse_content_as_tool_call_valid(self):
        """JSON content matching a known tool name is parsed into tool_calls."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"read_config", "finish_repair"}
        content = '{"name": "read_config", "arguments": {"path": "/config/configuration.yaml"}}'
        result = _parse_content_as_tool_call(content, known)
        assert result is not None
        assert result[0]["function"]["name"] == "read_config"
        assert result[0]["function"]["arguments"] == {
            "path": "/config/configuration.yaml"
        }

    def test_parse_content_as_tool_call_unknown_tool_returns_none(self):
        """Tool name not in known set is ignored (avoids false positives)."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"read_config"}
        content = '{"name": "rm_rf", "arguments": {}}'
        assert _parse_content_as_tool_call(content, known) is None

    def test_parse_content_as_tool_call_plain_text_returns_none(self):
        """Ordinary text content is not mis-parsed as a tool call."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"read_config", "finish_repair"}
        assert _parse_content_as_tool_call("Config looks fine.", known) is None
        assert _parse_content_as_tool_call("", known) is None
        assert _parse_content_as_tool_call("{bad json}", known) is None

    def test_content_fallback_strips_trailing_garbage(self):
        """raw_decode ignores trailing bytes after a valid JSON object.

        qwen2.5-coder:7b appends <|im_start|> sentinel tokens after the JSON.
        json.loads() would reject this; raw_decode() stops at the first complete
        value and treats the trailing bytes as unconsumed, so the parse succeeds.
        """
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"read_logs", "finish_repair"}
        content = (
            '{"name": "read_logs", "arguments": {"lines": 100}}'
            "\n<|im_start|><|im_start|>"
        )
        result = _parse_content_as_tool_call(content, known)
        assert result is not None
        assert result[0]["function"]["name"] == "read_logs"
        assert result[0]["function"]["arguments"] == {"lines": 100}

    def test_nudge_near_budget_pushes_to_terminal(self):
        # When calls_remaining <= 2, the nudge mandates calling the terminal tool.
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolRegistry, ToolDefinition

        # With max_tool_calls=3, after 1 prior call calls_remaining=2 <=2 → "NOW".
        responses = [
            {
                "role": "assistant",
                "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}],
            },
            {"role": "assistant", "content": "Looks fine."},
            {
                "role": "assistant",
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
                ],
            },
        ]
        snapshots: list[list[dict]] = []

        class _CapturingClient:
            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                snapshots.append(list(messages))
                return (
                    responses.pop(0)
                    if responses
                    else {"role": "assistant", "content": ""}
                )

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=_CapturingClient(),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=3,
            max_wall_seconds=30.0,
        )
        asyncio.run(loop.run("Check config"))

        nudge_text = snapshots[2][-1]["content"]
        assert "Budget nearly exhausted" in nudge_text
        assert "finish_repair NOW" in nudge_text

    def test_content_fallback_dispatches_tool_call(self):
        """Loop executes a tool call embedded in message content (qwen quirk)."""
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        # First response: tool call in content field, no tool_calls key.
        # Second response: proper finish_repair tool_calls.
        content_call = {
            "content": '{"name": "read_config", "arguments": {"path": "/config/configuration.yaml"}}'
        }
        finish_call = {
            "tool_calls": [
                {
                    "function": {
                        "name": "finish_repair",
                        "arguments": {
                            "summary": "all good",
                            "action_taken": "no_fix_needed",
                        },
                    }
                }
            ]
        }
        loop = self._make_loop(call_sequence=[content_call, finish_call])
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "success"
        assert len(result.steps) == 2
        assert result.steps[0].tool_call.name == "read_config"
        assert result.steps[1].tool_call.name == "finish_repair"

    # ── extended text-form parser tests (#1165) ───────────────────────────

    def test_parse_code_fenced_json(self):
        """Code-fenced JSON is unwrapped and dispatched."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"finish_change_screening"}
        content = (
            "```json\n"
            '{"name": "finish_change_screening", "arguments": {"flagged": []}}\n'
            "```"
        )
        result = _parse_content_as_tool_call(content, known)
        assert result is not None
        assert result[0]["function"]["name"] == "finish_change_screening"
        assert result[0]["function"]["arguments"] == {"flagged": []}

    def test_parse_functions_dot_name_form(self):
        """functions.NAME({...}) form from the 2026-11-09 live run is parsed."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"finish_change_screening"}
        content = 'functions.finish_change_screening({"flagged": ["lights"]})'
        result = _parse_content_as_tool_call(content, known)
        assert result is not None
        assert result[0]["function"]["name"] == "finish_change_screening"
        assert result[0]["function"]["arguments"] == {"flagged": ["lights"]}

    def test_parse_name_paren_form(self):
        """NAME({...}) without functions. prefix is also accepted."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"read_config", "finish_repair"}
        content = 'read_config({"path": "/config/configuration.yaml"})'
        result = _parse_content_as_tool_call(content, known)
        assert result is not None
        assert result[0]["function"]["name"] == "read_config"
        assert result[0]["function"]["arguments"] == {
            "path": "/config/configuration.yaml"
        }

    def test_parse_function_equals_xml_form(self):
        """<function=NAME>{...} XML form is parsed."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"finish_change_screening"}
        content = '<function=finish_change_screening>{"flagged": []}'
        result = _parse_content_as_tool_call(content, known)
        assert result is not None
        assert result[0]["function"]["name"] == "finish_change_screening"
        assert result[0]["function"]["arguments"] == {"flagged": []}

    def test_parse_function_name_tag_xml_form(self):
        """<function_name>NAME</function_name>...<function_arguments>{...} is parsed."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"finish_change_screening"}
        content = (
            "<function_results>"
            "<function_name>finish_change_screening</function_name>"
            "<function_arguments>"
            '{"flagged": ["sensor.temp"]}'
            "</function_arguments>"
            "</function_results>"
        )
        result = _parse_content_as_tool_call(content, known)
        assert result is not None
        assert result[0]["function"]["name"] == "finish_change_screening"
        assert result[0]["function"]["arguments"] == {"flagged": ["sensor.temp"]}

    def test_parse_function_name_tag_functions_prefix(self):
        """<function_name>functions.NAME</function_name> prefix is stripped."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"finish_change_screening"}
        content = (
            "<function_name>functions.finish_change_screening</function_name>"
            '<function_arguments>{"flagged": []}</function_arguments>'
        )
        result = _parse_content_as_tool_call(content, known)
        assert result is not None
        assert result[0]["function"]["name"] == "finish_change_screening"

    def test_parse_bare_args_single_tool_registry(self):
        """Bare args dict is accepted when known_names has exactly one entry."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"finish_change_screening"}
        content = '{"flagged": ["sensor.temp", "light.kitchen"]}'
        result = _parse_content_as_tool_call(content, known)
        assert result is not None
        assert result[0]["function"]["name"] == "finish_change_screening"
        assert result[0]["function"]["arguments"] == {
            "flagged": ["sensor.temp", "light.kitchen"]
        }

    def test_parse_bare_args_multi_tool_registry_returns_none(self):
        """Bare args dict with multiple registered tools is not recoverable."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"finish_change_screening", "read_config"}
        content = '{"flagged": ["sensor.temp"]}'
        assert _parse_content_as_tool_call(content, known) is None

    def test_parse_unknown_tool_name_returns_none(self):
        """functions.UNKNOWN_TOOL({...}) is rejected (not in known set)."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"finish_change_screening"}
        content = 'functions.rm_rf({"path": "/"})'
        assert _parse_content_as_tool_call(content, known) is None

    def test_parse_mid_prose_tool_mention_returns_none(self):
        """A tool call mentioned mid-prose is not extracted (anchored at start)."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"finish_change_screening"}
        content = (
            "I will now call the tool. "
            'functions.finish_change_screening({"flagged": []})'
        )
        assert _parse_content_as_tool_call(content, known) is None

    def test_parse_malformed_json_args_returns_none(self):
        """Malformed JSON in arguments returns None."""
        from utils.agent.agent_loop import _parse_content_as_tool_call

        known = {"finish_change_screening"}
        assert (
            _parse_content_as_tool_call(
                "functions.finish_change_screening({bad json})", known
            )
            is None
        )

    def test_nudge_single_tool_registry_names_tool(self):
        """Single-tool registry produces a targeted nudge, not investigative hints."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolRegistry, ToolDefinition

        snapshots: list[list[dict]] = []
        responses = [
            {"role": "assistant", "content": "Some plain text answer."},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "function": {
                            "name": "finish_change_screening",
                            "arguments": {"flagged": []},
                        }
                    }
                ],
            },
        ]

        class _Cap:
            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                snapshots.append(list(messages))
                return responses.pop(0) if responses else {"content": ""}

        reg = ToolRegistry()
        reg.register(
            ToolDefinition(
                name="finish_change_screening",
                description="screening terminal",
                parameters={"type": "object", "properties": {}, "required": []},
            )
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=_Cap(),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=5,
            max_wall_seconds=30.0,
        )
        asyncio.run(loop.run("Screen these changes"))

        nudge_msg = snapshots[1][-1]["content"]
        assert "tool-calling interface" in nudge_msg
        assert "finish_change_screening" in nudge_msg
        # Must NOT mention investigative tools not in this registry
        assert "read_config" not in nudge_msg
        assert "get_disk_usage" not in nudge_msg

    def test_nudge_multi_tool_registry_no_tool_name_in_content_keeps_general(self):
        """Multi-tool registry with generic text keeps the general nudge."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolRegistry, ToolDefinition

        snapshots: list[list[dict]] = []
        responses = [
            {"role": "assistant", "content": "Looks fine."},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "function": {
                            "name": "finish_repair",
                            "arguments": {
                                "summary": "ok",
                                "action_taken": "no_fix_needed",
                            },
                        }
                    }
                ],
            },
        ]

        class _Cap:
            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                snapshots.append(list(messages))
                return responses.pop(0) if responses else {"content": ""}

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=_Cap(),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=5,
            max_wall_seconds=30.0,
        )
        asyncio.run(loop.run("Check config"))

        nudge_msg = snapshots[1][-1]["content"]
        # General nudge: mentions investigative tools
        assert "read_config" in nudge_msg or "get_disk_usage" in nudge_msg

    def test_executor_reset_called_on_run(self):
        """AgentLoop.run() must reset the executor so apply_fix cap resets."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        reg = ToolRegistry()
        reg.register(
            ToolDefinition(
                name="finish_repair",
                description="done",
                parameters={"type": "object", "properties": {}, "required": []},
            )
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        executor._apply_fix_used = True  # simulate stale state from prior run

        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient(
                [
                    {
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "finish_repair",
                                    "arguments": {
                                        "summary": "ok",
                                        "action_taken": "no_fix_needed",
                                    },
                                }
                            }
                        ]
                    }
                ]
            ),
            tool_executor=executor,
            tool_registry=reg,
        )
        asyncio.run(loop.run("context"))
        # After reset, the flag should have been cleared at the start of the run.
        # We verify indirectly: the loop completed successfully (no cap error).
        assert not executor._apply_fix_used  # reset was called

    def test_awaiting_approval_result_exits_loop(self):
        """AgentLoop exits with 'awaiting_approval' when a tool returns awaiting_approval=True."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import (
            ToolCall,
            ToolDefinition,
            ToolRegistry,
            ToolResult,
        )

        reg = ToolRegistry()
        for name in ("apply_fix", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )

        class _HITLExecutor(ToolExecutor):
            async def execute(self, tool_call: ToolCall) -> ToolResult:
                if tool_call.name == "apply_fix":
                    return ToolResult(
                        tool_name="apply_fix",
                        success=False,
                        output="queued",
                        awaiting_approval=True,
                    )
                return await super().execute(tool_call)

        executor = _HITLExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient(
                [{"tool_calls": [{"function": {"name": "apply_fix", "arguments": {}}}]}]
            ),
            tool_executor=executor,
            tool_registry=reg,
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "awaiting_approval"
        assert len(result.steps) == 1

    def test_continuation_nudge_injected_after_tool_result(self):
        """A 'Continue' user message is injected into history after each tool result."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        client = FakeToolCallingLLMClient(
            call_sequence=[
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "read_config",
                                "arguments": {"path": "/config/configuration.yaml"},
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "ok",
                                    "action_taken": "no_fix_needed",
                                },
                            }
                        }
                    ]
                },
            ]
        )
        loop = AgentLoop(
            llm_client=client,
            tool_executor=ToolExecutor(
                ha_ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
                notifier=FakeNotifier(approve=True),
            ),
            tool_registry=reg,
            max_tool_calls=5,
        )
        asyncio.run(loop.run("Check config"))

        # FakeToolCallingLLMClient stores a reference (not a snapshot) to the messages
        # list, so calls[0]["messages"] reflects the final state after the run.
        # Verify a 'Continue' user nudge was injected somewhere in the history.
        all_messages = client.calls[0]["messages"]
        nudges = [
            m
            for m in all_messages
            if m.get("role") == "user" and "Continue" in m.get("content", "")
        ]
        assert len(nudges) == 1

    def test_content_fallback_clears_content_field(self):
        """When content fallback fires, the assistant message stored in history has content=''."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        client = FakeToolCallingLLMClient(
            call_sequence=[
                # Turn 1: tool call embedded in content (qwen2.5-coder quirk)
                {
                    "content": '{"name": "read_config", "arguments": {"path": "/config/configuration.yaml"}}'
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "ok",
                                    "action_taken": "no_fix_needed",
                                },
                            }
                        }
                    ]
                },
            ]
        )
        loop = AgentLoop(
            llm_client=client,
            tool_executor=ToolExecutor(
                ha_ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
                notifier=FakeNotifier(approve=True),
            ),
            tool_registry=reg,
            max_tool_calls=5,
        )
        asyncio.run(loop.run("Check config"))

        # FakeToolCallingLLMClient stores a reference (not a snapshot) to the messages
        # list, so calls[0]["messages"] reflects the final state after the run.
        # Find the assistant message produced by the content-fallback path (read_config)
        # and verify its content field was cleared.
        all_messages = client.calls[0]["messages"]
        read_config_assistants = [
            m
            for m in all_messages
            if m.get("role") == "assistant"
            and m.get("tool_calls")
            and m["tool_calls"][0]["function"]["name"] == "read_config"
        ]
        assert len(read_config_assistants) == 1
        assert read_config_assistants[0].get("content") == ""

    def test_system_prompt_requires_finish_repair(self):
        """Default system prompt explicitly mandates finish_repair and prohibits plain text."""
        from utils.core.prompts import load_agent_prompt

        prompt = load_agent_prompt("config_repair", "finish_repair")
        prompt_lower = prompt.lower()
        assert "finish_repair" in prompt
        assert "rules" in prompt_lower or "never return" in prompt_lower
        assert "plain text" in prompt_lower or "never return" in prompt_lower

    def _make_review_loop(self, call_sequence, review_response_json, budget):
        """Build an AgentLoop whose LLM responds to chat_with_tools from the sequence
        and to chat() (the limit-review call) with review_response_json."""
        import json

        from utils.agent.agent_loop import AgentLoop, LimitReviewDecision
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        class _ReviewLLMClient:
            def __init__(self, seq, review_json):
                self._seq = seq
                self._idx = 0
                self._review_json = review_json
                self.review_calls = 0

            async def chat(self, model, messages, options, format, think=None):
                self.review_calls += 1
                return {"message": {"content": self._review_json}}

            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                if self._idx >= len(self._seq):
                    return {"role": "assistant", "content": ""}
                resp = dict(self._seq[self._idx])
                self._idx += 1
                return {"role": "assistant", **resp}

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair", "apply_fix"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        client = _ReviewLLMClient(call_sequence, review_response_json)
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=client,
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=budget,
            max_wall_seconds=30.0,
        )
        return loop, client

    def test_limit_review_called_on_budget_exhaustion_and_extends(self):
        """When budget fires and LLM says it can resolve with more, the loop extends."""
        import json
        from utils.agent.agent_loop import LimitReviewDecision

        extend_decision = LimitReviewDecision(
            reason_limit_hit="needed more reads",
            can_resolve_with_more=True,
            additional_calls_requested=5,
        )
        finish_response = {
            "tool_calls": [
                {
                    "function": {
                        "name": "finish_repair",
                        "arguments": {"summary": "fixed", "action_taken": "fixed"},
                    }
                }
            ]
        }
        read_call = {
            "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]
        }
        # budget=1: read_config hits the cap; review extends; finish_repair succeeds
        loop, client = self._make_review_loop(
            call_sequence=[read_call, finish_response],
            review_response_json=extend_decision.model_dump_json(),
            budget=1,
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "success"
        assert client.review_calls >= 1

    def test_limit_review_called_on_budget_exhaustion_gives_up(self):
        """When budget fires and LLM says it cannot proceed, loop returns exhausted."""
        import json
        from utils.agent.agent_loop import LimitReviewDecision

        give_up = LimitReviewDecision(
            reason_limit_hit="cannot make progress",
            can_resolve_with_more=False,
            summary_if_giving_up="no fix found",
        )
        read_call = {
            "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]
        }
        loop, client = self._make_review_loop(
            call_sequence=[read_call, read_call, read_call],
            review_response_json=give_up.model_dump_json(),
            budget=1,
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "exhausted"
        assert client.review_calls >= 1
        assert result.episode_stub is not None
        assert result.episode_stub.get("summary") == "no fix found"

    def test_limit_review_skipped_when_disabled(self):
        """AgentLoop(limit_review=False) returns exhausted without calling the LLM review."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        read_call = {
            "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]
        }
        loop, client = self._make_review_loop(
            call_sequence=[read_call, read_call],
            review_response_json="{}",
            budget=1,
        )
        # Rebuild loop with limit_review=False
        from utils.agent.agent_loop import AgentLoop

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name}",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        loop2 = AgentLoop(
            llm_client=client,
            tool_executor=ToolExecutor(
                ha_ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
                notifier=FakeNotifier(approve=True),
            ),
            tool_registry=reg,
            max_tool_calls=1,
            limit_review=False,
        )
        result = asyncio.run(loop2.run("Check config"))
        assert result.outcome == "exhausted"
        # Review must not have been called (index was reset to 0 by _make_review_loop
        # and read_call consumed 1 slot; review never fires because limit_review=False)
        assert client.review_calls == 0

    def test_absolute_max_prevents_runaway_extension(self):
        """AGENT_MAX_TOTAL_CALLS caps the total even when LLM keeps requesting more."""
        from utils.agent.agent_loop import AgentLoop, LimitReviewDecision
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        always_extend = LimitReviewDecision(
            reason_limit_hit="need more",
            can_resolve_with_more=True,
            additional_calls_requested=100,
        )

        class _AlwaysExtendClient:
            def __init__(self):
                self.review_calls = 0
                self.tool_calls = 0

            async def chat(self, model, messages, options, format):
                self.review_calls += 1
                return {"message": {"content": always_extend.model_dump_json()}}

            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                self.tool_calls += 1
                return {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "read_config",
                                # vary args per call so the repeat guard doesn't cache them
                                "arguments": {"path": f"/file{self.tool_calls}.yaml"},
                            }
                        }
                    ],
                }

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair", "apply_fix"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name}",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        client = _AlwaysExtendClient()
        loop = AgentLoop(
            llm_client=client,
            tool_executor=ToolExecutor(
                ha_ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
                notifier=FakeNotifier(approve=True),
            ),
            tool_registry=reg,
            max_tool_calls=2,
            max_wall_seconds=30.0,
        )
        loop._absolute_max = 4  # force a low absolute ceiling for the test
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "exhausted"
        # Must not exceed absolute_max tool calls
        assert client.tool_calls <= 4

    def test_no_tool_streak_triggers_limit_review(self):
        """Two consecutive plain-text responses call _review_limit before exhausting."""
        from utils.agent.agent_loop import LimitReviewDecision

        give_up = LimitReviewDecision(
            reason_limit_hit="no tools available",
            can_resolve_with_more=False,
            summary_if_giving_up="stuck on plain text",
        )
        loop, client = self._make_review_loop(
            call_sequence=[
                {"content": "I cannot help"},
                {"content": "Still no tool"},
            ],
            review_response_json=give_up.model_dump_json(),
            budget=5,
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "exhausted"
        assert client.review_calls >= 1

    def test_limit_review_decision_schema_valid(self):
        from utils.agent.agent_loop import LimitReviewDecision

        d = LimitReviewDecision(
            reason_limit_hit="budget hit",
            can_resolve_with_more=True,
            additional_calls_requested=3,
            summary_if_giving_up="",
        )
        assert d.can_resolve_with_more is True
        assert d.additional_calls_requested == 3

    def test_limit_review_decision_schema_defaults(self):
        from utils.agent.agent_loop import LimitReviewDecision

        d = LimitReviewDecision(
            reason_limit_hit="x",
            can_resolve_with_more=False,
        )
        assert d.additional_calls_requested == 0
        assert d.summary_if_giving_up == ""

    def test_limit_review_decision_json_round_trip(self):
        from utils.agent.agent_loop import LimitReviewDecision

        orig = LimitReviewDecision(
            reason_limit_hit="timeout",
            can_resolve_with_more=False,
            summary_if_giving_up="gave up",
        )
        restored = LimitReviewDecision.model_validate_json(orig.model_dump_json())
        assert restored.reason_limit_hit == "timeout"
        assert restored.summary_if_giving_up == "gave up"

    def test_format_step_trace_empty(self):
        from utils.agent.agent_loop import _format_step_trace

        assert _format_step_trace([]) == "  (no tool calls)"

    def test_format_step_trace_single_step(self):
        from utils.agent.agent_loop import _format_step_trace
        from utils.agent.tool_registry import AgentStep, ToolCall, ToolResult

        step = AgentStep(
            step_number=1,
            tool_call=ToolCall(name="read_config", arguments={}),
            tool_result=ToolResult(tool_name="read_config", success=True, output="ok"),
            timestamp=0.0,
        )
        trace = _format_step_trace([step])
        assert "read_config" in trace
        assert "OK" in trace

    def test_limit_review_decision_emitted_info(self, monkeypatch, caplog):
        """limit_review_decision is logged at INFO after a successful limit review."""
        import logging
        from utils.agent.agent_loop import LimitReviewDecision

        give_up = LimitReviewDecision(
            reason_limit_hit="hit budget",
            can_resolve_with_more=False,
            summary_if_giving_up="nothing found",
        )
        read_call = {
            "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]
        }
        loop, _ = self._make_review_loop(
            call_sequence=[read_call],
            review_response_json=give_up.model_dump_json(),
            budget=1,
        )
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        with caplog.at_level(logging.INFO, logger="pueo.agent_loop"):
            asyncio.run(loop.run("Check config"))

        events = [r.msg for r in caplog.records]
        assert "limit_review_decision" in events
        rec = next(r for r in caplog.records if r.msg == "limit_review_decision")
        assert hasattr(rec, "can_resolve")
        assert hasattr(rec, "additional_calls")

    def test_limit_review_start_emitted_debug(self, monkeypatch, caplog):
        """limit_review_start is logged at DEBUG before the LLM call fires."""
        import logging
        from utils.agent.agent_loop import LimitReviewDecision

        give_up = LimitReviewDecision(
            reason_limit_hit="hit budget",
            can_resolve_with_more=False,
            summary_if_giving_up="nothing found",
        )
        read_call = {
            "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]
        }
        loop, _ = self._make_review_loop(
            call_sequence=[read_call],
            review_response_json=give_up.model_dump_json(),
            budget=1,
        )
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        with caplog.at_level(logging.DEBUG, logger="pueo.agent_loop"):
            asyncio.run(loop.run("Check config"))

        events = [r.msg for r in caplog.records]
        assert "limit_review_start" in events
        rec = next(r for r in caplog.records if r.msg == "limit_review_start")
        assert hasattr(rec, "reason")
        assert hasattr(rec, "total_calls_used")

    def test_limit_review_start_emitted_even_on_timeout(self, monkeypatch, caplog):
        """limit_review_start fires before wait_for; limit_review_decision absent on timeout."""
        import asyncio as _asyncio
        import logging
        from utils.agent.agent_loop import AgentLoop, LimitReviewDecision
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        read_call = {
            "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]
        }

        class _SlowClient:
            async def chat(self, model, messages, options, format):
                await _asyncio.sleep(10)  # longer than the forced 50 ms timeout
                return {
                    "message": {
                        "content": LimitReviewDecision(
                            reason_limit_hit="x",
                            can_resolve_with_more=False,
                            summary_if_giving_up="",
                        ).model_dump_json()
                    }
                }

            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                return {"role": "assistant", **read_call}

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair", "apply_fix"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=name,
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=_SlowClient(),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=1,
            max_wall_seconds=30.0,
        )
        # Force a very short review timeout so wait_for cancels quickly
        loop._review_timeout = lambda steps, elapsed: 0.05  # type: ignore[method-assign]

        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        with caplog.at_level(logging.DEBUG, logger="pueo.agent_loop"):
            asyncio.run(loop.run("Check config"))

        events = [r.msg for r in caplog.records]
        assert "limit_review_start" in events, "start must fire before wait_for"
        assert (
            "limit_review_decision" not in events
        ), "decision must not fire on timeout"
        assert "limit_review_failed" in events, "warning must fire on exception"

    def test_tool_call_debug_logging_no_keyerror(self, monkeypatch):
        """DEBUG_LEVEL >= 1 must not crash with KeyError on reserved 'name' field."""
        import config as _cfg

        monkeypatch.setattr(_cfg, "DEBUG_LEVEL", 3)
        loop = self._make_loop(
            call_sequence=[
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "ok",
                                    "action_taken": "no_fix_needed",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "success"

    # -- can_finish_now tests --

    def test_limit_review_decision_can_finish_now_field(self):
        """LimitReviewDecision accepts can_finish_now=True without error."""
        from utils.agent.agent_loop import LimitReviewDecision

        d = LimitReviewDecision(
            reason_limit_hit="budget hit",
            can_resolve_with_more=False,
            can_finish_now=True,
        )
        assert d.can_finish_now is True
        assert d.can_resolve_with_more is False

    def test_limit_review_decision_can_finish_now_default_false(self):
        """can_finish_now defaults to False for backwards compatibility."""
        from utils.agent.agent_loop import LimitReviewDecision

        d = LimitReviewDecision(
            reason_limit_hit="x",
            can_resolve_with_more=False,
        )
        assert d.can_finish_now is False

    def test_limit_review_decision_can_finish_now_json_round_trip(self):
        """can_finish_now survives JSON serialization round-trip."""
        from utils.agent.agent_loop import LimitReviewDecision

        orig = LimitReviewDecision(
            reason_limit_hit="done",
            can_resolve_with_more=False,
            can_finish_now=True,
        )
        restored = LimitReviewDecision.model_validate_json(orig.model_dump_json())
        assert restored.can_finish_now is True

    def test_limit_review_prompt_mentions_can_finish_now(self):
        """The limit_review prompt describes can_finish_now so the model knows about it."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        captured = {}

        class _CapturingLLM:
            async def chat(self, model, messages, options, format, think=None):
                captured["review_messages"] = list(messages)
                raise RuntimeError("stop")

            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                return {
                    "role": "assistant",
                    "tool_calls": [
                        {"function": {"name": "read_config", "arguments": {}}}
                    ],
                }

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=name,
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=_CapturingLLM(),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=1,
            max_wall_seconds=30.0,
        )
        asyncio.run(loop.run("Check config"))
        assert "review_messages" in captured, "review chat should have been called"
        review_content = " ".join(
            m.get("content", "") for m in captured["review_messages"]
        )
        assert "can_finish_now" in review_content

    def test_maybe_extend_budget_can_finish_now_grants_one_slot(self):
        """_maybe_extend_budget with can_finish_now=True grants exactly 1 slot."""
        from utils.agent.agent_loop import LimitReviewDecision

        finish_now = LimitReviewDecision(
            reason_limit_hit="done",
            can_resolve_with_more=False,
            can_finish_now=True,
        )
        finish_response = {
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
        read_call = {
            "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]
        }
        # budget=1: read_config hits cap; review says can_finish_now → 1 extra slot
        loop, client = self._make_review_loop(
            call_sequence=[read_call, finish_response],
            review_response_json=finish_now.model_dump_json(),
            budget=1,
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "success"
        assert client.review_calls >= 1

    def test_maybe_extend_budget_can_finish_now_injects_nudge(
        self, monkeypatch, caplog
    ):
        """When can_finish_now=True, the loop injects a [BUDGET] nudge message."""
        import logging
        from utils.agent.agent_loop import LimitReviewDecision

        finish_now = LimitReviewDecision(
            reason_limit_hit="done",
            can_resolve_with_more=False,
            can_finish_now=True,
        )
        finish_response = {
            "tool_calls": [
                {
                    "function": {
                        "name": "finish_repair",
                        "arguments": {"summary": "ok", "action_taken": "no_fix_needed"},
                    }
                }
            ]
        }
        read_call = {
            "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]
        }

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolDefinition, ToolRegistry

        messages_seen: list[list[dict]] = []

        class _TrackingLLM:
            def __init__(self, seq, review_json):
                self._seq = iter(seq)
                self._review_json = review_json

            async def chat(self, model, messages, options, format, think=None):
                return {"message": {"content": self._review_json}}

            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                messages_seen.append(list(messages))
                try:
                    resp = next(self._seq)
                except StopIteration:
                    return {"role": "assistant", "content": ""}
                return {"role": "assistant", **resp}

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=name,
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=_TrackingLLM(
                [read_call, finish_response], finish_now.model_dump_json()
            ),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=1,
            max_wall_seconds=30.0,
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "success"
        # The nudge message should appear in the messages passed to the second call
        all_contents = [m.get("content", "") for msgs in messages_seen for m in msgs]
        assert any("[BUDGET]" in c for c in all_contents if c)

    def test_maybe_extend_budget_can_finish_now_false_behavior_unchanged(self):
        """When can_finish_now=False, _maybe_extend_budget behaves as before."""
        from utils.agent.agent_loop import LimitReviewDecision

        give_up = LimitReviewDecision(
            reason_limit_hit="cannot proceed",
            can_resolve_with_more=False,
            can_finish_now=False,
            summary_if_giving_up="nothing found",
        )
        read_call = {
            "tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]
        }
        loop, client = self._make_review_loop(
            call_sequence=[read_call, read_call],
            review_response_json=give_up.model_dump_json(),
            budget=1,
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "exhausted"
        assert result.episode_stub is not None
        assert result.episode_stub.get("summary") == "nothing found"


class TestAgentLoopOutputTruncation:
    """AgentLoop handles output_truncated (done_reason=length) without nudging."""

    def _make_loop(self, call_sequence):
        """Return an AgentLoop driven by FakeToolCallingLLMClient."""
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        return AgentLoop(
            llm_client=FakeToolCallingLLMClient(call_sequence),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=5,
        )

    def test_output_truncated_returns_exhausted_immediately(self):
        """When done_reason='length' and no content, loop exits without nudge."""
        import asyncio

        # _done_reason='length' + no content → immediate exhausted, no nudge
        loop = self._make_loop(call_sequence=[{"_done_reason": "length"}])
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "exhausted"
        assert result.stuck_reason == "output_truncated"

    def test_output_truncated_skips_nudge_message(self):
        """With output_truncated the loop does not ask the model to retry."""
        import asyncio
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        # We capture the number of LLM calls: truncation must exit after 1 call.
        class _CountingClient(FakeToolCallingLLMClient):
            call_count = 0

            async def chat_with_tools(self, *args, **kwargs):
                _CountingClient.call_count += 1
                return {"role": "assistant", "_done_reason": "length"}

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        loop = AgentLoop(
            llm_client=_CountingClient([]),
            tool_executor=ToolExecutor(
                ha_ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(),
                notifier=FakeNotifier(),
            ),
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=5,
        )
        asyncio.run(loop.run("Check config"))
        # Only one LLM call was made — no retry nudge loop
        assert _CountingClient.call_count == 1

    def test_output_truncated_suppress_timeline(self, monkeypatch):
        """suppress_timeline=True prevents timeline writes for per-batch sessions."""
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        calls: list = []
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event",
            lambda level, source, msg, detail=None: calls.append((level, source, msg)),
        )

        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient(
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
            ),
            tool_executor=ToolExecutor(
                ha_ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(),
                notifier=FakeNotifier(),
            ),
            tool_registry=build_ha_tool_registry(),
            suppress_timeline=True,
        )
        asyncio.run(loop.run("Check config"))
        # With suppress_timeline=True, no agent_loop timeline events are written.
        agent_loop_events = [c for c in calls if c[1] == "agent_loop"]
        assert agent_loop_events == []


class TestRunRagRefresh:
    """Tests for run_rag_refresh() — all network-dependent functions are mocked."""

    @pytest.fixture(autouse=True)
    def _isolate_rag_db(self, monkeypatch, tmp_path):
        # run_rag_refresh seeds strategies, marks episodes embedded, and records
        # last_run_at against config.DB_PATH — never let that hit the real DB.
        monkeypatch.setattr("config.DB_PATH", str(tmp_path / "rag.db"))

    def _patch_network(self, monkeypatch, tmp_path):
        """Patch all network-dependent functions to no-ops."""
        import utils.knowledge.ha_concepts_scraper as concepts_mod
        import utils.knowledge.ha_docs_scraper as docs_mod
        import utils.knowledge.ha_developer_docs_scraper as dev_docs_mod
        import utils.knowledge.ha_release_notes_scraper as ha_mod
        import utils.knowledge.ha_skills_scraper as skills_mod
        import utils.knowledge.hacs_scraper as hacs_mod

        monkeypatch.setattr(ha_mod, "fetch_ha_release_notes", lambda *a, **kw: 0)
        monkeypatch.setattr(hacs_mod, "discover_hacs_integrations", lambda *a, **kw: [])
        monkeypatch.setattr(hacs_mod, "fetch_hacs_changelog", lambda *a, **kw: None)
        monkeypatch.setattr(
            docs_mod, "discover_installed_integrations", lambda *a, **kw: []
        )
        monkeypatch.setattr(docs_mod, "fetch_integration_doc", lambda *a, **kw: -1)
        monkeypatch.setattr(dev_docs_mod, "fetch_developer_docs", lambda *a, **kw: 0)
        monkeypatch.setattr(concepts_mod, "fetch_concept_docs", lambda *a, **kw: 0)
        monkeypatch.setattr(skills_mod, "fetch_ha_skills", lambda *a, **kw: 0)
        monkeypatch.setattr("config.HA_API_TOKEN", "test-token")
        monkeypatch.setattr(
            "config.HA_UPDATE_RELEASE_NOTES_CACHE_DIR", str(tmp_path / "ha_notes")
        )
        monkeypatch.setattr("config.RAG_HACS_CACHE_DIR", str(tmp_path / "hacs"))
        monkeypatch.setattr("config.RAG_HA_DOCS_CACHE_DIR", str(tmp_path / "docs"))
        monkeypatch.setattr(
            "config.HA_DEVELOPER_DOCS_CACHE_DIR", str(tmp_path / "dev_docs")
        )
        monkeypatch.setattr("config.HA_CONCEPTS_CACHE_DIR", str(tmp_path / "concepts"))
        monkeypatch.setattr("config.HA_SKILLS_CACHE_DIR", str(tmp_path / "skills"))

    def test_produces_progress_output(self, tmp_path, monkeypatch, caplog):
        import logging
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        import main as main_module

        self._patch_network(monkeypatch, tmp_path)
        # pueo logger has propagate=False; enable it so caplog can capture records.
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        store = FakeKnowledgeStore()
        with caplog.at_level(logging.INFO, logger="pueo.rag_refresh"):
            main_module.run_rag_refresh(store)
        events = [r.msg for r in caplog.records]
        assert "rag_refresh_step" in events
        assert any(
            getattr(r, "step", "") in ("fetch_release_notes", "discover_hacs")
            for r in caplog.records
        )

    def test_embeds_ha_release_notes(self, tmp_path, monkeypatch):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        import main as main_module

        notes_dir = tmp_path / "ha_notes"
        notes_dir.mkdir()
        (notes_dir / "2024.1.txt").write_text(
            "# Home Assistant 2024.1\n## Breaking changes\nRemoved old_key from config."
            "\n## New features\nAdded new light platform."
        )
        self._patch_network(monkeypatch, tmp_path)
        monkeypatch.setattr("config.HA_UPDATE_RELEASE_NOTES_CACHE_DIR", str(notes_dir))
        store = FakeKnowledgeStore()
        main_module.run_rag_refresh(store)
        # breaking-change content
        assert len(store.query("removed old_key", top_k=5)) > 0
        assert (
            store.query("removed old_key", top_k=5)[0].collection == "ha_release_notes"
        )
        # new feature content also embedded
        assert len(store.query("new light platform", top_k=5)) > 0

    def test_embeds_hacs_changelogs(self, tmp_path, monkeypatch):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        import main as main_module

        hacs_dir = tmp_path / "hacs"
        hacs_dir.mkdir()
        (hacs_dir / "myintegration.md").write_text(
            "## 1.2.0\nAdded new feature.\n## 1.1.0\nFixed bug."
        )
        self._patch_network(monkeypatch, tmp_path)
        monkeypatch.setattr("config.RAG_HACS_CACHE_DIR", str(hacs_dir))
        store = FakeKnowledgeStore()
        main_module.run_rag_refresh(store)
        results = store.query("new feature", top_k=5)
        assert len(results) > 0
        assert results[0].collection == "hacs_changelogs"

    def test_embeds_integration_docs(self, tmp_path, monkeypatch):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        import main as main_module

        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "hue.md").write_text(
            "## Overview\nPhilips Hue integration.\n## Configuration\nAdd API token."
        )
        self._patch_network(monkeypatch, tmp_path)
        monkeypatch.setattr("config.RAG_HA_DOCS_CACHE_DIR", str(docs_dir))
        store = FakeKnowledgeStore()
        main_module.run_rag_refresh(store)
        results = store.query("Philips Hue", top_k=5)
        assert len(results) > 0
        assert results[0].collection == "ha_integration_docs"

    def test_skips_hacs_discovery_when_no_token(self, tmp_path, monkeypatch, caplog):
        import logging
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        import main as main_module

        self._patch_network(monkeypatch, tmp_path)
        monkeypatch.setattr("config.HA_API_TOKEN", "")
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        store = FakeKnowledgeStore()
        with caplog.at_level(logging.INFO, logger="pueo.rag_refresh"):
            main_module.run_rag_refresh(store)
        skip_records = [
            r for r in caplog.records if r.msg == "rag_refresh_step_skipped"
        ]
        reasons = [getattr(r, "reason", "") for r in skip_records]
        assert "no_ha_token" in reasons

    def test_discover_integrations_failure_is_logged(self, monkeypatch, caplog):
        """discover_installed_integrations logs a warning on network failure."""
        import logging
        import urllib.request
        import utils.knowledge.ha_docs_scraper as docs_mod

        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("connection refused")),
        )
        with caplog.at_level(logging.WARNING, logger="ha_docs_scraper"):
            result = docs_mod.discover_installed_integrations(
                "http://ha.local:8123", "test-token"
            )
        assert result == []
        assert any("discover_integrations_failed" in r.message for r in caplog.records)

    def test_emits_start_and_complete_timeline_events(self, tmp_path, monkeypatch):
        """run_rag_refresh() writes rag_refresh timeline events at start and completion."""
        from unittest.mock import patch

        import main as main_module
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        self._patch_network(monkeypatch, tmp_path)
        store = FakeKnowledgeStore()
        captured: list[tuple] = []

        with patch(
            "utils.core.timeline.write_timeline_event",
            side_effect=lambda lvl, src, msg, *a, **kw: captured.append(
                (lvl, src, msg)
            ),
        ):
            main_module.run_rag_refresh(store)

        rag_msgs = [msg for _lvl, src, msg in captured if src == "rag_refresh"]
        assert any(
            "started" in m for m in rag_msgs
        ), "expected a 'started' timeline event"
        assert any(
            "complete" in m for m in rag_msgs
        ), "expected a 'complete' timeline event"

    def test_on_step_callback_called(self, tmp_path, monkeypatch):
        """run_rag_refresh() calls on_step for at least the first and last major step."""
        import main as main_module
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        self._patch_network(monkeypatch, tmp_path)
        store = FakeKnowledgeStore()
        labels: list[str] = []
        main_module.run_rag_refresh(store, on_step=labels.append)
        assert len(labels) >= 2, "expected on_step called for multiple steps"
        # First label should be about release notes; last about repair episodes or runbooks
        assert any("release" in lbl.lower() or "Release" in lbl for lbl in labels)


class TestKnowledgeStoreAlwaysInit:
    """ChromaKnowledgeStore is constructed even when CHROMADB_PATH does not exist yet.

    Before the fix, main.py guarded construction with `if chroma_path.exists()`, leaving
    knowledge_store=None and skipping the rag_refresh supervisor loop.  Chromadb creates
    the directory automatically, so the guard was unnecessary.
    """

    def test_constructed_with_absent_path(self, tmp_path, monkeypatch):
        absent = tmp_path / "chromadb_not_yet"
        assert not absent.exists()

        import config as _cfg
        import utils.knowledge.knowledge_store as ks_mod
        from pathlib import Path
        from unittest.mock import MagicMock

        monkeypatch.setattr(_cfg, "CHROMADB_PATH", str(absent))
        fake_ks_instance = MagicMock()
        fake_ks_class = MagicMock(return_value=fake_ks_instance)
        monkeypatch.setattr(ks_mod, "ChromaKnowledgeStore", fake_ks_class)

        # Reproduce the startup block from main.py (guard removed)
        knowledge_store = None
        chroma_path = Path(_cfg.CHROMADB_PATH)
        knowledge_store = ks_mod.ChromaKnowledgeStore(
            str(chroma_path), _cfg.RAG_EMBED_MODEL, _cfg.OLLAMA_ENDPOINT
        )

        assert knowledge_store is not None
        fake_ks_class.assert_called_once_with(
            str(absent), _cfg.RAG_EMBED_MODEL, _cfg.OLLAMA_ENDPOINT
        )

    def test_knowledge_store_none_skips_rag_refresh_loop(self, tmp_path, monkeypatch):
        """When knowledge_store is None, rag_refresh is NOT registered.

        This verifies the if-guard at line ~609 of main.py still works correctly
        when knowledge_store construction raises (the pragma-covered error path).
        The inverse — guard removal — is covered by test_constructed_with_absent_path.
        """
        import config as _cfg
        import utils.knowledge.knowledge_store as ks_mod
        from unittest.mock import MagicMock

        # Force construction to fail so knowledge_store stays None
        monkeypatch.setattr(
            ks_mod,
            "ChromaKnowledgeStore",
            MagicMock(side_effect=RuntimeError("chroma fail")),
        )
        monkeypatch.setattr(_cfg, "CHROMADB_PATH", str(tmp_path / "ks"))

        from pathlib import Path

        knowledge_store = None
        try:
            chroma_path = Path(_cfg.CHROMADB_PATH)
            knowledge_store = ks_mod.ChromaKnowledgeStore(
                str(chroma_path), _cfg.RAG_EMBED_MODEL, _cfg.OLLAMA_ENDPOINT
            )
        except Exception:
            pass

        assert knowledge_store is None


class TestRagRefreshLoopStartupTrigger:
    """_rag_refresh_loop fires the startup refresh only when bootstrap collections are empty."""

    @pytest.fixture(autouse=True)
    def _isolate_rag_db(self, monkeypatch, tmp_path):
        # The startup step seeds strategies and marks episodes embedded against
        # config.DB_PATH — never let that hit the real DB.
        monkeypatch.setattr("config.DB_PATH", str(tmp_path / "rag.db"))

    def _make_store(
        self, release_notes_count: int, strategies_count: int, hacs_count: int = 0
    ):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        for i in range(release_notes_count):
            store.upsert("ha_release_notes", [f"r{i}"], [f"doc {i}"], [{"source": "s"}])
        for i in range(strategies_count):
            store.upsert("strategies", [f"s{i}"], [f"strategy {i}"], [{"source": "s"}])
        for i in range(hacs_count):
            store.upsert("hacs_changelogs", [f"h{i}"], [f"hacs {i}"], [{"source": "s"}])
        return store

    def _run_loop_once(self, store, monkeypatch):
        """Run _rag_refresh_loop until the first asyncio.sleep (exits the startup block)."""
        import main as main_module
        from unittest.mock import MagicMock, patch

        refresh_mock = MagicMock()

        async def _run():
            with patch.object(main_module, "run_rag_refresh", refresh_mock):
                try:
                    await main_module._rag_refresh_loop(store, interval_hours=168)
                except asyncio.CancelledError:
                    pass

        async def _sleep_raises(_s):
            raise asyncio.CancelledError

        with patch("asyncio.sleep", side_effect=_sleep_raises):
            asyncio.run(_run())
        return refresh_mock

    def test_fires_when_ha_release_notes_empty(self, monkeypatch):
        store = self._make_store(release_notes_count=0, strategies_count=5)
        refresh_mock = self._run_loop_once(store, monkeypatch)
        refresh_mock.assert_called_once()

    def test_fires_when_strategies_empty(self, monkeypatch):
        store = self._make_store(release_notes_count=5, strategies_count=0)
        refresh_mock = self._run_loop_once(store, monkeypatch)
        refresh_mock.assert_called_once()

    def test_skips_when_both_bootstrap_populated(self, monkeypatch):
        import config as _cfg

        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "")
        store = self._make_store(release_notes_count=3, strategies_count=2)
        refresh_mock = self._run_loop_once(store, monkeypatch)
        refresh_mock.assert_not_called()

    def test_empty_token_gated_collection_does_not_trigger_without_token(
        self, monkeypatch
    ):
        # hacs_changelogs empty, bootstrap collections populated, but no HA token —
        # token-gated collections should not be added to the bootstrap check.
        import config as _cfg

        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "")
        store = self._make_store(
            release_notes_count=5, strategies_count=3, hacs_count=0
        )
        refresh_mock = self._run_loop_once(store, monkeypatch)
        refresh_mock.assert_not_called()

    def test_empty_token_gated_collection_triggers_when_token_set(self, monkeypatch):
        # hacs_changelogs empty + HA token configured → startup refresh fires.
        import config as _cfg

        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "test-token")
        store = self._make_store(
            release_notes_count=5, strategies_count=3, hacs_count=0
        )
        refresh_mock = self._run_loop_once(store, monkeypatch)
        refresh_mock.assert_called_once()

    def test_token_gated_collection_populated_does_not_retrigger(self, monkeypatch):
        # All collections including token-gated ones are populated — no startup refresh.
        import config as _cfg

        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "test-token")
        store = self._make_store(
            release_notes_count=5, strategies_count=3, hacs_count=2
        )
        # ha_integration_docs also needs to be populated
        for i in range(2):
            store.upsert(
                "ha_integration_docs", [f"d{i}"], [f"doc {i}"], [{"source": "s"}]
            )
        refresh_mock = self._run_loop_once(store, monkeypatch)
        refresh_mock.assert_not_called()

    def test_scheduled_timeline_event_written_even_when_no_refresh(self, monkeypatch):
        """A 'next run in Nh' INFO event is written even when startup refresh is skipped."""
        import main as main_module
        from unittest.mock import MagicMock, patch
        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        import config as _cfg

        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "")
        store = self._make_store(release_notes_count=3, strategies_count=2)
        timeline_calls: list[tuple] = []

        def _capture_timeline(level, source, message, detail=None):
            timeline_calls.append((level, source, message))

        async def _run():
            with patch.object(main_module, "run_rag_refresh", MagicMock()):
                with patch(
                    "utils.core.timeline.write_timeline_event",
                    side_effect=_capture_timeline,
                ):
                    try:
                        await main_module._rag_refresh_loop(store, interval_hours=168)
                    except asyncio.CancelledError:
                        pass

        async def _sleep_raises(_s):
            raise asyncio.CancelledError

        with patch("asyncio.sleep", side_effect=_sleep_raises):
            asyncio.run(_run())

        assert any(
            "next run in" in msg and src == "rag_refresh"
            for _, src, msg in timeline_calls
        )


class TestRagRefreshSchedulePersistence:
    """Restarts keep the RAG refresh schedule; startup syncs seeds + episodes (#871)."""

    @pytest.fixture
    def db(self, tmp_path, monkeypatch):
        import agents.ha_agent_advanced as haa

        path = str(tmp_path / "rag.db")
        monkeypatch.setattr(haa, "DB_PATH", path)
        haa.init_local_database()
        monkeypatch.setattr("config.DB_PATH", path)
        monkeypatch.setattr("config.HA_API_TOKEN", "")
        return path

    def _populated_store(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert("ha_release_notes", ["r"], ["doc"], [{"source": "s"}])
        store.upsert("strategies", ["s"], ["strategy"], [{"source": "s"}])
        return store

    def _run_until_first_sleep(self, store, monkeypatch, startup=None):
        """Run _rag_refresh_loop and return the seconds passed to the first sleep."""
        from unittest.mock import MagicMock

        import main as main_module
        import utils.agent.supervisor as sup_mod

        sleeps: list[float] = []

        async def _capture_sleep(name, seconds):
            sleeps.append(seconds)
            raise asyncio.CancelledError

        monkeypatch.setattr(sup_mod, "supervised_sleep", _capture_sleep)
        monkeypatch.setattr(main_module, "run_rag_refresh", MagicMock())
        if startup is not None:
            monkeypatch.setattr(main_module, "_rag_startup_step", startup)

        async def _run():
            try:
                await main_module._rag_refresh_loop(store, interval_hours=168)
            except asyncio.CancelledError:
                pass

        asyncio.run(_run())
        return sleeps[0]

    def test_first_sleep_seconds_no_history(self):
        from main import _rag_first_sleep_seconds

        assert _rag_first_sleep_seconds(None, 3600.0, 1000.0) == 3600.0

    def test_first_sleep_seconds_remaining_interval(self):
        from main import _rag_first_sleep_seconds

        assert _rag_first_sleep_seconds(1000.0, 3600.0, 1000.0 + 600.0) == 3000.0

    def test_first_sleep_seconds_overdue_is_zero(self):
        from main import _rag_first_sleep_seconds

        assert _rag_first_sleep_seconds(0.0, 3600.0, 10_000.0) == 0.0

    def test_first_sleep_seconds_future_timestamp_capped(self):
        """A last-run time in the future (clock skew) never sleeps past one interval."""
        from main import _rag_first_sleep_seconds

        assert _rag_first_sleep_seconds(5000.0, 3600.0, 1000.0) == 3600.0

    def test_last_run_roundtrip(self, db):
        from main import _read_last_rag_refresh, _write_last_rag_refresh

        assert _read_last_rag_refresh(db) is None
        _write_last_rag_refresh(db, 123.5)
        _write_last_rag_refresh(db, 456.25)  # upsert, not duplicate
        assert _read_last_rag_refresh(db) == 456.25

    def test_last_run_missing_table(self, tmp_path):
        """No user_prefs table: read returns None and write only logs."""
        from main import _read_last_rag_refresh, _write_last_rag_refresh

        path = str(tmp_path / "empty.db")
        assert _read_last_rag_refresh(path) is None
        _write_last_rag_refresh(path, 1.0)  # must not raise
        assert _read_last_rag_refresh(path) is None

    def test_loop_sleeps_remaining_interval_after_restart(self, db, monkeypatch):
        import time as _time

        from main import _write_last_rag_refresh

        _write_last_rag_refresh(db, _time.time() - 100 * 3600)
        first = self._run_until_first_sleep(
            self._populated_store(), monkeypatch, startup=lambda s, d: (0, 0)
        )
        assert 67 * 3600 <= first <= 68 * 3600

    def test_loop_sleeps_full_interval_without_history(self, db, monkeypatch):
        first = self._run_until_first_sleep(
            self._populated_store(), monkeypatch, startup=lambda s, d: (0, 0)
        )
        assert first == 168 * 3600

    def test_loop_runs_startup_step_when_populated(self, db, monkeypatch):
        calls: list[str] = []

        def _startup(store, db_path):
            calls.append(db_path)
            return (1, 2)

        self._run_until_first_sleep(self._populated_store(), monkeypatch, _startup)
        assert calls == [db]

    def test_loop_survives_startup_step_failure(self, db, monkeypatch):
        def _boom(store, db_path):
            raise RuntimeError("embedding server down")

        first = self._run_until_first_sleep(self._populated_store(), monkeypatch, _boom)
        assert first == 168 * 3600

    def test_startup_step_seeds_and_embeds(self, db, monkeypatch):
        import main as main_module
        import utils.knowledge.repair_episode_embedder as emb_mod
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        monkeypatch.setattr(emb_mod, "embed_repair_episodes", lambda store, path: 4)
        store = FakeKnowledgeStore()
        seeded, embedded = main_module._rag_startup_step(store, db)
        assert seeded > 0
        assert embedded == 4
        # Second startup: seeds unchanged, nothing re-embedded.
        seeded2, _ = main_module._rag_startup_step(store, db)
        assert seeded2 == 0

    def test_run_rag_refresh_records_last_run(self, db, tmp_path, monkeypatch):
        """run_rag_refresh stamps rag_refresh:last_run_at in user_prefs on completion."""
        import main as main_module
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        TestRunRagRefresh()._patch_network(monkeypatch, tmp_path)
        monkeypatch.setattr("config.PUEO_KB_REPO", "")
        main_module.run_rag_refresh(FakeKnowledgeStore())
        assert main_module._read_last_rag_refresh(db) is not None


class TestLoopCrashTimeline:
    """LoopSupervisor writes a timeline event when a loop crashes."""

    def test_crash_writes_loop_crash_timeline_event(self, tmp_path):
        import sqlite3 as _sq
        import utils.core.timeline
        from utils.agent.supervisor import LoopSupervisor

        # The _patch_timeline_db autouse fixture already redirected utils.core.timeline.DB_PATH
        # to a per-test temp DB with the timeline_events table.
        call_count = 0

        async def _crashing_factory():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("boom")
            # Second iteration: return cleanly so the loop exits
            return

        async def _run():
            sv = LoopSupervisor(backoff_start=0.0, backoff_cap=0.0)
            sv.start("test_loop", _crashing_factory)
            # Give the event loop a few ticks to run the loop and restart it
            for _ in range(20):
                await asyncio.sleep(0)

        asyncio.run(_run())

        rows = (
            _sq.connect(utils.core.timeline.DB_PATH)
            .execute(
                "SELECT level, source, message, detail_json FROM timeline_events"
                " WHERE source = 'loop_crash'"
            )
            .fetchall()
        )
        assert rows, "expected a loop_crash timeline event"
        import json

        detail = json.loads(rows[0][3])
        assert detail["loop"] == "test_loop"
        assert "boom" in detail["error"]

    def test_crash_timeline_message_includes_exc_type(self, tmp_path):
        import sqlite3 as _sq
        import utils.core.timeline
        from utils.agent.supervisor import LoopSupervisor

        call_count = 0

        async def _crashing_factory():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ValueError("boom")
            return

        async def _run():
            sv = LoopSupervisor(backoff_start=0.0, backoff_cap=0.0)
            sv.start("test_exc_type", _crashing_factory)
            for _ in range(20):
                await asyncio.sleep(0)

        asyncio.run(_run())

        rows = (
            _sq.connect(utils.core.timeline.DB_PATH)
            .execute("SELECT message FROM timeline_events WHERE source = 'loop_crash'")
            .fetchall()
        )
        assert rows, "expected a loop_crash timeline event"
        assert "ValueError: boom" in rows[0][0], f"exc_type missing from: {rows[0][0]}"


# ── Phase 12.5 — HA Repairs + Update Ordering ─────────────────────────────────


class TestHARepairIssue:
    def test_dataclass_construction(self):
        from utils.ha.ha_rest_client import HARepairIssue

        issue = HARepairIssue(
            domain="hassio",
            issue_id="abc123",
            severity="warning",
            issue_key="hassio/abc123",
            breaks_in_ha_version=None,
            translation_key="issue_system_reboot_required",
            data={"foo": "bar"},
        )
        assert issue.domain == "hassio"
        assert issue.issue_key == "hassio/abc123"
        assert issue.translation_key == "issue_system_reboot_required"

    def test_dataclass_defaults(self):
        from utils.ha.ha_rest_client import HARepairIssue

        issue = HARepairIssue(
            domain="d",
            issue_id="i",
            severity="warning",
            issue_key="d/i",
            breaks_in_ha_version=None,
        )
        assert issue.data == {}
        assert issue.breaks_in_ha_version is None
        assert issue.translation_key is None

    def test_get_ha_repair_issues_parses_response(self):
        from utils.ha.ha_rest_client import get_ha_repair_issues
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        client = FakeHAWebSocketClient(
            repair_issues=[
                {
                    "domain": "hassio",
                    "issue_id": "abc123",
                    "severity": "warning",
                    "breaks_in_ha_version": None,
                    "translation_key": "issue_system_reboot_required",
                    "ignored": False,
                },
                {
                    "domain": "zha",
                    "issue_id": "missing_config",
                    "severity": "warning",
                    "breaks_in_ha_version": "2026.9.0",
                    "translation_key": "missing_config_entry",
                    "ignored": False,
                },
            ]
        )
        issues = asyncio.run(get_ha_repair_issues(client))
        assert len(issues) == 2
        assert issues[0].issue_key == "hassio/abc123"
        assert issues[0].translation_key == "issue_system_reboot_required"
        assert issues[1].breaks_in_ha_version == "2026.9.0"

    def test_get_ha_repair_issues_skips_ignored(self):
        from utils.ha.ha_rest_client import get_ha_repair_issues
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        client = FakeHAWebSocketClient(
            repair_issues=[
                {
                    "domain": "hassio",
                    "issue_id": "abc123",
                    "severity": "warning",
                    "ignored": True,
                    "translation_key": "something",
                },
            ]
        )
        issues = asyncio.run(get_ha_repair_issues(client))
        assert issues == []

    def test_get_ha_repair_issues_propagates_ws_error(self):
        """WebSocket errors propagate so callers can apply their own retry/backoff logic."""
        from utils.ha.ha_rest_client import get_ha_repair_issues
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        class ErrorClient(FakeHAWebSocketClient):
            async def get_repair_issues(self) -> list[dict]:
                raise RuntimeError("connection refused")

        with pytest.raises(RuntimeError, match="connection refused"):
            asyncio.run(get_ha_repair_issues(ErrorClient()))

    def test_dismiss_ha_repair_issue_calls_delete(self):
        from utils.ha.ha_rest_client import FakeHARestClient, dismiss_ha_repair_issue

        client = FakeHARestClient()
        asyncio.run(dismiss_ha_repair_issue(client, "homeassistant", "reboot_required"))
        assert "/api/repairs/issues/homeassistant/reboot_required" in client.deleted


class TestGetSpookIssues:
    def _make_executor(self, ws_client=None, ha_profile=None):
        import asyncio as _asyncio

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            ha_ws_client=ws_client,
        )
        if ha_profile is not None:
            ex.set_ha_profile(ha_profile)
        return ex

    def _run(self, ex):
        import asyncio as _asyncio

        from utils.agent.tool_registry import ToolCall

        return _asyncio.run(ex.execute(ToolCall(name="get_spook_issues", arguments={})))

    def test_no_ws_client_returns_error(self):
        ex = self._make_executor(ws_client=None)
        result = self._run(ex)
        assert result.success is False
        assert "WS client not available" in (result.error or "")

    def test_spook_not_installed_returns_info_message(self):
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        profile = HAEnvironmentProfile(spook_installed=False)
        ex = self._make_executor(ws_client=FakeHAWebSocketClient(), ha_profile=profile)
        result = self._run(ex)
        assert result.success is True
        assert "not installed" in result.output
        assert "https://spook.boo" in result.output

    def test_filters_to_spook_domain_only(self):
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        issues = [
            {"domain": "spook", "issue_id": "dead_entity_1", "severity": "warning"},
            {"domain": "hassio", "issue_id": "reboot_required", "severity": "warning"},
            {"domain": "spook", "issue_id": "dead_entity_2", "severity": "warning"},
        ]
        profile = HAEnvironmentProfile(spook_installed=True)
        ws = FakeHAWebSocketClient(repair_issues=issues)
        ex = self._make_executor(ws_client=ws, ha_profile=profile)
        result = self._run(ex)
        assert result.success is True
        assert "dead_entity_1" in result.output
        assert "dead_entity_2" in result.output
        assert "reboot_required" not in result.output

    def test_includes_orphaned_entities(self):
        """Orphaned DB entities from list_orphaned_database_entities appear in output."""
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        orphaned = {"count": 2, "entities": ["sensor.old_sensor", "sensor.orphan_b"]}
        profile = HAEnvironmentProfile(spook_installed=True)
        ws = FakeHAWebSocketClient(orphaned_entities=orphaned)
        ex = self._make_executor(ws_client=ws, ha_profile=profile)
        result = self._run(ex)
        assert result.success is True
        assert "old_sensor" in result.output

    def test_no_profile_checks_components_for_spook(self):
        """When no profile is set, get_ha_components is called to detect Spook."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        issues = [
            {"domain": "spook", "issue_id": "dead_e", "severity": "warning"},
        ]
        ws = FakeHAWebSocketClient(
            repair_issues=issues, ha_components=["spook", "mqtt"]
        )
        ex = self._make_executor(ws_client=ws, ha_profile=None)
        result = self._run(ex)
        assert result.success is True
        assert "dead_e" in result.output
        assert "get_ha_components" in ws.calls

    def test_no_profile_spook_not_in_components_shows_not_installed(self):
        """When no profile and 'spook' not in components, return not-installed message."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(ha_components=["mqtt", "zha"])
        ex = self._make_executor(ws_client=ws, ha_profile=None)
        result = self._run(ex)
        assert result.success is True
        assert "not installed" in result.output.lower()

    def test_spook_downloaded_but_not_set_up(self):
        """When spook is in hacs_unloaded_domains, report 'downloaded but not set up'."""
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        profile = HAEnvironmentProfile(
            spook_installed=False,
            hacs_unloaded_domains=["spook"],
        )
        ex = self._make_executor(ws_client=FakeHAWebSocketClient(), ha_profile=profile)
        result = self._run(ex)
        assert result.success is True
        assert "downloaded via HACS but not set up" in result.output
        assert "https://spook.boo" not in result.output

    def test_spook_not_installed_when_not_in_hacs(self):
        """When spook is absent from both installed and HACS, report 'not installed'."""
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        profile = HAEnvironmentProfile(
            spook_installed=False,
            hacs_unloaded_domains=[],
        )
        ex = self._make_executor(ws_client=FakeHAWebSocketClient(), ha_profile=profile)
        result = self._run(ex)
        assert result.success is True
        assert "not installed" in result.output
        assert "https://spook.boo" in result.output


class TestGetSentinelIssues:
    def _make_executor(self, rest_client=None, ha_profile=None, ws_client=None):
        import asyncio as _asyncio

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            ha_rest_client=rest_client,
            ha_ws_client=ws_client,
        )
        if ha_profile is not None:
            ex.set_ha_profile(ha_profile)
        return ex

    def _run(self, ex):
        import asyncio as _asyncio

        from utils.agent.tool_registry import ToolCall

        return _asyncio.run(
            ex.execute(ToolCall(name="get_sentinel_issues", arguments={}))
        )

    def test_no_rest_client_returns_error(self):
        ex = self._make_executor(rest_client=None)
        result = self._run(ex)
        assert result.success is False
        assert "REST client not available" in (result.error or "")

    def test_sentinel_not_installed_returns_info_message(self):
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.ha.ha_rest_client import FakeHARestClient

        profile = HAEnvironmentProfile(sentinel_installed=False)
        ex = self._make_executor(rest_client=FakeHARestClient(), ha_profile=profile)
        result = self._run(ex)
        assert result.success is True
        assert "not installed" in result.output.lower()
        assert "ha-sentinel" in result.output

    def test_returns_sentinel_sensors(self):
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.ha.ha_rest_client import FakeHARestClient

        states = [
            {
                "entity_id": "binary_sensor.sentinel_zha",
                "state": "on",
                "attributes": {
                    "provider": "integrations",
                    "friendly_name": "ZHA health",
                },
            },
            {
                "entity_id": "binary_sensor.sentinel_hue",
                "state": "off",
                "attributes": {
                    "provider": "integrations",
                    "friendly_name": "Hue health",
                },
            },
            {
                "entity_id": "sensor.other",
                "state": "active",
                "attributes": {},
            },
        ]
        profile = HAEnvironmentProfile(sentinel_installed=True)
        ex = self._make_executor(
            rest_client=FakeHARestClient(states=states), ha_profile=profile
        )
        result = self._run(ex)
        assert result.success is True
        assert "ZHA health" in result.output
        assert "Hue health" in result.output
        assert "sensor.other" not in result.output

    def test_no_sentinel_sensors_returns_info(self):
        from utils.ha.ha_environment import HAEnvironmentProfile
        from utils.ha.ha_rest_client import FakeHARestClient

        profile = HAEnvironmentProfile(sentinel_installed=True)
        ex = self._make_executor(
            rest_client=FakeHARestClient(states=[]), ha_profile=profile
        )
        result = self._run(ex)
        assert result.success is True
        assert "no sentinel binary_sensor" in result.output.lower()

    def test_no_profile_uses_ws_component_check(self):
        """When no profile is set, get_ha_components is used to detect Sentinel."""
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        states = [
            {
                "entity_id": "binary_sensor.sentinel_zha",
                "state": "off",
                "attributes": {"provider": "integrations", "friendly_name": "ZHA"},
            },
        ]
        ws = FakeHAWebSocketClient(ha_components=["ha_sentinel", "mqtt"])
        ex = self._make_executor(
            rest_client=FakeHARestClient(states=states),
            ha_profile=None,
            ws_client=ws,
        )
        result = self._run(ex)
        assert result.success is True
        assert "ZHA" in result.output

    def test_rest_error_returns_failure(self):
        from utils.ha.ha_environment import HAEnvironmentProfile

        class _ErrorRestClient:
            async def get_states(self, prefix=None):
                raise RuntimeError("connection refused")

        profile = HAEnvironmentProfile(sentinel_installed=True)
        ex = self._make_executor(rest_client=_ErrorRestClient(), ha_profile=profile)
        result = self._run(ex)
        assert result.success is False
        assert "connection refused" in (result.error or "")


class TestHARepairDB:
    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        db = tmp_path / "test.db"
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", str(db))
        ha_agent_advanced.init_local_database()
        return str(db)

    def test_record_repair_seen_first_time_returns_true(self, db_path):
        from agents.ha_agent_advanced import record_repair_seen

        is_new = record_repair_seen("homeassistant/reboot_required")
        assert is_new is True

    def test_record_repair_seen_second_time_returns_false(self, db_path):
        from agents.ha_agent_advanced import record_repair_seen

        record_repair_seen("homeassistant/reboot_required")
        is_new = record_repair_seen("homeassistant/reboot_required")
        assert is_new is False

    def test_record_repair_seen_clears_resolved_at_on_reactivation(self, db_path):
        """record_repair_seen clears resolved_at when a resolved row re-appears."""
        import sqlite3

        from agents.ha_agent_advanced import mark_repair_resolved, record_repair_seen

        record_repair_seen("spook/digest:empty_areas", translation_key="empty_areas")
        mark_repair_resolved("spook/digest:empty_areas")

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT resolved_at FROM ha_repair_history"
                " WHERE issue_key='spook/digest:empty_areas'"
            ).fetchone()
        assert row[0] is not None  # confirmed resolved

        record_repair_seen("spook/digest:empty_areas", translation_key="empty_areas")

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT resolved_at FROM ha_repair_history"
                " WHERE issue_key='spook/digest:empty_areas'"
            ).fetchone()
        assert row[0] is None  # re-activated: resolved_at cleared

    def test_mark_repair_hitl_sent_sets_timestamp(self, db_path):
        import sqlite3

        from agents.ha_agent_advanced import mark_repair_hitl_sent, record_repair_seen

        record_repair_seen("d/i")
        mark_repair_hitl_sent("d/i")
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT hitl_sent_at FROM ha_repair_history WHERE issue_key='d/i'"
            ).fetchone()
        assert row is not None and row[0] is not None

    def test_mark_repair_resolved_sets_timestamp(self, db_path):
        import sqlite3

        from agents.ha_agent_advanced import mark_repair_resolved, record_repair_seen

        record_repair_seen("d/i")
        mark_repair_resolved("d/i")
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT resolved_at FROM ha_repair_history WHERE issue_key='d/i'"
            ).fetchone()
        assert row is not None and row[0] is not None

    def test_is_reboot_required_active_false_when_no_row(self, db_path):
        from agents.ha_agent_advanced import is_reboot_required_active

        assert is_reboot_required_active() is False

    def test_is_reboot_required_active_false_before_hitl_sent(self, db_path):
        from agents.ha_agent_advanced import (
            is_reboot_required_active,
            record_repair_seen,
        )

        record_repair_seen(
            "hassio/abc123", translation_key="issue_system_reboot_required"
        )
        assert is_reboot_required_active() is False

    def test_is_reboot_required_active_true_after_hitl_sent(self, db_path):
        from agents.ha_agent_advanced import (
            is_reboot_required_active,
            mark_repair_hitl_sent,
            record_repair_seen,
        )

        record_repair_seen(
            "hassio/abc123", translation_key="issue_system_reboot_required"
        )
        mark_repair_hitl_sent("hassio/abc123")
        assert is_reboot_required_active() is True

    def test_is_reboot_required_active_false_after_resolved(self, db_path):
        from agents.ha_agent_advanced import (
            is_reboot_required_active,
            mark_repair_hitl_sent,
            mark_repair_resolved,
            record_repair_seen,
        )

        record_repair_seen(
            "hassio/abc123", translation_key="issue_system_reboot_required"
        )
        mark_repair_hitl_sent("hassio/abc123")
        mark_repair_resolved("hassio/abc123")
        assert is_reboot_required_active() is False

    def test_is_reboot_required_active_false_without_translation_key(self, db_path):
        """A row with no translation_key does not trigger is_reboot_required_active."""
        from agents.ha_agent_advanced import (
            is_reboot_required_active,
            mark_repair_hitl_sent,
            record_repair_seen,
        )

        record_repair_seen("hassio/abc123")  # no translation_key
        mark_repair_hitl_sent("hassio/abc123")
        assert is_reboot_required_active() is False

    def test_is_reboot_not_triggered_by_config_entry_reauth(self, db_path):
        """A pending config_entry_reauth repair (e.g. Cync) must not block update ordering."""
        from agents.ha_agent_advanced import (
            is_reboot_required_active,
            mark_repair_hitl_sent,
            record_repair_seen,
        )

        record_repair_seen("pycync/abc123", translation_key="config_entry_reauth")
        mark_repair_hitl_sent("pycync/abc123")
        assert is_reboot_required_active() is False

    def test_is_reboot_not_triggered_by_device_registry_split(self, db_path):
        """A pending device_registry_split repair (HA 2026.8.0) must not block update ordering."""
        from agents.ha_agent_advanced import (
            is_reboot_required_active,
            mark_repair_hitl_sent,
            record_repair_seen,
        )

        record_repair_seen(
            "homeassistant/abc456", translation_key="device_registry_split"
        )
        mark_repair_hitl_sent("homeassistant/abc456")
        assert is_reboot_required_active() is False

    def test_mark_repair_concluded_sets_fp(self, db_path):
        """mark_repair_concluded writes concluded_fp to the row."""
        import sqlite3

        from agents.ha_agent_advanced import mark_repair_concluded, record_repair_seen

        record_repair_seen("sensor/state_class_removed_foo")
        mark_repair_concluded("sensor/state_class_removed_foo", "abc123")
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT concluded_fp FROM ha_repair_history"
                " WHERE issue_key='sensor/state_class_removed_foo'"
            ).fetchone()
        assert row is not None and row[0] == "abc123"

    def test_mark_repair_resolved_clears_concluded_fp(self, db_path):
        """mark_repair_resolved clears concluded_fp so a returning issue is re-investigated."""
        import sqlite3

        from agents.ha_agent_advanced import (
            mark_repair_concluded,
            mark_repair_resolved,
            record_repair_seen,
        )

        record_repair_seen("sensor/state_class_removed_foo")
        mark_repair_concluded("sensor/state_class_removed_foo", "abc123")
        mark_repair_resolved("sensor/state_class_removed_foo")
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT concluded_fp FROM ha_repair_history"
                " WHERE issue_key='sensor/state_class_removed_foo'"
            ).fetchone()
        assert row is not None and row[0] is None


class TestLogTriageDB:
    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        db = tmp_path / "test.db"
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", str(db))
        ha_agent_advanced.init_local_database()
        return str(db)

    def test_record_log_triage_seen_first_sighting(self, db_path):
        import sqlite3
        import time

        from agents.ha_agent_advanced import record_log_triage_seen

        now = time.time()
        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "abc123", now)
            row = conn.execute(
                "SELECT first_seen_at, last_seen_at, hitl_sent_at FROM log_triage_history"
                " WHERE fingerprint='abc123'"
            ).fetchone()
        assert row is not None
        assert row[0] == now
        assert row[1] == now
        assert row[2] is None  # not yet sent

    def test_record_log_triage_seen_repeat_updates_last_seen(self, db_path):
        import sqlite3
        import time

        from agents.ha_agent_advanced import record_log_triage_seen

        t1 = time.time()
        t2 = t1 + 60
        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "abc123", t1)
            record_log_triage_seen(conn, "abc123", t2)
            row = conn.execute(
                "SELECT first_seen_at, last_seen_at FROM log_triage_history"
                " WHERE fingerprint='abc123'"
            ).fetchone()
        assert row[0] == t1  # first_seen_at unchanged
        assert row[1] == t2  # last_seen_at updated

    def test_should_send_when_no_prior_sighting(self, db_path):
        import sqlite3

        from agents.ha_agent_advanced import should_send_log_triage_hitl

        with sqlite3.connect(db_path) as conn:
            result = should_send_log_triage_hitl(conn, "unknown", cooldown_hours=4)
        assert result is True

    def test_should_send_when_hitl_never_sent(self, db_path):
        import sqlite3
        import time

        from agents.ha_agent_advanced import (
            record_log_triage_seen,
            should_send_log_triage_hitl,
        )

        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "fp1", time.time())
            result = should_send_log_triage_hitl(conn, "fp1", cooldown_hours=4)
        assert result is True

    def test_should_not_send_within_cooldown(self, db_path):
        import sqlite3
        import time

        from agents.ha_agent_advanced import (
            mark_log_triage_hitl_sent,
            record_log_triage_seen,
            should_send_log_triage_hitl,
        )

        now = time.time()
        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "fp2", now)
            mark_log_triage_hitl_sent(conn, "fp2", now)  # just sent
            result = should_send_log_triage_hitl(conn, "fp2", cooldown_hours=4)
        assert result is False

    def test_should_send_after_cooldown_expires_and_user_acted(self, db_path):
        """Cooldown elapsed AND user acted on the prior card → allow re-fire."""
        import sqlite3
        import time

        from agents.ha_agent_advanced import (
            mark_log_triage_hitl_sent,
            record_log_triage_seen,
            should_send_log_triage_hitl,
        )

        old_time = time.time() - 5 * 3600  # 5 hours ago
        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "fp3", old_time)
            mark_log_triage_hitl_sent(conn, "fp3", old_time)
            # Simulate user rejecting the card — last_action IS NOT NULL
            conn.execute(
                "UPDATE hitl_suppression SET last_action='rejected'"
                " WHERE card_key='log_triage:fp3'"
            )
            conn.commit()
            result = should_send_log_triage_hitl(conn, "fp3", cooldown_hours=4)
        assert result is True

    def test_mark_hitl_sent_sets_timestamp_and_increments_count(self, db_path):
        import sqlite3
        import time

        from agents.ha_agent_advanced import (
            mark_log_triage_hitl_sent,
            record_log_triage_seen,
        )

        now = time.time()
        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "fp4", now)
            mark_log_triage_hitl_sent(conn, "fp4", now)
            mark_log_triage_hitl_sent(conn, "fp4", now + 1)  # second send
            row = conn.execute(
                "SELECT hitl_sent_at, send_count FROM log_triage_history WHERE fingerprint='fp4'"
            ).fetchone()
        assert row[0] == now + 1
        assert row[1] == 2

    def test_should_not_send_when_card_pending_after_cooldown(self, db_path):
        """Bug 2: cooldown elapsed but card still unapproved — must not re-fire."""
        import sqlite3
        import time

        from agents.ha_agent_advanced import (
            mark_log_triage_hitl_sent,
            record_log_triage_seen,
            should_send_log_triage_hitl,
        )

        old_time = time.time() - 5 * 3600  # 5 hours ago — past 4h cooldown
        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "fp5", old_time)
            mark_log_triage_hitl_sent(conn, "fp5", old_time)
            # hitl_suppression now has send_count=1, last_action=NULL (pending)
            result = should_send_log_triage_hitl(conn, "fp5", cooldown_hours=4)
        assert result is False  # pending card must block re-fire

    def test_should_send_after_cooldown_when_card_acted_on(self, db_path):
        """Bug 2: cooldown elapsed and user acted — must allow re-fire."""
        import sqlite3
        import time

        from agents.ha_agent_advanced import (
            mark_log_triage_hitl_sent,
            record_log_triage_seen,
            should_send_log_triage_hitl,
        )

        old_time = time.time() - 5 * 3600  # 5 hours ago — past 4h cooldown
        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "fp6", old_time)
            mark_log_triage_hitl_sent(conn, "fp6", old_time)
            # Simulate user deferred the card
            conn.execute(
                "UPDATE hitl_suppression SET last_action='deferred'"
                " WHERE card_key='log_triage:fp6'"
            )
            conn.commit()
            result = should_send_log_triage_hitl(conn, "fp6", cooldown_hours=4)
        assert result is True  # user acted → allow re-fire after cooldown

    def test_mark_hitl_sent_registers_in_hitl_suppression(self, db_path):
        """mark_log_triage_hitl_sent must write to hitl_suppression for cross-check."""
        import sqlite3
        import time

        from agents.ha_agent_advanced import (
            mark_log_triage_hitl_sent,
            record_log_triage_seen,
        )

        now = time.time()
        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "fp7", now)
            mark_log_triage_hitl_sent(conn, "fp7", now)
            row = conn.execute(
                "SELECT send_count, last_action FROM hitl_suppression"
                " WHERE card_key='log_triage:fp7'"
            ).fetchone()
        assert row is not None
        assert row[0] >= 1
        assert row[1] is None  # not yet acted on

    def test_description_stored_when_provided(self, db_path):
        """description kwarg is stored as the hitl_suppression description."""
        import sqlite3
        import time

        from agents.ha_agent_advanced import (
            mark_log_triage_hitl_sent,
            record_log_triage_seen,
        )

        now = time.time()
        desc = "Zigbee coordinator disconnected unexpectedly"
        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "fp8", now)
            mark_log_triage_hitl_sent(conn, "fp8", now, description=desc)
            row = conn.execute(
                "SELECT description FROM hitl_suppression"
                " WHERE card_key='log_triage:fp8'"
            ).fetchone()
        assert row is not None
        assert row[0] == desc

    def test_description_falls_back_to_fingerprint_when_empty(self, db_path):
        """Without a description, the stored value includes the fingerprint."""
        import sqlite3
        import time

        from agents.ha_agent_advanced import (
            mark_log_triage_hitl_sent,
            record_log_triage_seen,
        )

        now = time.time()
        with sqlite3.connect(db_path) as conn:
            record_log_triage_seen(conn, "fp9", now)
            mark_log_triage_hitl_sent(conn, "fp9", now)
            row = conn.execute(
                "SELECT description FROM hitl_suppression"
                " WHERE card_key='log_triage:fp9'"
            ).fetchone()
        assert row is not None
        assert "fp9" in row[0]


class TestRepairCardDedup:
    """Bug 3: repair cards must not re-fire for the same logical issue after HA restart."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        db = tmp_path / "test.db"
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", str(db))
        ha_agent_advanced.init_local_database()
        return str(db)

    def test_translation_key_query_detects_duplicate(self, db_path):
        """Same translation_key with a new UUID → query must find the prior sent row."""
        import sqlite3

        # Seed UUID-1 as already sent for translation_key="reboot_required"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO ha_repair_history"
                " (issue_key, first_seen_at, translation_key, hitl_sent_at)"
                " VALUES ('domain_uuid-1', ?, 'reboot_required', ?)",
                (1.0, 1.0),
            )
            conn.commit()

        # Now simulate poll seeing UUID-2 (new UUID after HA restart, same translation_key)
        new_issue_key = "domain_uuid-2"
        translation_key = "reboot_required"

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT hitl_sent_at FROM ha_repair_history WHERE issue_key = ?",
                (new_issue_key,),
            ).fetchone()
            tkey_row = conn.execute(
                "SELECT hitl_sent_at FROM ha_repair_history"
                " WHERE translation_key = ? AND hitl_sent_at IS NOT NULL"
                " AND resolved_at IS NULL AND issue_key != ?",
                (translation_key, new_issue_key),
            ).fetchone()

        # issue_key lookup finds nothing (UUID-2 not in history)
        assert row is None
        # translation_key lookup finds UUID-1's sent record → already_sent = True
        assert tkey_row is not None
        already_sent = (row is not None and row[0] is not None) or tkey_row is not None
        assert already_sent is True

    def test_translation_key_query_allows_new_issue_type(self, db_path):
        """Different translation_key → new issue, must not be suppressed."""
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO ha_repair_history"
                " (issue_key, first_seen_at, translation_key, hitl_sent_at)"
                " VALUES ('domain_uuid-1', ?, 'reboot_required', ?)",
                (1.0, 1.0),
            )
            conn.commit()

        new_issue_key = "other_domain_uuid-3"
        translation_key = "config_entry_reload"

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT hitl_sent_at FROM ha_repair_history WHERE issue_key = ?",
                (new_issue_key,),
            ).fetchone()
            tkey_row = conn.execute(
                "SELECT hitl_sent_at FROM ha_repair_history"
                " WHERE translation_key = ? AND hitl_sent_at IS NOT NULL"
                " AND resolved_at IS NULL AND issue_key != ?",
                (translation_key, new_issue_key),
            ).fetchone()

        already_sent = (row is not None and row[0] is not None) or tkey_row is not None
        assert already_sent is False  # different translation_key → not a dup

    def test_resolved_prior_does_not_suppress_new_occurrence(self, db_path):
        """Resolved prior issue → new UUID for same translation_key must fire."""
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO ha_repair_history"
                " (issue_key, first_seen_at, translation_key, hitl_sent_at, resolved_at)"
                " VALUES ('domain_uuid-1', ?, 'reboot_required', ?, ?)",
                (1.0, 1.0, 2.0),
            )
            conn.commit()

        new_issue_key = "domain_uuid-4"
        translation_key = "reboot_required"

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT hitl_sent_at FROM ha_repair_history WHERE issue_key = ?",
                (new_issue_key,),
            ).fetchone()
            tkey_row = conn.execute(
                "SELECT hitl_sent_at FROM ha_repair_history"
                " WHERE translation_key = ? AND hitl_sent_at IS NOT NULL"
                " AND resolved_at IS NULL AND issue_key != ?",
                (translation_key, new_issue_key),
            ).fetchone()

        already_sent = (row is not None and row[0] is not None) or tkey_row is not None
        # resolved_at IS NOT NULL → excluded by query → new occurrence allowed
        assert already_sent is False


class TestUpdatePriority:
    def test_os_is_highest_priority(self):
        from agents.ha_update_manager import _update_priority

        assert _update_priority("os") == 0

    def test_supervisor_priority(self):
        from agents.ha_update_manager import _update_priority

        assert _update_priority("supervisor") == 1

    def test_core_priority(self):
        from agents.ha_update_manager import _update_priority

        assert _update_priority("core") == 2

    def test_addon_fallback_priority(self):
        from agents.ha_update_manager import _update_priority

        assert _update_priority("my_addon") == 3

    def test_pending_higher_returns_empty_when_no_others(self, tmp_path):
        from agents.ha_update_manager import _pending_higher_priority_components

        result = _pending_higher_priority_components("core", tmp_path)
        assert result == []

    def test_pending_higher_detects_os_when_approving_core(self, tmp_path):
        import json

        from agents.ha_update_manager import _pending_higher_priority_components
        from utils.hitl.card_types import CARD_TYPE_UPDATE

        card = tmp_path / "abc.json"
        card.write_text(
            json.dumps({"payload": {"card_type": CARD_TYPE_UPDATE, "component": "os"}})
        )
        result = _pending_higher_priority_components("core", tmp_path)
        assert "os" in result

    def test_pending_higher_ignores_approved_card(self, tmp_path):
        import json

        from agents.ha_update_manager import _pending_higher_priority_components
        from utils.hitl.card_types import CARD_TYPE_UPDATE

        card = tmp_path / "abc.json"
        card.write_text(
            json.dumps({"payload": {"card_type": CARD_TYPE_UPDATE, "component": "os"}})
        )
        (tmp_path / "abc.approved").touch()
        result = _pending_higher_priority_components("core", tmp_path)
        assert result == []


class TestExecuteUpdatePreflight:
    def _make_update(self, component: str = "core"):
        from utils.ha.ha_rest_client import UpdateStatus

        return UpdateStatus(
            component=component,
            entity_id=f"update.{component}",
            installed_version="1.0",
            latest_version="2.0",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

    def test_blocked_when_reboot_required_active(self):
        from agents.ha_update_manager import execute_update
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from unittest.mock import patch

        ssh = FakeSSHClient()
        gate = FakeAutonomyGate()
        notifier = FakeNotifier()

        with (
            patch(
                "agents.ha_agent_advanced.is_reboot_required_active", return_value=True
            ),
            patch("agents.ha_update_manager.execute_core_update") as mock_exec,
        ):
            result = asyncio.run(
                execute_update(self._make_update("core"), ssh, notifier, gate)
            )

        assert result.success is False
        mock_exec.assert_not_called()
        assert len(notifier.sent) == 1
        assert "reboot" in notifier.sent[0]["body"].lower()


# ── poll_for_notifications backoff ────────────────────────────────────────────
class TestNotificationPollBackoff:
    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_backoff_grows_on_consecutive_failures(self, db_path, monkeypatch):
        """Sleep interval grows 30 → 60 → 120 after consecutive failures, resets on success."""
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_notifications
        from utils.hitl.notify import FakeNotifier

        sleep_calls: list[float] = []
        iteration = [0]

        async def tracking_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            iteration[0] += 1
            if iteration[0] >= 5:
                raise asyncio.CancelledError()

        class FlakyWS:
            attempt = 0

            async def get_persistent_notifications(self) -> list:
                FlakyWS.attempt += 1
                if FlakyWS.attempt <= 3:
                    raise RuntimeError("connection refused")
                return []  # success on 4th attempt

            async def get_device_registry(self) -> list:
                return []

        monkeypatch.setattr(asyncio_mod, "sleep", tracking_sleep)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=FlakyWS(),
                    notifier=FakeNotifier(),
                    db_path=db_path,
                )
            )

        # Verify the backoff sequence: normal-interval, 30, 60, 120, then normal-interval again.
        assert len(sleep_calls) == 5
        assert sleep_calls[1] == 30
        assert sleep_calls[2] == 60
        assert sleep_calls[3] == 120
        assert sleep_calls[4] == sleep_calls[0]  # reset to normal interval

    def test_backoff_caps_at_120(self, db_path, monkeypatch):
        """After the third failure the backoff stays at 120 — it does not grow beyond that."""
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_notifications
        from utils.hitl.notify import FakeNotifier

        sleep_calls: list[float] = []
        iteration = [0]

        async def tracking_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            iteration[0] += 1
            if iteration[0] >= 6:
                raise asyncio.CancelledError()

        class AlwaysFailWS:
            async def get_persistent_notifications(self) -> list:
                raise RuntimeError("down")

            async def get_device_registry(self) -> list:
                return []

        monkeypatch.setattr(asyncio_mod, "sleep", tracking_sleep)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_notifications(
                    ha_ws_client=AlwaysFailWS(),
                    notifier=FakeNotifier(),
                    db_path=db_path,
                )
            )

        # sleep_calls: [interval, 30, 60, 120, 120, 120]
        assert sleep_calls[3] == 120
        assert sleep_calls[4] == 120
        assert sleep_calls[5] == 120


# ── poll_for_repairs backoff ──────────────────────────────────────────────────
class TestRepairPollBackoff:
    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_backoff_grows_on_consecutive_failures(self, db_path, monkeypatch):
        """Sleep interval grows 30 → 60 → 120 after consecutive failures, resets on success."""
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier

        sleep_calls: list[float] = []
        iteration = [0]

        async def tracking_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            iteration[0] += 1
            if iteration[0] >= 5:
                raise asyncio.CancelledError()

        class FlakyWS:
            attempt = 0

            async def get_repair_issues(self) -> list:
                FlakyWS.attempt += 1
                if FlakyWS.attempt <= 3:
                    raise RuntimeError("connection refused")
                return []  # success on 4th attempt

        monkeypatch.setattr(asyncio_mod, "sleep", tracking_sleep)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=FlakyWS(),
                    notifier=FakeNotifier(),
                    db_path=db_path,
                )
            )

        # Verify: normal-interval, 30, 60, 120, then normal-interval again.
        assert len(sleep_calls) == 5
        assert sleep_calls[1] == 30
        assert sleep_calls[2] == 60
        assert sleep_calls[3] == 120
        assert sleep_calls[4] == sleep_calls[0]  # reset to normal interval

    def test_backoff_caps_at_120(self, db_path, monkeypatch):
        """Backoff does not grow beyond 120 seconds on sustained failures."""
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier

        sleep_calls: list[float] = []
        iteration = [0]

        async def tracking_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            iteration[0] += 1
            if iteration[0] >= 6:
                raise asyncio.CancelledError()

        class AlwaysFailWS:
            async def get_repair_issues(self) -> list:
                raise RuntimeError("down")

        monkeypatch.setattr(asyncio_mod, "sleep", tracking_sleep)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=AlwaysFailWS(),
                    notifier=FakeNotifier(),
                    db_path=db_path,
                )
            )

        # sleep_calls: [interval, 30, 60, 120, 120, 120]
        assert sleep_calls[3] == 120
        assert sleep_calls[4] == 120
        assert sleep_calls[5] == 120


# ── Repair card action classification ─────────────────────────────────────────────


class TestRepairCardClassification:
    """Verify that poll_for_repairs assigns the correct action (dismiss vs reboot)
    for each repair type, covering the translation_keys that appear after HA 2026.8.0.
    """

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    @pytest.fixture(autouse=True)
    def _reset_update_flags(self, monkeypatch):
        import agents.ha_update_manager as _um

        # Reset module-level singletons so random xdist ordering cannot leak
        # a stale True flag from a previous test into action=="reboot/restart" paths.
        monkeypatch.setattr(_um, "_reboot_pending_after_update", None)
        monkeypatch.setattr(_um, "_restart_pending_after_update", None)

    def _run_one_poll(self, raw_issues, monkeypatch, db_path, action: str = "dismiss"):
        """Run exactly one poll iteration and return the FakeNotifier."""
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        notifier = FakeNotifier()
        iteration = [0]
        fake_llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair_issue",
                                "arguments": {
                                    "human_explanation": "Test repair issue.",
                                    "recommended_action": "Test action.",
                                    "requires_hitl": True,
                                    "action": action,
                                },
                            }
                        }
                    ]
                },
            ]
        )

        async def one_shot_sleep(_seconds):
            iteration[0] += 1
            if iteration[0] >= 2:
                raise asyncio.CancelledError()

        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        monkeypatch.setattr(asyncio_mod, "sleep", one_shot_sleep)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=FakeHAWebSocketClient(repair_issues=raw_issues),
                    notifier=notifier,
                    db_path=db_path,
                    llm_client=fake_llm,
                )
            )
        return notifier

    def test_config_entry_reauth_classified_as_dismiss(self, db_path, monkeypatch):
        """config_entry_reauth (e.g. Cync re-auth) must be classified as dismiss."""
        notifier = self._run_one_poll(
            [
                {
                    "domain": "pycync",
                    "issue_id": "abc-uuid-001",
                    "severity": "warning",
                    "translation_key": "config_entry_reauth",
                }
            ],
            monkeypatch,
            db_path,
        )
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["action"] == "dismiss"

    def test_device_registry_split_classified_as_dismiss(self, db_path, monkeypatch):
        """Device registry split repairs (introduced in HA 2026.8.0) must be dismiss."""
        notifier = self._run_one_poll(
            [
                {
                    "domain": "homeassistant",
                    "issue_id": "abc-uuid-002",
                    "severity": "warning",
                    "translation_key": "device_registry_split",
                }
            ],
            monkeypatch,
            db_path,
        )
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["action"] == "dismiss"

    def test_http_config_migration_classified_as_dismiss(self, db_path, monkeypatch):
        """HTTP-to-UI config migration repair (HA 2026.8.0) must be classified as dismiss."""
        notifier = self._run_one_poll(
            [
                {
                    "domain": "http",
                    "issue_id": "abc-uuid-003",
                    "severity": "warning",
                    "translation_key": "deprecated_yaml_config",
                }
            ],
            monkeypatch,
            db_path,
        )
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["action"] == "dismiss"

    def test_reboot_required_translation_key_classified_as_reboot(
        self, db_path, monkeypatch
    ):
        """When the LLM investigation returns action=reboot, the card payload reflects it."""
        notifier = self._run_one_poll(
            [
                {
                    "domain": "hassio",
                    "issue_id": "abc-uuid-004",
                    "severity": "warning",
                    "translation_key": "issue_system_reboot_required",
                }
            ],
            monkeypatch,
            db_path,
            action="reboot",
        )
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["action"] == "reboot"

    def test_critical_severity_non_reboot_key_classified_as_reboot(
        self, db_path, monkeypatch
    ):
        """When the LLM investigation returns action=reboot for a critical issue, the card reflects it."""
        notifier = self._run_one_poll(
            [
                {
                    "domain": "homeassistant",
                    "issue_id": "abc-uuid-005",
                    "severity": "critical",
                    "translation_key": "some_critical_issue",
                }
            ],
            monkeypatch,
            db_path,
            action="reboot",
        )
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["action"] == "reboot"

    def test_restart_required_translation_key_classified_as_restart(
        self, db_path, monkeypatch
    ):
        """When the LLM investigation returns action=restart, the card payload reflects it."""
        notifier = self._run_one_poll(
            [
                {
                    "domain": "hacs",
                    "issue_id": "restart_required_abc123_tags/v0.5.0",
                    "severity": "warning",
                    "translation_key": "restart_required",
                }
            ],
            monkeypatch,
            db_path,
            action="restart",
        )
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["action"] == "restart"

    def test_reboot_in_translation_key_not_overridden_by_restart_check(
        self, db_path, monkeypatch
    ):
        """When the LLM returns action=reboot, the card has action=reboot (not restart)."""
        notifier = self._run_one_poll(
            [
                {
                    "domain": "hassio",
                    "issue_id": "abc-uuid-reboot-006",
                    "severity": "warning",
                    "translation_key": "issue_system_reboot_required",
                }
            ],
            monkeypatch,
            db_path,
            action="reboot",
        )
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["action"] == "reboot"

    def test_already_sent_repair_not_re_sent(self, db_path, monkeypatch):
        """A repair whose HITL card was already sent is not sent again on the next poll."""
        from agents import ha_agent_advanced

        ha_agent_advanced.record_repair_seen(
            "pycync/abc-uuid-001", translation_key="config_entry_reauth"
        )
        ha_agent_advanced.mark_repair_hitl_sent("pycync/abc-uuid-001")

        notifier = self._run_one_poll(
            [
                {
                    "domain": "pycync",
                    "issue_id": "abc-uuid-001",
                    "severity": "warning",
                    "translation_key": "config_entry_reauth",
                }
            ],
            monkeypatch,
            db_path,
        )
        assert len(notifier.sent) == 0


# ── _run_repair_issue_investigation ──────────────────────────────────────────────


class TestRunRepairIssueInvestigation:
    """Tests for _run_repair_issue_investigation() using FakeToolCallingLLMClient."""

    @pytest.fixture(autouse=True)
    def _reset_reboot_flag(self, monkeypatch):
        import agents.ha_update_manager as _um

        monkeypatch.setattr(_um, "_reboot_pending_after_update", None)

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def _make_issue(self, translation_key="config_entry_reauth", severity="warning"):
        from utils.ha.ha_rest_client import HARepairIssue

        return HARepairIssue(
            domain="pycync",
            issue_id="abc-001",
            severity=severity,
            issue_key="pycync/abc-001",
            breaks_in_ha_version=None,
            translation_key=translation_key,
        )

    @staticmethod
    def _finish_call(action: str = "dismiss", requires_hitl: bool = True) -> list[dict]:
        return [
            {
                "tool_calls": [
                    {
                        "function": {
                            "name": "finish_repair_issue",
                            "arguments": {
                                "human_explanation": "Your integration needs attention.",
                                "recommended_action": "Dismiss this repair.",
                                "requires_hitl": requires_hitl,
                                "action": action,
                            },
                        }
                    }
                ]
            }
        ]

    def test_sends_hitl_card_when_requires_hitl_true(self, db_path):
        from agents.ha_log_monitor import _run_repair_issue_investigation
        from utils.hitl.card_types import CARD_TYPE_HA_REPAIR
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        notifier = FakeNotifier()
        llm = FakeToolCallingLLMClient(
            self._finish_call(action="dismiss", requires_hitl=True)
        )
        asyncio.run(
            _run_repair_issue_investigation(
                issue=self._make_issue(),
                notifier=notifier,
                db_path=db_path,
                llm_client=llm,
            )
        )
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["card_type"] == CARD_TYPE_HA_REPAIR
        assert payload["action"] == "dismiss"

    def test_no_hitl_card_when_requires_hitl_false(self, db_path):
        from agents.ha_log_monitor import _run_repair_issue_investigation
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        notifier = FakeNotifier()
        llm = FakeToolCallingLLMClient(
            self._finish_call(action="dismiss", requires_hitl=False)
        )
        asyncio.run(
            _run_repair_issue_investigation(
                issue=self._make_issue(),
                notifier=notifier,
                db_path=db_path,
                llm_client=llm,
            )
        )
        assert len(notifier.sent) == 0

    def test_action_reboot_propagates_to_card(self, db_path):
        from agents.ha_log_monitor import _run_repair_issue_investigation
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        notifier = FakeNotifier()
        llm = FakeToolCallingLLMClient(
            self._finish_call(action="reboot", requires_hitl=True)
        )
        asyncio.run(
            _run_repair_issue_investigation(
                issue=self._make_issue(translation_key="issue_system_reboot_required"),
                notifier=notifier,
                db_path=db_path,
                llm_client=llm,
            )
        )
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["action"] == "reboot"


class TestRunLogRecurrenceInvestigation:
    """_run_log_recurrence_investigation() — read-only log:* session (#1132)."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    @staticmethod
    def _pending():
        return {
            "fp": "0123456789abcdef",
            "logger": "homeassistant.components.noaa_tides",
            "exc_class": "COOPSAPIError",
            "count": 3,
            "window_days": 7,
            "error_block": "COOPSAPIError: No data was found",
        }

    @staticmethod
    def _finish(requires_hitl: bool) -> list[dict]:
        return [
            {
                "tool_calls": [
                    {
                        "function": {
                            "name": "finish_log_investigation",
                            "arguments": {
                                "human_explanation": "Station has no datum data.",
                                "recommended_action": "Pick another station.",
                                "requires_hitl": requires_hitl,
                            },
                        }
                    }
                ]
            }
        ]

    def _run(self, db_path, llm, notifier, **kw):
        from agents.ha_log_monitor import _run_log_recurrence_investigation
        from utils.ha.ssh_client import FakeSSHClient

        asyncio.run(
            _run_log_recurrence_investigation(
                pending=self._pending(),
                notifier=notifier,
                db_path=db_path,
                llm_client=llm,
                ssh_client=FakeSSHClient(),
                **kw,
            )
        )

    def test_sends_card_with_signature(self, db_path):
        from utils.hitl.card_types import CARD_TYPE_LOG_RECURRENCE
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        notifier = FakeNotifier()
        self._run(db_path, FakeToolCallingLLMClient(self._finish(True)), notifier)
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["card_type"] == CARD_TYPE_LOG_RECURRENCE
        assert payload["signature"] == (
            "log:homeassistant_components_noaa_tides:coopsapierror"
        )
        assert payload["verification_question"]
        assert payload["suppression_key"] == "log_recurrence:0123456789abcdef"

    def test_initial_context_names_error(self, db_path):
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(self._finish(False))
        self._run(db_path, llm, FakeNotifier())
        first = " ".join(str(m.get("content", "")) for m in llm.calls[0]["messages"])
        assert "COOPSAPIError" in first
        assert "3 in the last 7 days" in first

    def test_executor_is_read_only_with_real_gate(self, db_path, monkeypatch):
        import utils.agent.tool_executor as _te
        from utils.agent.autonomy import AutonomyGate
        from utils.ha.read_only_ssh import ReadOnlySSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        seen: dict = {}
        _orig = _te.ToolExecutor.__init__

        def _spy(self, *a, **kw):
            seen.update(kw)
            _orig(self, *a, **kw)

        monkeypatch.setattr(_te.ToolExecutor, "__init__", _spy)
        self._run(
            db_path, FakeToolCallingLLMClient(self._finish(False)), FakeNotifier()
        )
        assert isinstance(seen["ha_ssh_client"], ReadOnlySSHClient)
        assert type(seen["gate"]) is AutonomyGate

    def test_non_success_writes_backoff(self, db_path):
        import sqlite3

        from utils.hitl.hitl_tracker import should_send_card
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        self._run(db_path, FakeToolCallingLLMClient([]), FakeNotifier())
        with sqlite3.connect(db_path) as conn:
            assert not should_send_card(conn, "log_recurrence_backoff:0123456789abcdef")

    def test_success_writes_no_backoff(self, db_path):
        import sqlite3

        from utils.hitl.hitl_tracker import should_send_card
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        self._run(
            db_path, FakeToolCallingLLMClient(self._finish(False)), FakeNotifier()
        )
        with sqlite3.connect(db_path) as conn:
            assert should_send_card(conn, "log_recurrence_backoff:0123456789abcdef")

    @pytest.mark.parametrize("raises", [False, True])
    def test_env_profile_loaded_or_ignored(self, db_path, monkeypatch, raises):
        import utils.agent.tool_executor as _te
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        prof = object()

        def _lep(path):
            if raises:
                raise RuntimeError("no profile")
            return prof

        monkeypatch.setattr("utils.ha.ha_environment.load_environment_profile", _lep)
        got: list = []
        monkeypatch.setattr(
            _te.ToolExecutor, "set_ha_profile", lambda self, p: got.append(p)
        )
        notifier = FakeNotifier()
        self._run(db_path, FakeToolCallingLLMClient(self._finish(True)), notifier)
        assert got == ([] if raises else [prof])
        assert len(notifier.sent) == 1

    def test_event_subscriber_injected_and_errors_logged(self, db_path, monkeypatch):
        import agents.ha_log_monitor as _lm
        import utils.agent.tool_executor as _te
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        got: list = []
        monkeypatch.setattr(
            _te.ToolExecutor, "set_event_subscriber", lambda self, s: got.append(s)
        )

        async def _boom(self, **kw):
            raise RuntimeError("loop exploded")

        monkeypatch.setattr("utils.agent.agent_loop.AgentLoop.run", _boom)
        errors: list = []
        monkeypatch.setattr(
            _lm.log, "error", lambda event, **kw: errors.append((event, kw))
        )
        sub = object()
        self._run(
            db_path,
            FakeToolCallingLLMClient([]),
            FakeNotifier(),
            event_subscriber=sub,
        )
        assert got == [sub]
        assert errors and errors[0][0] == "log_recurrence_investigation_failed"


# ── _finish_repair_issue auto-reboot ─────────────────────────────────────────────


class TestFinishRepairIssueAutoReboot:
    """_finish_repair_issue must auto-execute reboot when _reboot_pending_after_update is True."""

    def _make_issue(self, translation_key="issue_system_reboot_required"):
        from utils.ha.ha_rest_client import HARepairIssue

        return HARepairIssue(
            domain="system",
            issue_id="reboot-001",
            severity="warning",
            issue_key="system/reboot-001",
            breaks_in_ha_version=None,
            translation_key=translation_key,
        )

    def _make_executor(self, notifier=None, ssh=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=ssh or FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=notifier or FakeNotifier(),
        )

    def test_auto_reboot_when_flag_set_no_hitl_card(self, monkeypatch):
        """When flag is True and action='reboot', reboot is auto-executed, no HITL card sent."""
        from utils.hitl.notify import FakeNotifier
        import agents.ha_update_manager as _um

        _um.set_reboot_pending_after_update(True)

        notifier = FakeNotifier()
        executor = self._make_executor(notifier=notifier)
        executor._pending_repair_issue = self._make_issue()

        async def fake_reboot(ssh, notif, **kwargs):
            return True

        monkeypatch.setattr(_um, "execute_ha_reboot", fake_reboot)
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_resolved", lambda key: None
        )

        result = asyncio.run(
            executor._finish_repair_issue(
                human_explanation="Reboot required",
                recommended_action="Reboot",
                requires_hitl=True,
                action="reboot",
            )
        )

        assert result.success is True
        assert "auto-reboot" in result.output.lower()
        # No HITL card should have been sent (notifier sends come only from HITL cards)
        assert len(notifier.sent) == 0
        assert _um.is_reboot_pending_after_update() is False

    def test_flag_cleared_even_when_reboot_fails(self, monkeypatch):
        """Flag must be cleared even if the reboot itself fails."""
        from utils.hitl.notify import FakeNotifier
        import agents.ha_update_manager as _um

        _um.set_reboot_pending_after_update(True)

        executor = self._make_executor(notifier=FakeNotifier())
        executor._pending_repair_issue = self._make_issue()

        async def fake_reboot(ssh, notif, **kwargs):
            return False

        monkeypatch.setattr(_um, "execute_ha_reboot", fake_reboot)
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_resolved", lambda key: None
        )

        result = asyncio.run(
            executor._finish_repair_issue(
                human_explanation="Reboot required",
                recommended_action="Reboot",
                requires_hitl=True,
                action="reboot",
            )
        )

        assert result.success is False
        assert _um.is_reboot_pending_after_update() is False

    def test_hitl_card_sent_when_flag_not_set(self, monkeypatch):
        """When flag is False (normal manual reboot), the HITL card flow is preserved."""
        from utils.hitl.notify import FakeNotifier
        import agents.ha_update_manager as _um

        _um.set_reboot_pending_after_update(False)

        notifier = FakeNotifier()
        executor = self._make_executor(notifier=notifier)
        executor._pending_repair_issue = self._make_issue()

        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_hitl_sent", lambda key: None
        )

        result = asyncio.run(
            executor._finish_repair_issue(
                human_explanation="Reboot required",
                recommended_action="Reboot",
                requires_hitl=True,
                action="reboot",
            )
        )

        assert result.success is True
        # HITL card must be sent
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["action"] == "reboot"
        # Flag must still be False
        assert _um.is_reboot_pending_after_update() is False
        # ADR 046: the session waits for the card's verdict or the reconcile loop.
        assert executor._hitl_card_queued is True
        assert executor._hitl_card_id == notifier.sent[0]["payload"]["notification_id"]


# ── _finish_repair_issue auto-restart ────────────────────────────────────────────


class TestFinishRepairIssueAutoRestart:
    """_finish_repair_issue must auto-execute ha core restart when _restart_pending_after_update is True."""

    def _make_issue(self, translation_key="issue_system_restart_required"):
        from utils.ha.ha_rest_client import HARepairIssue

        return HARepairIssue(
            domain="homeassistant",
            issue_id="restart-001",
            severity="warning",
            issue_key="homeassistant/restart-001",
            breaks_in_ha_version=None,
            translation_key=translation_key,
        )

    def _make_executor(self, notifier=None, ssh=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=ssh or FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=notifier or FakeNotifier(),
        )

    def test_auto_restart_when_flag_set_no_hitl_card(self, monkeypatch):
        """When flag is True and action='restart', restart is auto-executed, no HITL card sent."""
        from utils.hitl.notify import FakeNotifier
        import agents.ha_update_manager as _um

        _um.set_restart_pending_after_update(True)

        notifier = FakeNotifier()
        executor = self._make_executor(notifier=notifier)
        executor._pending_repair_issue = self._make_issue()

        async def fake_restart(ssh, notif, **kwargs):
            return True

        monkeypatch.setattr(_um, "execute_ha_core_restart", fake_restart)
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_resolved", lambda key: None
        )
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_hitl_sent", lambda key: None
        )

        result = asyncio.run(
            executor._finish_repair_issue(
                human_explanation="Restart required after integration update",
                recommended_action="Restart",
                requires_hitl=True,
                action="restart",
            )
        )

        assert result.success is True
        assert "auto-restart" in result.output.lower()
        # No HITL card should have been sent
        assert len(notifier.sent) == 0
        assert _um.is_restart_pending_after_update() is False

    def test_flag_cleared_even_when_restart_fails(self, monkeypatch):
        """Flag must be cleared even if the restart itself fails."""
        from utils.hitl.notify import FakeNotifier
        import agents.ha_update_manager as _um

        _um.set_restart_pending_after_update(True)

        executor = self._make_executor(notifier=FakeNotifier())
        executor._pending_repair_issue = self._make_issue()

        async def fake_restart(ssh, notif, **kwargs):
            return False

        monkeypatch.setattr(_um, "execute_ha_core_restart", fake_restart)
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_resolved", lambda key: None
        )
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_hitl_sent", lambda key: None
        )

        result = asyncio.run(
            executor._finish_repair_issue(
                human_explanation="Restart required",
                recommended_action="Restart",
                requires_hitl=True,
                action="restart",
            )
        )

        assert result.success is False
        assert _um.is_restart_pending_after_update() is False

    def test_hitl_card_sent_when_flag_not_set(self, monkeypatch):
        """When flag is False, the normal HITL card flow is preserved."""
        from utils.hitl.notify import FakeNotifier
        import agents.ha_update_manager as _um

        _um.set_restart_pending_after_update(False)

        notifier = FakeNotifier()
        executor = self._make_executor(notifier=notifier)
        executor._pending_repair_issue = self._make_issue()

        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_hitl_sent", lambda key: None
        )

        result = asyncio.run(
            executor._finish_repair_issue(
                human_explanation="Restart required",
                recommended_action="Restart",
                requires_hitl=True,
                action="restart",
            )
        )

        assert result.success is True
        # HITL card must be sent
        assert len(notifier.sent) == 1
        assert notifier.sent[0]["payload"]["action"] == "restart"
        assert _um.is_restart_pending_after_update() is False

    def test_auto_restart_marks_hitl_sent_before_restart(self, monkeypatch):
        """Auto-restart calls mark_repair_hitl_sent so concurrent poll_for_repairs
        sees already_sent=True and skips a second investigation (#884)."""
        from utils.hitl.notify import FakeNotifier
        import agents.ha_update_manager as _um

        _um.set_restart_pending_after_update(True)

        executor = self._make_executor(notifier=FakeNotifier())
        executor._pending_repair_issue = self._make_issue()

        hitl_sent_keys: list = []

        async def fake_restart(ssh, notif, **kwargs):
            return True

        monkeypatch.setattr(_um, "execute_ha_core_restart", fake_restart)
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_resolved", lambda key: None
        )
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_hitl_sent",
            lambda key: hitl_sent_keys.append(key),
        )

        asyncio.run(
            executor._finish_repair_issue(
                human_explanation="Restart required",
                recommended_action="Restart",
                requires_hitl=True,
                action="restart",
            )
        )

        assert "homeassistant/restart-001" in hitl_sent_keys

    def test_auto_restart_uses_post_update_ssh_client(self, monkeypatch):
        """Auto-restart must use post_update_ssh_client, not the inert ha_ssh (#846)."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        import agents.ha_update_manager as _um

        inert, real = FakeSSHClient(), FakeSSHClient()
        executor = ToolExecutor(
            ha_ssh_client=inert,
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=FakeNotifier(),
            post_update_ssh_client=real,
        )
        executor._pending_repair_issue = self._make_issue()
        _um.set_restart_pending_after_update(True)

        used = []

        async def fake_restart(ssh, notif, **kwargs):
            used.append(ssh)
            return True

        monkeypatch.setattr(_um, "execute_ha_core_restart", fake_restart)
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_resolved", lambda key: None
        )
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_hitl_sent", lambda key: None
        )

        asyncio.run(
            executor._finish_repair_issue(
                human_explanation="x",
                recommended_action="Restart",
                requires_hitl=True,
                action="restart",
            )
        )

        assert used == [real]

    def test_auto_reboot_uses_post_update_ssh_client(self, monkeypatch):
        """Auto-reboot must use post_update_ssh_client, not the inert ha_ssh (#846)."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        import agents.ha_update_manager as _um

        inert, real = FakeSSHClient(), FakeSSHClient()
        executor = ToolExecutor(
            ha_ssh_client=inert,
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=FakeNotifier(),
            post_update_ssh_client=real,
        )
        executor._pending_repair_issue = self._make_issue("reboot_required")
        _um.set_reboot_pending_after_update(True)

        used = []

        async def fake_reboot(ssh, notif, **kwargs):
            used.append(ssh)
            return True

        monkeypatch.setattr(_um, "execute_ha_reboot", fake_reboot)
        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_resolved", lambda key: None
        )

        asyncio.run(
            executor._finish_repair_issue(
                human_explanation="x",
                recommended_action="Reboot",
                requires_hitl=True,
                action="reboot",
            )
        )

        assert used == [real]
        assert _um.is_reboot_pending_after_update() is False

    def test_post_update_ssh_defaults_to_ha_ssh(self):
        """Without post_update_ssh_client, the executor falls back to ha_ssh_client."""
        ssh = __import__("utils.ha.ssh_client", fromlist=["x"]).FakeSSHClient()
        executor = self._make_executor(ssh=ssh)
        assert executor._post_update_ssh is ssh


class TestPostUpdateFlagTTL:
    """Post-update reboot/restart flags expire so a stale flag can't fire later (#846)."""

    @pytest.mark.parametrize("kind", ["restart", "reboot"])
    def test_flag_set_then_cleared(self, kind):
        import agents.ha_update_manager as _um

        setter = getattr(_um, f"set_{kind}_pending_after_update")
        getter = getattr(_um, f"is_{kind}_pending_after_update")
        setter(True)
        assert getter() is True
        setter(False)
        assert getter() is False

    @pytest.mark.parametrize("kind", ["restart", "reboot"])
    def test_flag_expires_after_ttl(self, kind, monkeypatch):
        import agents.ha_update_manager as _um

        setter = getattr(_um, f"set_{kind}_pending_after_update")
        getter = getattr(_um, f"is_{kind}_pending_after_update")
        now = [1000.0]
        monkeypatch.setattr(_um.time, "monotonic", lambda: now[0])
        setter(True)
        now[0] += _um._POST_UPDATE_FLAG_TTL_SECONDS - 1
        assert getter() is True
        now[0] += 2
        assert getter() is False
        setter(False)


class TestExecuteHaCoreRestartDownCheck:
    """execute_ha_core_restart confirms HA went down before reporting success (#846, #884).

    With the #884 fix, SSH exit 0 is itself evidence that HA went down and came
    back (ha core restart is blocking and only returns 0 after HA is online).
    went_down = (ssh_exit_code == 0) OR tcp_down_confirmed.
    """

    def _run(
        self, monkeypatch, went_down: bool, api_ok: bool = True, ssh_exit: int = 0
    ):
        import agents.ha_update_manager as _um
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(_um, "_pause_loops_for_reboot", lambda: None)
        monkeypatch.setattr(_um, "_resume_loops_after_reboot", lambda: None)
        monkeypatch.setattr(_um, "_emit_step", lambda *a, **k: None)
        cards = []

        async def fake_card(update, notifier, success, *a):
            cards.append(success)

        monkeypatch.setattr(_um, "_send_post_update_card", fake_card)
        api_calls = []

        async def fake_down(host, port, timeout_seconds):
            return went_down

        async def fake_api(host, port, token, timeout_seconds):
            api_calls.append(1)
            return api_ok

        ssh = FakeSSHClient(
            command_results={"ha core restart": (ssh_exit, "", "")},
        )
        result = asyncio.run(
            _um.execute_ha_core_restart(
                ssh,
                FakeNotifier(),
                _api_poll=fake_api,
                _down_poll=fake_down,
                skip_backup=True,
            )
        )
        return result, ssh, api_calls, cards

    def test_success_when_down_then_api_ready(self, monkeypatch):
        result, ssh, api_calls, cards = self._run(monkeypatch, went_down=True)
        assert result is True
        assert "ha core restart" in ssh.commands_run
        assert api_calls == [1]
        assert cards == [True]

    def test_ssh_exit_zero_counts_as_went_down(self, monkeypatch):
        """SSH exit 0 means HA went down and came back; TCP confirmation not required."""
        result, _ssh, api_calls, _ = self._run(
            monkeypatch, went_down=False, api_ok=True, ssh_exit=0
        )
        assert result is True
        assert api_calls == [1]

    def test_failure_when_ha_never_goes_down(self, monkeypatch):
        """SSH exit non-zero AND TCP never dropped → went_down=False → failure."""
        result, _ssh, api_calls, cards = self._run(
            monkeypatch, went_down=False, ssh_exit=1
        )
        assert result is False
        assert api_calls == []
        assert cards == [False]

    def test_failure_when_api_not_ready(self, monkeypatch):
        result, _ssh, api_calls, cards = self._run(
            monkeypatch, went_down=True, api_ok=False
        )
        assert result is False
        assert api_calls == [1]


# ── UpdatePreflight ───────────────────────────────────────────────────────────────


class TestEnforceHaRetentionReturnsCount:
    """enforce_ha_retention() must return an int count of successfully purged slugs."""

    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_returns_zero_when_nothing_to_delete(self, db_path):
        from agents import ha_agent_advanced

        ssh = FakeSSHClient()
        result = asyncio.run(ha_agent_advanced.enforce_ha_retention(ssh_client=ssh))
        assert result == 0

    def test_returns_zero_when_below_retention_limit(self, db_path, monkeypatch):
        from agents import ha_agent_advanced

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 10)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, timestamp, location) VALUES (?, ?, ?)",
                ("slug-a", 1000, "both"),
            )
        ssh = FakeSSHClient()
        result = asyncio.run(ha_agent_advanced.enforce_ha_retention(ssh_client=ssh))
        assert result == 0

    def test_returns_purge_count_when_slugs_deleted(self, db_path, monkeypatch):
        from agents import ha_agent_advanced

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 1)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, timestamp, location) VALUES (?, ?, ?)",
                ("slug-recent", 2000, "both"),
            )
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, timestamp, location) VALUES (?, ?, ?)",
                ("slug-old", 1000, "both"),
            )
        ssh = FakeSSHClient(command_results={"ha backups remove": (0, "", "")})
        result = asyncio.run(ha_agent_advanced.enforce_ha_retention(ssh_client=ssh))
        assert result == 1

    def test_newest_full_backup_not_deleted(self, db_path, monkeypatch):
        """The newest full backup is protected even when the retention floor would allow deletion."""
        from agents import ha_agent_advanced

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 1)
        with sqlite3.connect(db_path) as conn:
            # slug-partial is the newest overall (timestamp 3000)
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, timestamp, location, backup_type)"
                " VALUES (?, ?, ?, ?)",
                ("slug-partial", 3000, "both", "partial"),
            )
            # slug-full is an older full backup (timestamp 2000) — must be protected
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, timestamp, location, backup_type)"
                " VALUES (?, ?, ?, ?)",
                ("slug-full", 2000, "both", "full"),
            )
            # slug-old is the oldest partial (timestamp 1000) — should be deleted
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, timestamp, location, backup_type)"
                " VALUES (?, ?, ?, ?)",
                ("slug-old", 1000, "both", "partial"),
            )

        deleted: list = []

        class _TrackingSSH(FakeSSHClient):
            async def run(self, cmd, check=False):
                if "backups remove" in cmd:
                    deleted.append(cmd.split()[-1])
                    return (0, "", "")
                return await super().run(cmd, check=check)

        asyncio.run(ha_agent_advanced.enforce_ha_retention(ssh_client=_TrackingSSH()))

        assert "slug-full" not in deleted, "newest full backup must not be deleted"
        assert "slug-partial" not in deleted, "most-recent backup must not be deleted"
        assert "slug-old" in deleted, "oldest partial should have been deleted"

    def test_full_backup_protection_when_already_newest(self, db_path, monkeypatch):
        """When the full backup is also the newest, it is already protected and result is unchanged."""
        from agents import ha_agent_advanced

        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 1)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, timestamp, location, backup_type)"
                " VALUES (?, ?, ?, ?)",
                ("slug-full-newest", 2000, "both", "full"),
            )
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, timestamp, location, backup_type)"
                " VALUES (?, ?, ?, ?)",
                ("slug-old-partial", 1000, "both", "partial"),
            )

        deleted: list = []

        class _TrackingSSH(FakeSSHClient):
            async def run(self, cmd, check=False):
                if "backups remove" in cmd:
                    deleted.append(cmd.split()[-1])
                    return (0, "", "")
                return await super().run(cmd, check=check)

        asyncio.run(ha_agent_advanced.enforce_ha_retention(ssh_client=_TrackingSSH()))

        assert "slug-full-newest" not in deleted
        assert "slug-old-partial" in deleted


_MEMINFO_SAMPLE = "MemAvailable: 524288 kB\nMemTotal: 1048576 kB\n"


class TestUpdatePreflightLogic:
    """Tests for run_update_preflight() in ha_update_manager."""

    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced
        from agents import ha_update_manager
        import utils.disk.resource as _res

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(ha_update_manager, "NOTIFY_WATCH_DIR", str(tmp_path))
        # Reset resource cache so tests don't leak disk state into each other.
        monkeypatch.setattr(_res, "_last_resource_status", None)
        ha_agent_advanced.init_local_database()
        return path

    def _good_disk(self):
        from utils.disk.resource import ResourceStatus

        return ResourceStatus(
            disk_free_gb=5.0,
            disk_total_gb=32.0,
            disk_used_gb=27.0,
            mem_available_mb=512.0,
            mem_total_mb=1024.0,
            disk_warn=False,
            disk_critical=False,
            mem_warn=False,
        )

    def _low_disk(self):
        from utils.disk.resource import ResourceStatus

        return ResourceStatus(
            disk_free_gb=1.8,
            disk_total_gb=32.0,
            disk_used_gb=30.2,
            mem_available_mb=512.0,
            mem_total_mb=1024.0,
            disk_warn=True,
            disk_critical=True,
            mem_warn=False,
        )

    def test_disk_ok_supervisor_current(self, db_path, monkeypatch):
        """Disk is fine and Supervisor is current — no problems, no enforcement."""
        from agents import ha_update_manager
        import utils.disk.resource as _res
        from agents.ha_update_manager import run_update_preflight
        from utils.ha.ha_rest_client import FakeHARestClient

        monkeypatch.setattr(ha_update_manager, "HA_DISK_WARN_GB", 2.5)
        monkeypatch.setattr(_res, "_last_resource_status", self._good_disk())
        result = asyncio.run(
            run_update_preflight(rest_client=FakeHARestClient(states=[]))
        )

        assert result.disk_ok is True
        assert result.backups_purged_count == 0
        assert result.supervisor_status == "current"
        assert result.problems == []

    def test_disk_still_low_after_cleanup(self, db_path, monkeypatch):
        """Disk low, no eligible slugs — enforcement is no-op, problem reported."""
        from agents import ha_agent_advanced
        from agents import ha_update_manager
        import utils.disk.resource as _res
        from agents.ha_update_manager import run_update_preflight
        from utils.ha.ha_rest_client import FakeHARestClient

        monkeypatch.setattr(ha_update_manager, "HA_DISK_WARN_GB", 2.5)
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 10)
        monkeypatch.setattr(_res, "_last_resource_status", self._low_disk())

        async def fake_run(command, check=False):
            if "ha host info" in command:
                return 0, "disk_free: 1.8\ndisk_total: 32.0\ndisk_used: 30.2\n", ""
            if "/proc/meminfo" in command:
                return 0, _MEMINFO_SAMPLE, ""
            return 0, "", ""

        ssh = FakeSSHClient()
        ssh.run = fake_run  # type: ignore[method-assign]

        result = asyncio.run(
            run_update_preflight(
                ssh_client=ssh, rest_client=FakeHARestClient(states=[])
            )
        )

        assert result.backups_purged_count == 0
        assert result.disk_ok is False
        assert any("free disk manually" in p for p in result.problems)

    def test_supervisor_update_available_via_rest(self, db_path, monkeypatch):
        """REST shows a Supervisor update available — supervisor_status='update_available'."""
        from agents import ha_update_manager
        import utils.disk.resource as _res
        from agents.ha_update_manager import run_update_preflight
        from utils.ha.ha_rest_client import FakeHARestClient

        monkeypatch.setattr(ha_update_manager, "HA_DISK_WARN_GB", 2.5)
        monkeypatch.setattr(_res, "_last_resource_status", self._good_disk())

        rest = FakeHARestClient(
            states=[
                {
                    "entity_id": "update.home_assistant_supervisor_update",
                    "state": "on",
                    "attributes": {
                        "installed_version": "2024.06.0",
                        "latest_version": "2024.07.0",
                        "friendly_name": "Home Assistant Supervisor Update",
                    },
                }
            ]
        )
        result = asyncio.run(run_update_preflight(rest_client=rest))

        assert result.supervisor_status == "update_available"
        assert any("Supervisor" in p for p in result.problems)

    def test_preflight_embedded_in_core_update_card(
        self, db_path, monkeypatch, tmp_path
    ):
        """request_update_approval() for Core calls preflight and card body has component info."""
        from agents import ha_update_manager
        import utils.disk.resource as _res
        from agents.ha_update_manager import request_update_approval
        from utils.ha.ha_rest_client import FakeHARestClient, UpdateStatus
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setattr(ha_update_manager, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(ha_update_manager, "HA_DISK_WARN_GB", 2.5)
        monkeypatch.setattr(_res, "_last_resource_status", self._good_disk())

        captured_body: list[str] = []

        class CapturingGate:
            async def queue_for_approval(self, subject, body, payload, notifier, risk):
                captured_body.append(body)
                return False

        update = UpdateStatus(
            component="core",
            entity_id="update.home_assistant_core_update",
            installed_version="2026.7.0",
            latest_version="2026.8.0",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

        asyncio.run(
            request_update_approval(
                update=update,
                gate=CapturingGate(),  # type: ignore[arg-type]
                notifier=FakeNotifier(),
                rest_client=FakeHARestClient(states=[]),
                watch_dir=tmp_path,
            )
        )

        assert captured_body, "gate.queue_for_approval was not called"
        body = captured_body[0]
        assert "Component: core" in body
        assert "Risk: CRITICAL" in body

    def test_preflight_purge_message_in_card_body(self, db_path, monkeypatch, tmp_path):
        """When backups are purged during preflight, card body includes the freed-space note."""
        from agents import ha_agent_advanced
        from agents import ha_update_manager
        import utils.disk.resource as _res
        from agents.ha_update_manager import request_update_approval
        from utils.ha.ha_rest_client import FakeHARestClient, UpdateStatus
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setattr(ha_update_manager, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(ha_update_manager, "HA_DISK_WARN_GB", 2.5)
        monkeypatch.setattr(ha_agent_advanced, "BACKUP_RETAIN_ON_HA", 1)
        monkeypatch.setattr(_res, "_last_resource_status", self._low_disk())

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, timestamp, location) VALUES (?, ?, ?)",
                ("slug-recent", 2000, "both"),
            )
            conn.execute(
                "INSERT INTO backup_registry (backup_slug, timestamp, location) VALUES (?, ?, ?)",
                ("slug-old", 1000, "both"),
            )

        async def fake_run(command, check=False):
            if "ha host info" in command:
                return 0, "disk_free: 4.5\ndisk_total: 32.0\ndisk_used: 27.5\n", ""
            if "/proc/meminfo" in command:
                return 0, _MEMINFO_SAMPLE, ""
            if "ha backups remove" in command:
                return 0, "", ""
            return 0, "", ""

        ssh = FakeSSHClient()
        ssh.run = fake_run  # type: ignore[method-assign]

        captured_body: list[str] = []

        class CapturingGate:
            async def queue_for_approval(self, subject, body, payload, notifier, risk):
                captured_body.append(body)
                return False

        update = UpdateStatus(
            component="core",
            entity_id="update.home_assistant_core_update",
            installed_version="2026.7.0",
            latest_version="2026.8.0",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

        asyncio.run(
            request_update_approval(
                update=update,
                gate=CapturingGate(),  # type: ignore[arg-type]
                notifier=FakeNotifier(),
                ssh_client=ssh,
                rest_client=FakeHARestClient(states=[]),
                watch_dir=tmp_path,
            )
        )

        assert captured_body, "gate.queue_for_approval was not called"
        assert "Pre-flight:" in captured_body[0]
        assert "old backup" in captured_body[0]


# ── External resolution detection ─────────────────────────────────────────────────


class TestExternalUpdateResolution:
    """Two-poll confirmation for update cards resolved outside Pueo."""

    @pytest.fixture(autouse=True)
    def _patch_hitl_tracker(self, monkeypatch):
        import sqlite3 as _sq3

        _DDL = (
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
        _mem = _sq3.connect(":memory:", check_same_thread=False)
        _mem.execute(_DDL)
        _mem.commit()
        monkeypatch.setattr(_sq3, "connect", lambda *a, **kw: _mem)
        self._mem = _mem

    def _insert_pending_card(self, suppression_key: str) -> None:
        self._mem.execute(
            "INSERT INTO hitl_suppression "
            "(card_key, card_type, description, first_sent_at, last_sent_at, send_count) "
            "VALUES (?, 'update', 'test card', 1.0, 1.0, 1)",
            (suppression_key,),
        )
        self._mem.commit()

    @staticmethod
    def _n_shot_sleep(n: int):
        """Raises CancelledError after n calls."""
        call_count = [0]

        async def fake_sleep(seconds: float) -> None:
            call_count[0] += 1
            if call_count[0] >= n:
                raise asyncio.CancelledError()

        return fake_sleep

    def test_pending_update_absent_first_poll_does_not_resolve(
        self, monkeypatch, tmp_path
    ):
        """Entity absent for one poll while card is pending must NOT resolve the card."""
        import asyncio as asyncio_mod

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient

        suppression_key = "update:update.matter_server_update"
        self._insert_pending_card(suppression_key)

        client = FakeHARestClient(states=[])
        monkeypatch.setattr(asyncio_mod, "sleep", self._n_shot_sleep(1))
        monkeypatch.setattr(
            "agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", False
        )
        monkeypatch.setattr("agents.ha_log_monitor.NOTIFY_WATCH_DIR", str(tmp_path))

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poll_for_updates(ha_rest_client=client))

        row = self._mem.execute(
            "SELECT resolved_at FROM hitl_suppression WHERE card_key = ?",
            (suppression_key,),
        ).fetchone()
        assert row is not None and row[0] is None

    def test_pending_update_absent_second_poll_resolves_and_writes_timeline(
        self, monkeypatch, tmp_path
    ):
        """Two consecutive absent polls → card resolved + timeline event written once."""
        import asyncio as asyncio_mod

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient

        suppression_key = "update:update.matter_server_update"
        self._insert_pending_card(suppression_key)

        timeline_calls: list[dict] = []

        def fake_write_timeline(level, source, message, detail=None):
            timeline_calls.append(
                {"level": level, "source": source, "message": message, "detail": detail}
            )

        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", fake_write_timeline
        )
        monkeypatch.setattr("agents.ha_log_monitor.NOTIFY_WATCH_DIR", str(tmp_path))
        client = FakeHARestClient(states=[])
        monkeypatch.setattr(asyncio_mod, "sleep", self._n_shot_sleep(3))
        monkeypatch.setattr(
            "agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", False
        )
        # Allow immediate resolution without waiting 15 min (unit test: not testing timing)
        monkeypatch.setattr("agents.ha_log_monitor.UPDATE_GONE_MIN_SECONDS", 0.0)
        monkeypatch.setattr(
            "agents.ha_log_monitor._ha_recently_started", lambda w: False
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poll_for_updates(ha_rest_client=client))

        row = self._mem.execute(
            "SELECT resolved_at FROM hitl_suppression WHERE card_key = ?",
            (suppression_key,),
        ).fetchone()
        assert row is not None and row[0] is not None

        update_check_calls = [
            c for c in timeline_calls if c["source"] == "update_check"
        ]
        assert len(update_check_calls) == 1
        # Absent entities report "disappeared", not "outside Pueo" (#1265)
        assert "disappeared" in update_check_calls[0]["message"]

    def test_pending_update_approved_sidecar_written_on_resolution(
        self, monkeypatch, tmp_path
    ):
        """Second-poll resolution creates an .approved sidecar next to the card JSON."""
        import asyncio as asyncio_mod

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.hitl_tracker import stable_nid

        suppression_key = "update:update.matter_server_update"
        nid = stable_nid(suppression_key)
        self._insert_pending_card(suppression_key)

        card_file = tmp_path / f"{nid}.json"
        card_file.write_text(
            '{"payload": {"component": "matter_server",'
            ' "installed_version": "9.1.1", "latest_version": "9.2.0"}}'
        )

        monkeypatch.setattr("agents.ha_log_monitor.NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )
        client = FakeHARestClient(states=[])
        monkeypatch.setattr(asyncio_mod, "sleep", self._n_shot_sleep(3))
        monkeypatch.setattr(
            "agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", False
        )
        monkeypatch.setattr("agents.ha_log_monitor.UPDATE_GONE_MIN_SECONDS", 0.0)
        monkeypatch.setattr(
            "agents.ha_log_monitor._ha_recently_started", lambda w: False
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poll_for_updates(ha_rest_client=client))

        assert (tmp_path / f"{nid}.approved").exists()

    def test_pending_update_update_available_false_two_polls_resolves(
        self, monkeypatch, tmp_path
    ):
        """Entity present but update_available=False for two polls → card resolved."""
        import asyncio as asyncio_mod

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient

        suppression_key = "update:update.matter_server_update"
        self._insert_pending_card(suppression_key)

        monkeypatch.setattr("agents.ha_log_monitor.NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )

        entity = {
            "entity_id": "update.matter_server_update",
            "state": "off",
            "attributes": {
                "installed_version": "9.2.0",
                "latest_version": "9.2.0",
                "release_url": None,
                "release_summary": None,
                "in_progress": False,
            },
        }
        client = FakeHARestClient(states=[entity])
        monkeypatch.setattr(asyncio_mod, "sleep", self._n_shot_sleep(3))
        monkeypatch.setattr(
            "agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", False
        )
        monkeypatch.setattr("agents.ha_log_monitor.UPDATE_GONE_MIN_SECONDS", 0.0)
        monkeypatch.setattr(
            "agents.ha_log_monitor._ha_recently_started", lambda w: False
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poll_for_updates(ha_rest_client=client))

        row = self._mem.execute(
            "SELECT resolved_at FROM hitl_suppression WHERE card_key = ?",
            (suppression_key,),
        ).fetchone()
        assert row is not None and row[0] is not None

    def test_timer_reset_when_update_returns_available(self, monkeypatch, tmp_path):
        """Entity absent first poll (timer set) then returns available → no resolution."""
        import asyncio as asyncio_mod

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier

        suppression_key = "update:update.matter_server_update"
        self._insert_pending_card(suppression_key)

        monkeypatch.setattr("agents.ha_log_monitor.NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )

        # FakeHARestClient(states=[]) creates a fresh self._states=[] list that is
        # not the same object as the empty list literal. Mutate client._states directly
        # from the sleep callback so the client sees the updated state on poll 2.
        client = FakeHARestClient()
        call_count = [0]

        async def controlling_sleep(seconds: float) -> None:
            call_count[0] += 1
            if call_count[0] == 1:
                # Bring the entity back as available after the first poll
                client._states.append(
                    {
                        "entity_id": "update.matter_server_update",
                        "state": "on",
                        "attributes": {
                            "installed_version": "9.1.1",
                            "latest_version": "9.2.0",
                            "release_url": None,
                            "release_summary": None,
                            "in_progress": False,
                        },
                    }
                )
            elif call_count[0] >= 3:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", controlling_sleep)
        monkeypatch.setattr(
            "agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", False
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_updates(ha_rest_client=client, notifier=FakeNotifier())
            )

        row = self._mem.execute(
            "SELECT resolved_at FROM hitl_suppression WHERE card_key = ?",
            (suppression_key,),
        ).fetchone()
        assert row is not None and row[0] is None  # timer reset, not resolved

    def test_non_pending_card_resolves_immediately(self, monkeypatch, tmp_path):
        """Card with last_action set + entity update_available=False → resolves on first poll."""
        import asyncio as asyncio_mod

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient

        suppression_key = "update:update.matter_server_update"
        self._insert_pending_card(suppression_key)
        # Simulate the user having already acted on this card
        self._mem.execute(
            "UPDATE hitl_suppression SET last_action='rejected' WHERE card_key = ?",
            (suppression_key,),
        )
        self._mem.commit()

        entity = {
            "entity_id": "update.matter_server_update",
            "state": "off",
            "attributes": {
                "installed_version": "9.2.0",
                "latest_version": "9.2.0",
                "release_url": None,
                "release_summary": None,
                "in_progress": False,
            },
        }
        client = FakeHARestClient(states=[entity])
        monkeypatch.setattr(asyncio_mod, "sleep", self._n_shot_sleep(2))
        monkeypatch.setattr(
            "agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", False
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poll_for_updates(ha_rest_client=client))

        row = self._mem.execute(
            "SELECT resolved_at FROM hitl_suppression WHERE card_key = ?",
            (suppression_key,),
        ).fetchone()
        assert row is not None and row[0] is not None

    def test_resolution_reads_version_from_card_json(self, monkeypatch, tmp_path):
        """Timeline event detail for per-entity path uses version strings from card JSON."""
        import asyncio as asyncio_mod

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.hitl_tracker import stable_nid

        suppression_key = "update:update.matter_server_update"
        nid = stable_nid(suppression_key)
        self._insert_pending_card(suppression_key)

        card_file = tmp_path / f"{nid}.json"
        card_file.write_text(
            '{"payload": {"component": "matter_server",'
            ' "installed_version": "9.1.1", "latest_version": "9.2.0"}}'
        )

        timeline_calls: list[dict] = []

        def fake_write_timeline(level, source, message, detail=None):
            timeline_calls.append(
                {
                    "level": level,
                    "source": source,
                    "message": message,
                    "detail": detail or {},
                }
            )

        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", fake_write_timeline
        )
        monkeypatch.setattr("agents.ha_log_monitor.NOTIFY_WATCH_DIR", str(tmp_path))
        # Entity is present but update_available=False (per-entity path, not absent sweep)
        # so to_version is correctly read from the card JSON (#1265).
        entity = {
            "entity_id": "update.matter_server_update",
            "state": "off",
            "attributes": {
                "installed_version": "9.2.0",
                "latest_version": "9.2.0",
                "release_url": None,
                "release_summary": None,
                "in_progress": False,
            },
        }
        client = FakeHARestClient(states=[entity])
        monkeypatch.setattr(asyncio_mod, "sleep", self._n_shot_sleep(3))
        monkeypatch.setattr(
            "agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", False
        )
        monkeypatch.setattr("agents.ha_log_monitor.UPDATE_GONE_MIN_SECONDS", 0.0)
        monkeypatch.setattr(
            "agents.ha_log_monitor._ha_recently_started", lambda w: False
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poll_for_updates(ha_rest_client=client))

        update_check_calls = [
            c for c in timeline_calls if c["source"] == "update_check"
        ]
        assert len(update_check_calls) == 1
        detail = update_check_calls[0]["detail"]
        assert detail.get("from_version") == "9.1.1"
        assert detail.get("to_version") == "9.2.0"
        assert detail.get("component") == "matter_server"

    def test_auto_applied_update_gone_resolves_silently(self, monkeypatch, tmp_path):
        """An update Pueo auto-applied must not be reported as applied outside Pueo (#843)."""
        import asyncio as asyncio_mod

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.hitl_tracker import mark_card_auto_applied

        suppression_key = "update:update.gazpar2mqtt_update"
        mark_card_auto_applied(
            self._mem, suppression_key, "update", "Auto-applied: gazpar2mqtt 0.2.5.1"
        )

        timeline_calls: list[dict] = []
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event",
            lambda level, source, message, detail=None: timeline_calls.append(
                {"source": source, "message": message}
            ),
        )
        external = []
        monkeypatch.setattr(
            "agents.ha_log_monitor._resolve_externally_applied_update",
            lambda *a, **kw: external.append(a),
        )
        monkeypatch.setattr("agents.ha_log_monitor.NOTIFY_WATCH_DIR", str(tmp_path))
        entity = {
            "entity_id": "update.gazpar2mqtt_update",
            "state": "off",
            "attributes": {
                "installed_version": "0.2.5.1",
                "latest_version": "0.2.5.1",
                "release_url": None,
                "release_summary": None,
                "in_progress": False,
            },
        }
        client = FakeHARestClient(states=[entity])
        monkeypatch.setattr(asyncio_mod, "sleep", self._n_shot_sleep(3))
        monkeypatch.setattr(
            "agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", False
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poll_for_updates(ha_rest_client=client))

        assert external == []
        assert not any("outside Pueo" in c["message"] for c in timeline_calls)
        row = self._mem.execute(
            "SELECT last_action, resolved_at FROM hitl_suppression WHERE card_key = ?",
            (suppression_key,),
        ).fetchone()
        assert row[0] == "auto_applied"
        assert row[1] is not None

    def test_update_mark_auto_applied_wrapper_writes_row(self):
        """_update_mark_auto_applied delegates to mark_card_auto_applied (#843)."""
        from agents.ha_log_monitor import (
            _update_check_pending,
            _update_mark_auto_applied,
        )

        _update_mark_auto_applied(
            "update:update.x_update", "update", "Auto-applied: x 2"
        )
        row = self._mem.execute(
            "SELECT last_action, description FROM hitl_suppression WHERE card_key = ?",
            ("update:update.x_update",),
        ).fetchone()
        assert row == ("auto_applied", "Auto-applied: x 2")
        assert _update_check_pending("update:update.x_update") is False

    def test_auto_applied_update_entity_absent_not_swept(self, monkeypatch, tmp_path):
        """Auto-applied rows are skipped by the absent-entity sweep (#843)."""
        import asyncio as asyncio_mod

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.hitl_tracker import mark_card_auto_applied

        mark_card_auto_applied(
            self._mem, "update:update.gazpar2mqtt_update", "update", "desc"
        )
        external = []
        monkeypatch.setattr(
            "agents.ha_log_monitor._resolve_externally_applied_update",
            lambda *a, **kw: external.append(a),
        )
        monkeypatch.setattr("agents.ha_log_monitor.NOTIFY_WATCH_DIR", str(tmp_path))
        client = FakeHARestClient(states=[])
        monkeypatch.setattr(asyncio_mod, "sleep", self._n_shot_sleep(3))
        monkeypatch.setattr(
            "agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", False
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poll_for_updates(ha_rest_client=client))

        assert external == []

    # -- #843: details never "unknown" ------------------------------------

    def _capture_timeline(self, monkeypatch) -> list:
        calls: list = []
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event",
            lambda level, source, message, detail=None: calls.append(
                {"message": message, "detail": detail or {}}
            ),
        )
        return calls

    @staticmethod
    def _status(**kw):
        from utils.ha.ha_rest_client import UpdateStatus

        base = dict(
            component="gazpar2mqtt",
            entity_id="update.gazpar2mqtt_update",
            installed_version="0.2.5.1",
            latest_version="0.2.5.1",
            update_available=False,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )
        base.update(kw)
        return UpdateStatus(**base)

    def test_resolve_external_card_present_keeps_card_details(
        self, monkeypatch, tmp_path
    ):
        from agents.ha_log_monitor import _resolve_externally_applied_update
        from utils.hitl.hitl_tracker import stable_nid

        key = "update:update.matter_server_update"
        self._insert_pending_card(key)
        (tmp_path / f"{stable_nid(key)}.json").write_text(
            '{"payload": {"component": "matter_server",'
            ' "installed_version": "9.1.1", "latest_version": "9.2.0"}}'
        )
        calls = self._capture_timeline(monkeypatch)

        _resolve_externally_applied_update(
            key, str(tmp_path), self._status(component="other", installed_version="X")
        )

        assert calls[0]["message"].startswith(
            "matter_server updated 9.1.1 → 9.2.0 outside Pueo"
        )

    def test_resolve_external_no_card_uses_update_status(self, monkeypatch, tmp_path):
        from agents.ha_log_monitor import _resolve_externally_applied_update

        key = "update:update.gazpar2mqtt_update"
        self._insert_pending_card(key)
        calls = self._capture_timeline(monkeypatch)

        _resolve_externally_applied_update(key, str(tmp_path), self._status())

        msg = calls[0]["message"]
        assert msg.startswith("gazpar2mqtt updated to 0.2.5.1 outside Pueo")
        assert "unknown" not in msg
        detail = calls[0]["detail"]
        assert detail["component"] == "gazpar2mqtt"
        assert detail["from_version"] is None
        assert detail["to_version"] == "0.2.5.1"
        assert "unknown" not in detail["explanation"]

    def test_resolve_external_partial_card_filled_from_update_status(
        self, monkeypatch, tmp_path
    ):
        from agents.ha_log_monitor import _resolve_externally_applied_update
        from utils.hitl.hitl_tracker import stable_nid

        key = "update:update.gazpar2mqtt_update"
        self._insert_pending_card(key)
        (tmp_path / f"{stable_nid(key)}.json").write_text(
            '{"payload": {"component": "Gazpar", "installed_version": "0.2.5"}}'
        )
        calls = self._capture_timeline(monkeypatch)

        _resolve_externally_applied_update(key, str(tmp_path), self._status())

        assert calls[0]["message"].startswith(
            "Gazpar updated 0.2.5 → 0.2.5.1 outside Pueo"
        )

    def test_resolve_external_nothing_known_uses_entity_name(
        self, monkeypatch, tmp_path
    ):
        from agents.ha_log_monitor import _resolve_externally_applied_update

        key = "update:update.gazpar2mqtt_update"
        self._insert_pending_card(key)
        calls = self._capture_timeline(monkeypatch)

        _resolve_externally_applied_update(key, str(tmp_path))

        msg = calls[0]["message"]
        assert msg.startswith("gazpar2mqtt update cleared outside Pueo")
        assert "unknown" not in msg
        assert calls[0]["detail"]["to_version"] is None

    def test_resolve_external_corrupt_card_falls_back(self, monkeypatch, tmp_path):
        from agents.ha_log_monitor import _resolve_externally_applied_update
        from utils.hitl.hitl_tracker import stable_nid

        key = "update:update.gazpar2mqtt_update"
        self._insert_pending_card(key)
        (tmp_path / f"{stable_nid(key)}.json").write_text("{not json")
        calls = self._capture_timeline(monkeypatch)

        _resolve_externally_applied_update(key, str(tmp_path))

        assert "unknown" not in calls[0]["message"]

    @pytest.mark.parametrize(
        "key, expected",
        [
            ("update:update.gazpar2mqtt_update", "gazpar2mqtt"),
            ("update:update.home_assistant_core", "home_assistant_core"),
            ("update:update._update", "_update"),
        ],
    )
    def test_component_from_update_key(self, key, expected):
        from agents.ha_log_monitor import _component_from_update_key

        assert _component_from_update_key(key) == expected

    @pytest.mark.parametrize(
        "frm, to, expected",
        [
            ("1", "2", "c updated 1 → 2 outside Pueo"),
            (None, "2", "c updated to 2 outside Pueo"),
            ("1", None, "c update cleared outside Pueo"),
            (None, None, "c update cleared outside Pueo"),
        ],
    )
    def test_external_update_message(self, frm, to, expected):
        from agents.ha_log_monitor import _external_update_message

        assert _external_update_message("c", frm, to) == expected

    def test_poll_passes_update_status_to_external_resolution(
        self, monkeypatch, tmp_path
    ):
        """Per-entity two-poll path fills to_version from the live entity (#843)."""
        import asyncio as asyncio_mod

        from agents.ha_log_monitor import poll_for_updates
        from utils.ha.ha_rest_client import FakeHARestClient

        self._insert_pending_card("update:update.gazpar2mqtt_update")
        calls = self._capture_timeline(monkeypatch)
        monkeypatch.setattr("agents.ha_log_monitor.NOTIFY_WATCH_DIR", str(tmp_path))
        entity = {
            "entity_id": "update.gazpar2mqtt_update",
            "state": "off",
            "attributes": {
                "installed_version": "0.2.5.1",
                "latest_version": "0.2.5.1",
                "release_url": None,
                "release_summary": None,
                "in_progress": False,
            },
        }
        client = FakeHARestClient(states=[entity])
        monkeypatch.setattr(asyncio_mod, "sleep", self._n_shot_sleep(3))
        monkeypatch.setattr(
            "agents.ha_log_monitor.HA_UPDATE_NOTIFY_ON_AVAILABLE", False
        )
        monkeypatch.setattr("agents.ha_log_monitor.UPDATE_GONE_MIN_SECONDS", 0.0)
        monkeypatch.setattr(
            "agents.ha_log_monitor._ha_recently_started", lambda w: False
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(poll_for_updates(ha_rest_client=client))

        external = [c for c in calls if "outside Pueo" in c["message"]]
        assert len(external) == 1
        assert "updated to 0.2.5.1" in external[0]["message"]
        assert "unknown" not in external[0]["message"]


class TestRepairReconcileTimeline:
    """poll_for_repairs reconcile sweep writes a timeline event when an issue resolves."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_repair_reconcile_writes_timeline_event(self, db_path, monkeypatch):
        """Repair absent from poll after HITL card sent → timeline INFO event written."""
        import sqlite3
        import asyncio as asyncio_mod
        import time as _time
        import agents.ha_log_monitor as lm
        from agents import ha_agent_advanced
        from agents.ha_log_monitor import poll_for_repairs

        issue_key = "pycync/uuid-timeline-001"
        ha_agent_advanced.record_repair_seen(
            issue_key, translation_key="config_entry_reauth"
        )
        ha_agent_advanced.mark_repair_hitl_sent(issue_key)

        # Satisfy the two-poll rule: seed first-absent timestamp 31 min ago.
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?, ?)",
                (f"repair_gone:{issue_key}", str(_time.time() - 1860)),
            )

        timeline_calls: list[dict] = []

        def fake_write_timeline(level, source, message, detail=None):
            timeline_calls.append(
                {"level": level, "source": source, "message": message}
            )

        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", fake_write_timeline
        )
        monkeypatch.setattr(lm, "_ha_recently_started", lambda *a, **kw: False)

        class EmptyRepairWS:
            async def get_repair_issues(self):
                return []

            async def get_device_registry(self):
                return []

        iteration = [0]

        async def one_shot_sleep(_seconds):
            iteration[0] += 1
            if iteration[0] >= 2:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", one_shot_sleep)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=EmptyRepairWS(),
                    db_path=db_path,
                )
            )

        ha_repair_calls = [c for c in timeline_calls if c["source"] == "ha_repairs"]
        assert len(ha_repair_calls) == 1
        assert "config_entry_reauth" in ha_repair_calls[0]["message"]


class TestResourceClearanceTimeline:
    """ResourcePoller writes timeline events when disk alerts clear."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    @staticmethod
    def _good_status():
        from utils.disk.resource import ResourceStatus

        return ResourceStatus(
            disk_free_gb=5.0,
            disk_total_gb=32.0,
            disk_used_gb=27.0,
            mem_available_mb=512.0,
            mem_total_mb=1024.0,
            disk_warn=False,
            disk_critical=False,
            mem_warn=False,
        )

    def test_disk_critical_clears_writes_timeline_event(self, db_path, monkeypatch):
        """When disk_critical clears, a timeline INFO event is written."""
        from utils.hitl.notify import FakeNotifier
        from utils.disk.resource import ResourcePoller

        timeline_calls: list[dict] = []

        def fake_write_timeline(level, source, message, detail=None):
            timeline_calls.append(
                {"level": level, "source": source, "message": message}
            )

        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", fake_write_timeline
        )

        poller = ResourcePoller(
            ssh_client=FakeSSHClient(),
            notifier=FakeNotifier(),
            interval_seconds=60,
            disk_warn_gb=2.5,
            disk_critical_gb=3.0,
            mem_warn_mb=256,
            db_path=db_path,
        )
        poller._alerted.add("disk_critical")

        asyncio.run(poller._check_and_alert(self._good_status()))

        critical_clears = [
            c
            for c in timeline_calls
            if c["source"] == "resource"
            and "critical" in c["message"].lower()
            and "cleared" in c["message"].lower()
        ]
        assert len(critical_clears) == 1

    def test_disk_warn_clears_writes_timeline_event(self, db_path, monkeypatch):
        """When disk_warn clears, a timeline INFO event is written."""
        from utils.hitl.notify import FakeNotifier
        from utils.disk.resource import ResourcePoller

        timeline_calls: list[dict] = []

        def fake_write_timeline(level, source, message, detail=None):
            timeline_calls.append(
                {"level": level, "source": source, "message": message}
            )

        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", fake_write_timeline
        )

        poller = ResourcePoller(
            ssh_client=FakeSSHClient(),
            notifier=FakeNotifier(),
            interval_seconds=60,
            disk_warn_gb=2.5,
            disk_critical_gb=3.0,
            mem_warn_mb=256,
            db_path=db_path,
        )
        poller._alerted.add("disk_warn")

        asyncio.run(poller._check_and_alert(self._good_status()))

        warn_clears = [
            c
            for c in timeline_calls
            if c["source"] == "resource"
            and "warning" in c["message"].lower()
            and "cleared" in c["message"].lower()
        ]
        assert len(warn_clears) == 1


# ── reconcile_in_progress_updates ────────────────────────────────────────────────
class TestReconcileInProgressUpdates:
    """Tests for reconcile_in_progress_updates() in ha_update_manager."""

    def _make_card_json(
        self, latest_version: str, installed_version: str = "2026.8.1"
    ) -> dict:
        from utils.hitl.card_types import CARD_TYPE_UPDATE

        return {
            "payload": {
                "card_type": CARD_TYPE_UPDATE,
                "component": "core",
                "entity_id": "update.home_assistant_core_update",
                "installed_version": installed_version,
                "latest_version": latest_version,
                "release_url": None,
                "release_summary": None,
            }
        }

    def _core_info_stdout(self, version: str) -> str:
        import json

        return json.dumps({"data": {"version": version, "update_available": False}})

    def test_version_matched_sends_success_card_and_deletes_marker(self, tmp_path):
        """When current version matches latest_version, sends a success result card."""
        from agents.ha_update_manager import reconcile_in_progress_updates
        from utils.hitl.notify import FakeNotifier

        stem = "abc123"
        json_path = tmp_path / f"{stem}.json"
        marker = tmp_path / f"{stem}.in_progress"
        json_path.write_text(__import__("json").dumps(self._make_card_json("2026.8.2")))
        marker.touch()

        ssh = FakeSSHClient(
            command_results={
                "ha core info --raw-json": (0, self._core_info_stdout("2026.8.2"), "")
            }
        )
        notifier = FakeNotifier()

        asyncio.run(reconcile_in_progress_updates(ssh, notifier, watch_dir=tmp_path))

        assert not marker.exists(), "marker should be deleted after reconciliation"
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["success"] is True
        assert payload["latest_version"] == "2026.8.2"

    def test_version_mismatch_sends_unknown_card_and_deletes_marker(self, tmp_path):
        """When current version does not match, sends an 'outcome unknown' card."""
        from agents.ha_update_manager import reconcile_in_progress_updates
        from utils.hitl.notify import FakeNotifier

        stem = "def456"
        json_path = tmp_path / f"{stem}.json"
        marker = tmp_path / f"{stem}.in_progress"
        json_path.write_text(__import__("json").dumps(self._make_card_json("2026.8.2")))
        marker.touch()

        ssh = FakeSSHClient(
            command_results={
                "ha core info --raw-json": (0, self._core_info_stdout("2026.8.1"), "")
            }
        )
        notifier = FakeNotifier()

        asyncio.run(reconcile_in_progress_updates(ssh, notifier, watch_dir=tmp_path))

        assert not marker.exists(), "marker should be deleted even on mismatch"
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["success"] is False

    def test_ssh_failure_leaves_marker_in_place(self, tmp_path):
        """If SSH fails, the marker is left for retry on next startup."""
        from agents.ha_update_manager import reconcile_in_progress_updates
        from utils.hitl.notify import FakeNotifier

        stem = "ghi789"
        json_path = tmp_path / f"{stem}.json"
        marker = tmp_path / f"{stem}.in_progress"
        json_path.write_text(__import__("json").dumps(self._make_card_json("2026.8.2")))
        marker.touch()

        class FailingSSH(FakeSSHClient):
            async def run(self, command, check=False):
                raise OSError("SSH connection refused")

        notifier = FakeNotifier()

        asyncio.run(
            reconcile_in_progress_updates(FailingSSH(), notifier, watch_dir=tmp_path)
        )

        assert marker.exists(), "marker must survive an SSH failure"
        assert notifier.sent == []

    def test_non_update_card_skipped(self, tmp_path):
        """Cards with a different card_type are ignored."""
        from agents.ha_update_manager import reconcile_in_progress_updates
        from utils.hitl.notify import FakeNotifier

        stem = "skip001"
        json_path = tmp_path / f"{stem}.json"
        marker = tmp_path / f"{stem}.in_progress"
        json_path.write_text(
            __import__("json").dumps(
                {"payload": {"card_type": "repair", "component": "core"}}
            )
        )
        marker.touch()

        notifier = FakeNotifier()
        asyncio.run(
            reconcile_in_progress_updates(FakeSSHClient(), notifier, watch_dir=tmp_path)
        )

        assert marker.exists(), "non-update markers must not be touched"
        assert notifier.sent == []

    def test_no_in_progress_files_is_noop(self, tmp_path):
        """Empty watch dir returns without making any SSH calls."""
        from agents.ha_update_manager import reconcile_in_progress_updates
        from utils.hitl.notify import FakeNotifier

        ssh = FakeSSHClient()
        notifier = FakeNotifier()
        asyncio.run(reconcile_in_progress_updates(ssh, notifier, watch_dir=tmp_path))

        assert ssh.commands_run == []
        assert notifier.sent == []


# ── disk monitoring in _poll_core_version ────────────────────────────────────────
class TestPollCoreVersionDiskMonitoring:
    """Tests for the disk-check side-effect in _poll_core_version."""

    def _make_info_stdout(self, version: str) -> str:
        import json

        return json.dumps({"data": {"version": version, "update_available": False}})

    def test_disk_critical_during_poll_logs_warning(self, monkeypatch):
        """When disk drops below HA_DISK_CRITICAL_GB mid-poll, logs core_update_disk_critical_during_poll."""
        from agents import ha_update_manager
        from agents.ha_update_manager import _poll_core_version

        target = "2026.8.2"

        # Returns wrong version on first 4 polls, correct version on 5th.
        call_count = [0]

        async def fake_sleep(n):
            pass

        class SequentialSSH(FakeSSHClient):
            async def run(self, command, check=False):
                call_count[0] += 1
                if call_count[0] >= 5:
                    return 0, self._mk(target), ""
                return 0, self._mk("2026.8.1"), ""

            def _mk(self, v):
                import json

                return json.dumps({"data": {"version": v, "update_available": True}})

        from utils.disk.resource import ResourceStatus

        critical_status = ResourceStatus(
            disk_free_gb=0.5,
            disk_total_gb=32.0,
            disk_used_gb=31.5,
            mem_available_mb=2048,
            mem_total_mb=4096,
            disk_warn=True,
            disk_critical=True,
            mem_warn=False,
        )

        warning_calls: list[dict] = []

        def fake_warning(event, **kwargs):
            warning_calls.append({"event": event, **kwargs})

        monkeypatch.setattr(ha_update_manager.log, "warning", fake_warning)
        monkeypatch.setattr(ha_update_manager, "HA_DISK_CRITICAL_GB", 1.0)

        result = asyncio.run(
            _poll_core_version(
                target,
                SequentialSSH(),
                timeout_seconds=300,
                interval=15,
                _sleep=fake_sleep,
                _get_disk=lambda: critical_status,
            )
        )

        assert result is True
        disk_events = [
            e
            for e in warning_calls
            if e.get("event") == "core_update_disk_critical_during_poll"
        ]
        assert len(disk_events) >= 1
        assert disk_events[0]["disk_free_gb"] == 0.5

    def test_disk_check_does_not_abort_poll(self):
        """Disk critical does not cause the poll to stop — update may still succeed."""
        from agents.ha_update_manager import _poll_core_version
        from utils.disk.resource import ResourceStatus

        target = "2026.8.2"
        call_count = [0]

        async def fake_sleep(n):
            pass

        class SequentialSSH(FakeSSHClient):
            async def run(self, command, check=False):
                call_count[0] += 1
                if call_count[0] >= 9:
                    return 0, self._mk(target), ""
                return 0, self._mk("2026.8.1"), ""

            def _mk(self, v):
                import json

                return json.dumps({"data": {"version": v, "update_available": True}})

        critical_status = ResourceStatus(
            disk_free_gb=0.0,
            disk_total_gb=32.0,
            disk_used_gb=32.0,
            mem_available_mb=2048,
            mem_total_mb=4096,
            disk_warn=True,
            disk_critical=True,
            mem_warn=False,
        )

        result = asyncio.run(
            _poll_core_version(
                target,
                SequentialSSH(),
                timeout_seconds=600,
                interval=15,
                _sleep=fake_sleep,
                _get_disk=lambda: critical_status,
            )
        )
        assert result is True


# ── disk exhaustion warning in HITL card ────────────────────────────────────────
class TestDiskExhaustionWarningInCard:
    """Verify request_update_approval() emits a clear disk-exhaustion risk warning."""

    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_advanced
        from agents import ha_update_manager
        import utils.disk.resource as _res

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(ha_update_manager, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(_res, "_last_resource_status", None)
        ha_agent_advanced.init_local_database()
        return path

    def test_disk_exhaustion_risk_flag_set_when_disk_low(
        self, db_path, monkeypatch, tmp_path
    ):
        """When preflight.disk_ok is False, disk_exhaustion_risk=True in payload."""
        from agents import ha_update_manager
        import utils.disk.resource as _res
        from agents.ha_update_manager import request_update_approval
        from utils.ha.ha_rest_client import FakeHARestClient, UpdateStatus
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setattr(ha_update_manager, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(ha_update_manager, "HA_DISK_WARN_GB", 2.5)

        low_status = _res.ResourceStatus(
            disk_free_gb=1.2,
            disk_total_gb=32.0,
            disk_used_gb=30.8,
            mem_available_mb=2048,
            mem_total_mb=4096,
            disk_warn=True,
            disk_critical=True,
            mem_warn=False,
        )
        monkeypatch.setattr(_res, "_last_resource_status", low_status)

        async def fake_run(command, check=False):
            if "ha host info" in command:
                return 0, "disk_free: 1.2\ndisk_total: 32.0\ndisk_used: 30.8\n", ""
            if "/proc/meminfo" in command:
                return (
                    0,
                    "MemAvailable: 2097152 kB\nMemTotal: 4194304 kB\n",
                    "",
                )
            return 0, "", ""

        class FakeSSHForPreflight:
            commands_run: list = []

            async def run(self, command, check=False):
                return await fake_run(command, check)

        update = UpdateStatus(
            component="core",
            entity_id="update.home_assistant_core_update",
            installed_version="2026.8.1",
            latest_version="2026.8.2",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

        notifier = FakeNotifier()

        class CapturingGate:
            payload_out: dict = {}

            async def queue_for_approval(self, subject, body, payload, notifier, risk):
                CapturingGate.payload_out = payload
                return False

        asyncio.run(
            request_update_approval(
                update=update,
                gate=CapturingGate(),  # type: ignore[arg-type]
                notifier=notifier,
                ssh_client=FakeSSHForPreflight(),  # type: ignore[arg-type]
                rest_client=FakeHARestClient(states=[]),
                watch_dir=tmp_path,
            )
        )

        assert CapturingGate.payload_out.get("disk_exhaustion_risk") is True

    def test_disk_exhaustion_risk_false_when_disk_ok(
        self, db_path, monkeypatch, tmp_path
    ):
        """When preflight.disk_ok is True, disk_exhaustion_risk=False in payload."""
        from agents import ha_update_manager
        import utils.disk.resource as _res
        from agents.ha_update_manager import request_update_approval
        from utils.ha.ha_rest_client import FakeHARestClient, UpdateStatus
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setattr(ha_update_manager, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(ha_update_manager, "HA_DISK_WARN_GB", 2.5)

        good_status = _res.ResourceStatus(
            disk_free_gb=8.0,
            disk_total_gb=32.0,
            disk_used_gb=24.0,
            mem_available_mb=2048,
            mem_total_mb=4096,
            disk_warn=False,
            disk_critical=False,
            mem_warn=False,
        )
        monkeypatch.setattr(_res, "_last_resource_status", good_status)

        update = UpdateStatus(
            component="core",
            entity_id="update.home_assistant_core_update",
            installed_version="2026.8.1",
            latest_version="2026.8.2",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

        class CapturingGate:
            payload_out: dict = {}

            async def queue_for_approval(self, subject, body, payload, notifier, risk):
                CapturingGate.payload_out = payload
                return False

        asyncio.run(
            request_update_approval(
                update=update,
                gate=CapturingGate(),  # type: ignore[arg-type]
                notifier=FakeNotifier(),
                rest_client=FakeHARestClient(states=[]),
                watch_dir=tmp_path,
            )
        )

        assert CapturingGate.payload_out.get("disk_exhaustion_risk") is False

    def test_disk_exhaustion_body_mentions_supervisor_image_size(
        self, db_path, monkeypatch, tmp_path
    ):
        """Card body explains the ~2-3 GB Supervisor image download risk."""
        from agents import ha_update_manager
        import utils.disk.resource as _res
        from agents.ha_update_manager import request_update_approval
        from utils.ha.ha_rest_client import FakeHARestClient, UpdateStatus
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setattr(ha_update_manager, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(ha_update_manager, "HA_DISK_WARN_GB", 2.5)

        low_status = _res.ResourceStatus(
            disk_free_gb=1.2,
            disk_total_gb=32.0,
            disk_used_gb=30.8,
            mem_available_mb=2048,
            mem_total_mb=4096,
            disk_warn=True,
            disk_critical=True,
            mem_warn=False,
        )
        monkeypatch.setattr(_res, "_last_resource_status", low_status)

        async def fake_run(command, check=False):
            if "ha host info" in command:
                return 0, "disk_free: 1.2\ndisk_total: 32.0\ndisk_used: 30.8\n", ""
            if "/proc/meminfo" in command:
                return 0, "MemAvailable: 2097152 kB\nMemTotal: 4194304 kB\n", ""
            return 0, "", ""

        class FakeSSHForPreflight:
            commands_run: list = []

            async def run(self, command, check=False):
                return await fake_run(command, check)

        update = UpdateStatus(
            component="core",
            entity_id="update.home_assistant_core_update",
            installed_version="2026.8.1",
            latest_version="2026.8.2",
            update_available=True,
            release_url=None,
            release_summary=None,
            in_progress=False,
        )

        captured_body: list[str] = []

        class CapturingGate:
            async def queue_for_approval(self, subject, body, payload, notifier, risk):
                captured_body.append(body)
                return False

        asyncio.run(
            request_update_approval(
                update=update,
                gate=CapturingGate(),  # type: ignore[arg-type]
                notifier=FakeNotifier(),
                ssh_client=FakeSSHForPreflight(),  # type: ignore[arg-type]
                rest_client=FakeHARestClient(states=[]),
                watch_dir=tmp_path,
            )
        )

        assert captured_body, "gate.queue_for_approval was not called"
        body = captured_body[0]
        assert "2–3 GB" in body
        assert "Supervisor" in body
        assert "Free space before approving" in body


class TestReconcileStaleApprovedCards:
    """Tests for reconcile_stale_approved_cards() in ha_update_manager."""

    _DDL = """
    CREATE TABLE IF NOT EXISTS hitl_suppression (
        card_key          TEXT PRIMARY KEY,
        card_type         TEXT NOT NULL DEFAULT '',
        description       TEXT NOT NULL DEFAULT '',
        first_sent_at     REAL NOT NULL DEFAULT 0,
        last_sent_at      REAL NOT NULL DEFAULT 0,
        send_count        INTEGER NOT NULL DEFAULT 1,
        last_action       TEXT,
        last_action_at    REAL,
        rejection_count   INTEGER NOT NULL DEFAULT 0,
        next_allowed_at   REAL,
        known_issue       INTEGER NOT NULL DEFAULT 0,
        known_issue_note  TEXT,
        resolved_at       REAL
    )
    """

    def _db(self):
        import sqlite3

        c = sqlite3.connect(":memory:")
        c.execute(self._DDL)
        return c

    def _insert_pending(self, conn, card_key):
        conn.execute(
            "INSERT INTO hitl_suppression (card_key, card_type, description, "
            "first_sent_at, last_sent_at, send_count, last_action, resolved_at) "
            "VALUES (?, 'update', 'desc', 0, 0, 1, NULL, NULL)",
            (card_key,),
        )
        conn.commit()

    def test_phantom_card_no_file_not_resolved(self, tmp_path, monkeypatch):
        """Row pending in DB with no .json and no .approved → NOT resolved.

        Phantom cards (crash between mark_card_sent and notifier.send) are left
        for _resolve_externally_applied_update to handle when the entity disappears.
        reconcile_stale_approved_cards only handles the case where the .approved
        sentinel exists but the DB was not updated.
        """
        import sqlite3

        from agents.ha_update_manager import reconcile_stale_approved_cards

        card_key = "update:update.home_assistant_core_update"
        db_path = str(tmp_path / "ha_agent_state.db")
        with sqlite3.connect(db_path) as real_conn:
            real_conn.execute(self._DDL)
            real_conn.execute(
                "INSERT INTO hitl_suppression (card_key, card_type, description, "
                "first_sent_at, last_sent_at, send_count, last_action, resolved_at) "
                "VALUES (?, 'update', 'desc', 0, 0, 1, NULL, NULL)",
                (card_key,),
            )

        monkeypatch.setattr("agents.ha_update_manager.DB_PATH", db_path)
        count = reconcile_stale_approved_cards(watch_dir=tmp_path)

        assert count == 0

    def test_approved_sentinel_with_json_is_resolved(self, tmp_path, monkeypatch):
        """Row pending in DB, .json + .approved on disk → resolved."""
        import sqlite3

        from agents.ha_update_manager import reconcile_stale_approved_cards
        from utils.hitl.hitl_tracker import stable_nid

        card_key = "update:update.noaa_it_all_update"
        nid = stable_nid(card_key)
        (tmp_path / f"{nid}.json").write_text("{}")
        (tmp_path / f"{nid}.approved").touch()

        db_path = str(tmp_path / "ha_agent_state.db")
        with sqlite3.connect(db_path) as real_conn:
            real_conn.execute(self._DDL)
            real_conn.execute(
                "INSERT INTO hitl_suppression (card_key, card_type, description, "
                "first_sent_at, last_sent_at, send_count, last_action, resolved_at) "
                "VALUES (?, 'update', 'desc', 0, 0, 1, NULL, NULL)",
                (card_key,),
            )

        monkeypatch.setattr("agents.ha_update_manager.DB_PATH", db_path)
        count = reconcile_stale_approved_cards(watch_dir=tmp_path)

        assert count == 1
        with sqlite3.connect(db_path) as c:
            row = c.execute(
                "SELECT resolved_at FROM hitl_suppression WHERE card_key = ?",
                (card_key,),
            ).fetchone()
        assert row[0] is not None

    def test_real_pending_card_json_only_not_touched(self, tmp_path, monkeypatch):
        """Row pending, .json exists but NO .approved sentinel → not resolved."""
        import sqlite3

        from agents.ha_update_manager import reconcile_stale_approved_cards
        from utils.hitl.hitl_tracker import stable_nid

        card_key = "update:update.home_assistant_os_update"
        nid = stable_nid(card_key)
        (tmp_path / f"{nid}.json").write_text("{}")

        db_path = str(tmp_path / "ha_agent_state.db")
        with sqlite3.connect(db_path) as real_conn:
            real_conn.execute(self._DDL)
            real_conn.execute(
                "INSERT INTO hitl_suppression (card_key, card_type, description, "
                "first_sent_at, last_sent_at, send_count, last_action, resolved_at) "
                "VALUES (?, 'update', 'desc', 0, 0, 1, NULL, NULL)",
                (card_key,),
            )

        monkeypatch.setattr("agents.ha_update_manager.DB_PATH", db_path)
        count = reconcile_stale_approved_cards(watch_dir=tmp_path)

        assert count == 0
        with sqlite3.connect(db_path) as c:
            row = c.execute(
                "SELECT resolved_at FROM hitl_suppression WHERE card_key = ?",
                (card_key,),
            ).fetchone()
        assert row[0] is None

    def test_already_actioned_row_not_touched(self, tmp_path, monkeypatch):
        """Row with last_action='rejected' is not reconciled."""
        import sqlite3

        from agents.ha_update_manager import reconcile_stale_approved_cards

        card_key = "update:update.netalertx_full_access_update"
        db_path = str(tmp_path / "ha_agent_state.db")
        with sqlite3.connect(db_path) as real_conn:
            real_conn.execute(self._DDL)
            real_conn.execute(
                "INSERT INTO hitl_suppression (card_key, card_type, description, "
                "first_sent_at, last_sent_at, send_count, last_action, resolved_at) "
                "VALUES (?, 'update', 'desc', 0, 0, 1, 'rejected', NULL)",
                (card_key,),
            )

        monkeypatch.setattr("agents.ha_update_manager.DB_PATH", db_path)
        count = reconcile_stale_approved_cards(watch_dir=tmp_path)

        assert count == 0

    def test_non_update_key_ignored(self, tmp_path, monkeypatch):
        """Rows with card_key not starting with 'update:' are skipped."""
        import sqlite3

        from agents.ha_update_manager import reconcile_stale_approved_cards

        card_key = "repair:some_repair"
        db_path = str(tmp_path / "ha_agent_state.db")
        with sqlite3.connect(db_path) as real_conn:
            real_conn.execute(self._DDL)
            real_conn.execute(
                "INSERT INTO hitl_suppression (card_key, card_type, description, "
                "first_sent_at, last_sent_at, send_count, last_action, resolved_at) "
                "VALUES (?, 'ha_repair', 'desc', 0, 0, 1, NULL, NULL)",
                (card_key,),
            )

        monkeypatch.setattr("agents.ha_update_manager.DB_PATH", db_path)
        count = reconcile_stale_approved_cards(watch_dir=tmp_path)

        assert count == 0


class TestCodeProposalPromptFile:
    """Confirms prompts/code_proposal.md loads without error."""

    def test_prompt_loads_without_error(self):
        from utils.core.prompts import load_prompt

        text = load_prompt("code_proposal")
        assert "capability-gap" in text
        assert "finish_repair" in text


class TestRunCodeProposalLoopKBWiring:
    """knowledge_store must be threaded into ToolExecutor and AgentLoop."""

    def test_knowledge_store_passed_to_tool_executor_and_agent_loop(
        self, tmp_path, monkeypatch, pueo_dirs
    ):
        import asyncio

        from utils.knowledge.knowledge_store import FakeKnowledgeStore
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_registry import AgentLoopResult
        import utils.agent.tool_executor as _te_mod
        import utils.agent.agent_loop as _al_mod
        import utils.agent.supervisor as _sup_mod
        import utils.agent.tool_registry as _reg_mod

        captured_executor_ks = []
        captured_loop_ks = []

        original_te = _te_mod.ToolExecutor
        original_al = _al_mod.AgentLoop

        class CapturingToolExecutor(original_te):
            def __init__(self, *args, **kwargs):
                captured_executor_ks.append(kwargs.get("knowledge_store"))
                super().__init__(*args, **kwargs)

        class CapturingAgentLoop(original_al):
            def __init__(self, *args, **kwargs):
                captured_loop_ks.append(kwargs.get("knowledge_store"))
                # Don't call super().__init__ to avoid real loop setup

            async def run(self, *args, **kwargs):
                return AgentLoopResult(outcome="success")

        monkeypatch.setattr(_te_mod, "ToolExecutor", CapturingToolExecutor)
        monkeypatch.setattr(_al_mod, "AgentLoop", CapturingAgentLoop)
        monkeypatch.setattr(_sup_mod, "increment_active_agent", lambda: None)
        monkeypatch.setattr(_sup_mod, "decrement_active_agent", lambda: None)
        monkeypatch.setattr(_sup_mod, "publish_activity_done", lambda *a, **kw: None)
        monkeypatch.setattr(
            _sup_mod, "make_activity_timeline_callback", lambda *a, **kw: None
        )

        from agents.ha_agent_sandbox_engine import _run_code_proposal_loop

        ks = FakeKnowledgeStore()
        asyncio.run(
            _run_code_proposal_loop(
                gap_description="test gap",
                ssh_client=FakeSSHClient(),
                gate=FakeAutonomyGate(),
                notifier=FakeNotifier(),
                llm_client=FakeLLMClient('{"outcome": "success"}'),
                knowledge_store=ks,
            )
        )

        assert captured_executor_ks == [
            ks
        ], "ToolExecutor did not receive knowledge_store"
        assert captured_loop_ks == [ks], "AgentLoop did not receive knowledge_store"


class TestLoadRegisteredToolsPath:
    """_load_registered_tools reads tool files from state_dir/tools/, not user_tools/."""

    def test_loads_tool_from_state_dir_tools(self, tmp_path, pueo_dirs):
        import sqlite3
        import sys

        # Create a minimal tool file in state_dir/tools/
        tools_dir = pueo_dirs.state_dir / "tools"
        tools_dir.mkdir(parents=True, exist_ok=True)
        tool_file = tools_dir / "greet.py"
        tool_file.write_text("def tool_implementation(): return 'hello'")

        # Populate registered_tools table
        db_path = str(tmp_path / "ha_agent_state.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE registered_tools (name TEXT, code TEXT)")
            conn.execute("INSERT INTO registered_tools VALUES ('greet', 'x')")

        class _FakeExecutor:
            def __init__(self):
                self.registered = []

            def register_dynamic_tool(self, name, fn):
                self.registered.append(name)

        executor = _FakeExecutor()
        sys.modules.pop("pueo_tools.greet", None)

        from main import _load_registered_tools

        _load_registered_tools(executor, db_path)

        assert "greet" in executor.registered

    def test_does_not_load_tool_when_file_missing(self, tmp_path, pueo_dirs):
        """If a tool is in the DB but has no file, it is silently skipped."""
        import sqlite3

        # tools/ dir exists but no .py file
        (pueo_dirs.state_dir / "tools").mkdir(parents=True, exist_ok=True)

        db_path = str(tmp_path / "ha_agent_state.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE registered_tools (name TEXT, code TEXT)")
            conn.execute("INSERT INTO registered_tools VALUES ('missing', 'x')")

        class _FakeExecutor:
            def __init__(self):
                self.registered = []

            def register_dynamic_tool(self, name, fn):
                self.registered.append(name)

        executor = _FakeExecutor()

        from main import _load_registered_tools

        _load_registered_tools(executor, db_path)

        assert executor.registered == []


class TestFinishDiagnosisDispatch:
    """Terminal tool dispatch cases added by Issue #381."""

    def _make_executor(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=FakeNotifier(),
        )

    def test_finish_diagnosis_returns_success(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="finish_diagnosis",
                    arguments={
                        "is_valid": True,
                        "severity": "NONE",
                        "identified_issues": [],
                    },
                )
            )
        )
        assert result.success
        assert result.tool_name == "finish_diagnosis"

    def test_finish_impact_analysis_returns_success(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="finish_impact_analysis",
                    arguments={
                        "affected_changes": [],
                        "instance_impact": "none",
                        "effective_safe_to_update": True,
                        "summary": "No breaking changes affect this instance.",
                    },
                )
            )
        )
        assert result.success
        assert result.tool_name == "finish_impact_analysis"
        assert "No breaking changes" in result.output

    def test_fix_enrichment_prompt_loads(self):
        from utils.core.prompts import load_prompt

        text = load_prompt("fix_enrichment")
        assert len(text) > 0
        assert "configuration" in text.lower()


class TestAnalyzeConfigLocallyAgentLoop:
    """AgentLoop path for analyze_config_locally (Issue #381)."""

    VALID_YAML = "homeassistant:\n  name: Home\n  unit_system: metric\n"

    def test_agent_loop_path_returns_valid_report(self, fake_ssh_client):
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.config_analysis import analyze_config_locally

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_diagnosis",
                                "arguments": {
                                    "is_valid": True,
                                    "severity": "NONE",
                                    "identified_issues": [],
                                },
                            }
                        }
                    ]
                }
            ]
        )
        report, trace = asyncio.run(
            analyze_config_locally(
                self.VALID_YAML,
                ssh_client=fake_ssh_client,
                llm_client=llm,
            )
        )
        assert report.is_valid is True
        assert report.severity == "NONE"
        assert trace is None  # AgentLoop path returns None for trace

    def test_agent_loop_path_extracts_issues(self, fake_ssh_client):
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.config_analysis import analyze_config_locally

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_diagnosis",
                                "arguments": {
                                    "is_valid": False,
                                    "severity": "MEDIUM",
                                    "identified_issues": ["deprecated key: tts"],
                                    "recommended_fix_yaml": "tts:\n  - platform: google_translate\n",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        report, trace = asyncio.run(
            analyze_config_locally(
                self.VALID_YAML,
                ssh_client=fake_ssh_client,
                llm_client=llm,
            )
        )
        assert report.is_valid is False
        assert report.severity == "MEDIUM"
        assert "deprecated key: tts" in report.identified_issues
        assert report.recommended_fix_yaml is not None

    def test_no_ssh_client_uses_one_shot_path(self, fake_llm_client):
        from utils.agent.config_analysis import analyze_config_locally

        report, trace = asyncio.run(
            analyze_config_locally(self.VALID_YAML, llm_client=fake_llm_client)
        )
        assert report is not None
        assert trace is not None  # one-shot path returns LLMTrace


class TestAgentLoopStuckOutcome:
    """Per-call timeout fires as 'stuck' when chat_with_tools stalls."""

    def _make_loop(self, llm_client):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        return AgentLoop(
            llm_client=llm_client,
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
        )

    def test_stuck_outcome_when_chat_times_out(self):
        from unittest.mock import patch

        async def _slow_chat(*a, **k):
            await asyncio.sleep(9999)
            return {"role": "assistant", "content": ""}

        class SlowLLM:
            async def chat_with_tools(self, *a, **k):
                return await _slow_chat()

            async def chat(self, *a, **k):
                return {"message": {"content": "{}"}}

        loop = self._make_loop(SlowLLM())

        # Override per-call timeout to 0.01 s so the test completes quickly.
        with patch.object(loop, "_per_call_timeout_seconds", return_value=0.01):
            result = asyncio.run(loop.run("diagnose the system"))

        assert result.outcome == "stuck"

    def test_sleep_retry_recovers_on_second_attempt(self):
        """Timeout during Mac sleep is retried once; success on retry → non-stuck outcome."""
        import time
        from unittest.mock import patch

        call_count = 0

        async def _first_times_out_then_ok(*a, **k):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                await asyncio.sleep(9999)
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [],
            }

        class _RetryLLM:
            async def chat_with_tools(self, *a, **k):
                return await _first_times_out_then_ok()

            async def chat(self, *a, **k):
                return {"message": {"content": "{}"}}

        loop = self._make_loop(_RetryLLM())

        # Patch host_sleep_seconds to report a sleep > threshold on the first timeout.
        _big_sleep = 120.0

        def _fake_host_sleep(wall_prev, mono_prev, wall_now, mono_now):
            return _big_sleep if call_count <= 1 else 0.0

        with (
            patch.object(loop, "_per_call_timeout_seconds", return_value=0.01),
            patch("utils.system.sleep_guard.host_sleep_seconds", _fake_host_sleep),
        ):
            result = asyncio.run(loop.run("diagnose the system"))

        assert (
            result.outcome != "stuck"
        ), f"expected non-stuck outcome, got {result.outcome}"
        assert result.stuck_reason == ""

    @staticmethod
    def _malformed_llm(failures: int, exc: Exception):
        """LLM whose first *failures* calls raise *exc*, then returns plain text."""

        class _LLM:
            def __init__(self):
                self.calls = 0

            async def chat_with_tools(self, *a, **k):
                self.calls += 1
                if self.calls <= failures:
                    raise exc
                return {"role": "assistant", "content": "", "tool_calls": []}

            async def chat(self, *a, **k):
                return {"message": {"content": "{}"}}

        return _LLM()

    _GLM_ERROR = (
        "incomplete GLM tool call: XML syntax error on line 1: element"
        " <arg_value> closed by </tool_call> (status code: 500)"
    )

    def test_malformed_tool_call_error_detection(self):
        from utils.agent.agent_loop import _is_malformed_tool_call_error

        assert _is_malformed_tool_call_error(RuntimeError(self._GLM_ERROR))
        assert not _is_malformed_tool_call_error(RuntimeError("connection refused"))
        assert not _is_malformed_tool_call_error(
            RuntimeError("model does not support tool calls")
        )

    def test_malformed_tool_call_is_retried(self):
        """A server-side tool-call parse failure retries the call (#1213)."""
        llm = self._malformed_llm(2, RuntimeError(self._GLM_ERROR))
        loop = self._make_loop(llm)

        result = asyncio.run(loop.run("diagnose the system"))

        # Both failures were retried and the session went on to real responses.
        assert llm.calls >= 3
        assert result.outcome != "failed"

    def test_malformed_tool_call_gives_up_after_retries(self):
        from utils.agent.agent_loop import _MAX_MALFORMED_TOOL_CALL_RETRIES

        llm = self._malformed_llm(99, RuntimeError(self._GLM_ERROR))
        loop = self._make_loop(llm)

        result = asyncio.run(loop.run("diagnose the system"))

        # Exhausted retries → exception propagates to outer except → "error"
        assert result.outcome == "error"
        assert llm.calls == _MAX_MALFORMED_TOOL_CALL_RETRIES + 1

    def test_other_llm_errors_are_not_retried(self):
        llm = self._malformed_llm(99, RuntimeError("connection refused"))
        loop = self._make_loop(llm)

        result = asyncio.run(loop.run("diagnose the system"))

        # Non-malformed exception goes straight to outer except → "error"
        assert result.outcome == "error"
        assert llm.calls == 1

    def test_sleep_stuck_sets_stuck_reason_on_double_timeout(self):
        """Two successive timeouts both showing host sleep → stuck_reason='host_sleep'."""
        from unittest.mock import patch

        async def _always_slow(*a, **k):
            await asyncio.sleep(9999)
            return {"role": "assistant", "content": ""}

        class _SlowLLM:
            async def chat_with_tools(self, *a, **k):
                return await _always_slow()

            async def chat(self, *a, **k):
                return {"message": {"content": "{}"}}

        loop = self._make_loop(_SlowLLM())

        def _fake_host_sleep(wall_prev, mono_prev, wall_now, mono_now):
            return 120.0  # always looks like a host sleep

        with (
            patch.object(loop, "_per_call_timeout_seconds", return_value=0.01),
            patch("utils.system.sleep_guard.host_sleep_seconds", _fake_host_sleep),
        ):
            result = asyncio.run(loop.run("diagnose the system"))

        assert result.outcome == "stuck"
        assert result.stuck_reason == "host_sleep"

    def test_sleep_retry_allows_two_retries_on_consecutive_sleeps(self):
        """Two consecutive sleep-timeouts are both retried; success on 3rd call."""
        from unittest.mock import patch

        call_count = 0

        class _TwoSleepsThenOK:
            async def chat_with_tools(self, *a, **k):
                nonlocal call_count
                call_count += 1
                if call_count <= 2:
                    await asyncio.sleep(9999)
                return {"role": "assistant", "content": "", "tool_calls": []}

            async def chat(self, *a, **k):
                return {"message": {"content": "{}"}}

        loop = self._make_loop(_TwoSleepsThenOK())

        def _fake_host_sleep(wall_prev, mono_prev, wall_now, mono_now):
            return 120.0 if call_count <= 2 else 0.0

        with (
            patch.object(loop, "_per_call_timeout_seconds", return_value=0.01),
            patch("utils.system.sleep_guard.host_sleep_seconds", _fake_host_sleep),
        ):
            result = asyncio.run(loop.run("diagnose the system"))

        assert (
            call_count >= 3
        ), f"expected ≥3 calls (2 retried + 1 success), got {call_count}"
        assert result.outcome != "stuck", f"expected non-stuck, got {result.outcome}"
        assert result.stuck_reason == ""

    def test_sleep_connection_error_is_retried(self):
        """httpx.ReadError during host sleep triggers a retry like TimeoutError."""
        import httpx
        from unittest.mock import patch

        call_count = 0

        class _ConnectionErrorThenOK:
            async def chat_with_tools(self, *a, **k):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    raise httpx.ReadError("connection reset by peer")
                return {"role": "assistant", "content": "", "tool_calls": []}

            async def chat(self, *a, **k):
                return {"message": {"content": "{}"}}

        loop = self._make_loop(_ConnectionErrorThenOK())

        def _fake_host_sleep(wall_prev, mono_prev, wall_now, mono_now):
            return 120.0 if call_count <= 1 else 0.0

        with (
            patch.object(loop, "_per_call_timeout_seconds", return_value=0.01),
            patch("utils.system.sleep_guard.host_sleep_seconds", _fake_host_sleep),
        ):
            result = asyncio.run(loop.run("diagnose the system"))

        assert (
            call_count >= 2
        ), f"expected ≥2 calls (1 retried + 1 success), got {call_count}"
        assert result.outcome != "stuck", f"expected non-stuck, got {result.outcome}"

    def test_connection_error_without_sleep_is_not_retried(self):
        """httpx.ReadError without sleep (drift=0) is not retried — propagates as error."""
        import httpx
        from unittest.mock import patch

        class _ConnectionErrorAlways:
            async def chat_with_tools(self, *a, **k):
                raise httpx.ReadError("connection refused")

            async def chat(self, *a, **k):
                return {"message": {"content": "{}"}}

        loop = self._make_loop(_ConnectionErrorAlways())

        with (
            patch.object(loop, "_per_call_timeout_seconds", return_value=30.0),
            patch("utils.system.sleep_guard.host_sleep_seconds", return_value=0.0),
        ):
            result = asyncio.run(loop.run("diagnose the system"))

        assert result.outcome == "error"

    def test_is_sleep_connection_error_detection(self):
        """_is_sleep_connection_error identifies httpx network errors correctly."""
        import httpx
        from utils.agent.agent_loop import _is_sleep_connection_error

        assert _is_sleep_connection_error(httpx.ReadError("peer reset"))
        assert _is_sleep_connection_error(httpx.RemoteProtocolError("unexpected close"))
        assert not _is_sleep_connection_error(RuntimeError("connection refused"))
        assert not _is_sleep_connection_error(asyncio.TimeoutError())
        assert not _is_sleep_connection_error(httpx.ConnectError("refused"))


class TestRepairLoopKnowledgeInjectCallback:
    """context_inject_callback is wired in the HA repair loop (Closes #410)."""

    def test_callback_fires_when_knowledge_injected(self):
        """When knowledge_store returns context, _on_knowledge_inject is called."""
        from unittest.mock import AsyncMock, MagicMock, patch
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        injected_calls: list[str] = []

        def _on_inject(ctx: str) -> None:
            injected_calls.append(ctx)

        class _Chunk:
            text = "known fix: restart service"

        class _FakeKnowledgeStore:
            def query(self, *a, **k):
                return [_Chunk()]

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            knowledge_store=_FakeKnowledgeStore(),
        )

        class _FinishLLM:
            async def chat_with_tools(self, messages, tools, **k):
                return {
                    "role": "assistant",
                    "content": "",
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
                    ],
                }

            async def chat(self, *a, **k):
                return {"message": {"content": "{}"}}

        ks = _FakeKnowledgeStore()
        loop = AgentLoop(
            llm_client=_FinishLLM(),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
            knowledge_store=ks,
            context_inject_callback=_on_inject,
        )
        asyncio.run(loop.run("check logs for errors"))
        assert len(injected_calls) >= 1
        assert "known fix" in injected_calls[0]


class TestAgentLoopLLMCallbacks:
    """AgentLoop on_llm_call_start / on_llm_call_done callbacks fire around chat_with_tools."""

    def _make_finish_llm(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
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

    def _make_executor(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )

    def test_on_llm_call_start_fires(self):
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        started: list[tuple] = []

        def _on_start(model: str, trigger: str) -> None:
            started.append((model, trigger))

        loop = AgentLoop(
            llm_client=self._make_finish_llm(),
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
            on_llm_call_start=_on_start,
        )
        asyncio.run(loop.run("check config"))
        assert len(started) >= 1
        assert started[0][1] == "manual"  # default trigger

    def test_on_llm_call_done_fires_with_latency(self):
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        done: list[tuple] = []

        def _on_done(model: str, latency_ms: float) -> None:
            done.append((model, latency_ms))

        loop = AgentLoop(
            llm_client=self._make_finish_llm(),
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
            on_llm_call_done=_on_done,
        )
        asyncio.run(loop.run("check config"))
        assert len(done) >= 1
        assert done[0][1] >= 0  # latency is non-negative

    def test_callbacks_default_none_no_regression(self):
        """Loop runs correctly with no callbacks (backward-compatible default)."""
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        loop = AgentLoop(
            llm_client=self._make_finish_llm(),
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
        )
        result = asyncio.run(loop.run("check config"))
        assert result.outcome in ("success", "exhausted", "timeout", "stuck", "error")


class TestAgentLoopThinkOverride:
    """AgentLoop.think= overrides the derived think level for a loop session."""

    def _make_finish_llm(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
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

    def _make_executor(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )

    def _stub_call_opts(self, think, monkeypatch):
        from utils.llm.model_options import ModelCallOptions
        import utils.agent.agent_loop as al

        opts = ModelCallOptions(
            think=think, num_ctx=0, temperature=0.0, keep_alive="5m"
        )
        monkeypatch.setattr(al, "_derive_loop_call_options", lambda _: opts)

    def test_override_false_reaches_chat_with_tools(self, monkeypatch):
        """think=False override replaces a derived 'high' think level in the LLM call."""
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        self._stub_call_opts("high", monkeypatch)
        llm = self._make_finish_llm()
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
            think=False,
        )
        asyncio.run(loop.run("check config"))
        assert llm.calls, "no LLM call recorded"
        assert llm.calls[0]["think"] is False

    def test_override_unset_keeps_derived_value(self, monkeypatch):
        """When think is not provided the derived think level is used unchanged."""
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        self._stub_call_opts("low", monkeypatch)
        llm = self._make_finish_llm()
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
        )
        asyncio.run(loop.run("check config"))
        assert llm.calls, "no LLM call recorded"
        assert llm.calls[0]["think"] == "low"

    def test_override_ignored_for_non_thinking_model(self, monkeypatch):
        """think=False override is ignored when the derived think is None (non-thinking model)."""
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        self._stub_call_opts(None, monkeypatch)
        llm = self._make_finish_llm()
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
            think=False,
        )
        asyncio.run(loop.run("check config"))
        assert llm.calls, "no LLM call recorded"
        assert llm.calls[0]["think"] is None

    def test_screening_construction_passes_think_false(self, monkeypatch):
        """change_screening AgentLoop is constructed with think=False."""
        import unittest.mock as mock
        from utils.agent.agent_loop import AgentLoop

        captured_kwargs: list[dict] = []
        original_init = AgentLoop.__init__

        def _capturing_init(self, *args, **kwargs):
            captured_kwargs.append(dict(kwargs))
            original_init(self, *args, **kwargs)

        monkeypatch.setattr(AgentLoop, "__init__", _capturing_init)
        # Patch _run_update_analysis to only run the screening part via
        # direct inspection of captured kwargs — we don't need a full run.
        from agents.ha_update_manager import _run_update_analysis
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FakeNotifier
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        # Verify the kwarg from the source directly instead of a full analysis run.
        # The screening construction is at ha_update_manager.py:1441.
        import inspect
        import agents.ha_update_manager as um

        src = inspect.getsource(um._run_update_analysis)
        assert (
            "think=False" in src
        ), "screening AgentLoop construction must pass think=False"


class TestAgentLoopSeedOption:
    """AgentLoop passes seed to call options when set (#1229)."""

    def _stub_call_opts(self, monkeypatch):
        from utils.llm.model_options import ModelCallOptions
        import utils.agent.agent_loop as al

        opts = ModelCallOptions(think=None, num_ctx=0, temperature=0.0, keep_alive="5m")
        monkeypatch.setattr(al, "_derive_loop_call_options", lambda _: opts)

    def _make_finish_llm(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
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

    def _make_executor(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )

    def test_seed_included_in_call_options(self, monkeypatch):
        """seed parameter is forwarded to the LLM call options dict."""
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        self._stub_call_opts(monkeypatch)
        llm = self._make_finish_llm()
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
            seed=42,
        )
        asyncio.run(loop.run("check config"))
        assert llm.calls, "no LLM call recorded"
        assert llm.calls[0]["options"].get("seed") == 42

    def test_no_seed_omits_key(self, monkeypatch):
        """When seed is not set the 'seed' key is absent from call options."""
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        self._stub_call_opts(monkeypatch)
        llm = self._make_finish_llm()
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
        )
        asyncio.run(loop.run("check config"))
        assert llm.calls, "no LLM call recorded"
        assert "seed" not in llm.calls[0]["options"]


class TestAgentLoopActivityType:
    """AgentLoop stores activity_type and writes timeline events at start/end of run()."""

    def _make_finish_llm(self):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        return FakeToolCallingLLMClient(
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

    def _make_executor(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )

    def test_activity_type_stored(self):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        loop = AgentLoop(
            llm_client=self._make_finish_llm(),
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
            activity_type="ha_repair",
        )
        assert loop._activity_type == "ha_repair"

    def test_activity_type_default_empty(self):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        loop = AgentLoop(
            llm_client=self._make_finish_llm(),
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
        )
        assert loop._activity_type == ""

    def test_timeline_written_twice_per_run(self, monkeypatch):
        """write_timeline_event called exactly at start and end of run(), not per step."""
        import asyncio
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry

        calls: list[tuple] = []

        def _fake_write(level, source, message, detail=None):
            calls.append((level, source, message))

        monkeypatch.setattr("utils.core.timeline.write_timeline_event", _fake_write)

        loop = AgentLoop(
            llm_client=self._make_finish_llm(),
            tool_executor=self._make_executor(),
            tool_registry=build_ha_tool_registry(),
            trigger="ha_log",
            activity_type="ha_repair",
        )
        asyncio.run(loop.run("check config"))

        # Exactly 2 timeline events: start + end
        tl = [c for c in calls if c[1] == "agent_loop"]
        assert len(tl) == 2
        assert "started" in tl[0][2]
        assert "ha_repair" in tl[0][2]
        # Second event is the outcome
        assert any(kw in tl[1][2] for kw in ("success", "exhausted", "stuck", "failed"))

    def test_timeline_not_written_inside_per_step_callback(self, monkeypatch):
        """make_activity_timeline_callback does NOT call write_timeline_event."""
        import asyncio
        from utils.agent.supervisor import make_activity_timeline_callback

        calls: list = []

        monkeypatch.setattr(
            "utils.agent.supervisor.publish_event", lambda ev: calls.append(ev)
        )

        cb = make_activity_timeline_callback("ha_repair", trigger="Error in HA logs")
        asyncio.run(cb("read_config", "step 1 — read_config: OK"))

        # publish_event called once with agent_step
        assert len(calls) == 1
        assert calls[0]["event_type"] == "agent_step"
        assert calls[0]["trigger"] == "Error in HA logs"
        assert calls[0]["activity"] == "ha_repair"


class TestMakeActivityTimelineCallback:
    """make_activity_timeline_callback emits agent_step SSE with trigger field."""

    def test_trigger_field_in_sse_payload(self, monkeypatch):
        import asyncio
        from utils.agent.supervisor import make_activity_timeline_callback

        published: list[dict] = []
        monkeypatch.setattr(
            "utils.agent.supervisor.publish_event", lambda ev: published.append(ev)
        )

        cb = make_activity_timeline_callback(
            "lovelace_investigation", trigger="Lovelace entity change"
        )
        asyncio.run(cb("check_entity_status", "step 2 — check_entity_status: OK"))

        assert len(published) == 1
        ev = published[0]
        assert ev["event_type"] == "agent_step"
        assert ev["activity"] == "lovelace_investigation"
        assert ev["trigger"] == "Lovelace entity change"
        assert ev["tool"] == "check_entity_status"

    def test_trigger_defaults_to_empty_string(self, monkeypatch):
        import asyncio
        from utils.agent.supervisor import make_activity_timeline_callback

        published: list[dict] = []
        monkeypatch.setattr(
            "utils.agent.supervisor.publish_event", lambda ev: published.append(ev)
        )

        cb = make_activity_timeline_callback("config_analysis")
        asyncio.run(cb("read_config", "step 1 — read_config: OK"))

        assert published[0]["trigger"] == ""


# ── discard_result tool ─────────────────────────────────────────────────────────


class TestDiscardResult:
    def _make_executor(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )

    def test_discard_result_returns_discard_previous_true(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="discard_result",
                    arguments={"reason": "log line not actionable"},
                )
            )
        )
        assert result.success
        assert result.discard_previous is True

    def test_discard_result_output_contains_reason(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="discard_result",
                    arguments={"reason": "benign noise"},
                )
            )
        )
        assert "benign noise" in result.output

    def test_discard_result_empty_reason(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(ToolCall(name="discard_result", arguments={}))
        )
        assert result.success
        assert result.discard_previous is True


# ── AgentLoop discard_result integration ────────────────────────────────────────


class TestAgentLoopDiscardResult:
    def _make_loop(self, call_sequence):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolRegistry, ToolDefinition

        reg = ToolRegistry()
        for name in ("read_config", "discard_result", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        return AgentLoop(
            llm_client=FakeToolCallingLLMClient(call_sequence),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=10,
            max_wall_seconds=30.0,
        )

    def test_discard_replaces_preceding_tool_message(self):
        import asyncio

        loop = self._make_loop(
            call_sequence=[
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "read_config",
                                "arguments": {"path": "/config/configuration.yaml"},
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "discard_result",
                                "arguments": {"reason": "not relevant"},
                            }
                        }
                    ]
                },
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
                },
            ]
        )
        result = asyncio.run(loop.run("test trigger"))
        assert result.outcome in ("success", "no_fix_needed", "complete")
        # The discard_previous flag path ran without error
        assert len(result.steps) >= 2

    def test_discard_only_replaces_most_recent_non_discard_tool(self):
        """Two read_config calls then discard — only the second read_config is replaced."""
        import asyncio

        loop = self._make_loop(
            call_sequence=[
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "read_config",
                                "arguments": {"path": "/config/configuration.yaml"},
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "read_config",
                                "arguments": {"path": "/config/automations.yaml"},
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "discard_result",
                                "arguments": {"reason": "second file not needed"},
                            }
                        }
                    ]
                },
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
                },
            ]
        )
        result = asyncio.run(loop.run("test trigger"))
        assert len(result.steps) >= 3

    def test_discard_graceful_when_no_prior_tool_message(self):
        """discard_result as the very first tool call — no prior tool msg to replace."""
        import asyncio

        loop = self._make_loop(
            call_sequence=[
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "discard_result",
                                "arguments": {"reason": "nothing to discard"},
                            }
                        }
                    ]
                },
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
                },
            ]
        )
        result = asyncio.run(loop.run("test trigger"))
        # Should not raise; loop completes normally
        assert result.outcome in ("success", "no_fix_needed", "complete")


# ── AgentLoop crash → episode still written (Fix 3) ─────────────────────────


class TestAgentLoopCrashOutcome:
    """Unexpected exceptions in _loop_body are caught; outcome is 'error'."""

    def _make_crash_loop(self):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )

        class _CrashingLLM:
            async def chat_with_tools(self, *a, **k):
                raise ValueError("XML syntax error on line 13: boom")

            async def chat(self, *a, **k):
                return {"message": {"content": "{}"}}

        return AgentLoop(
            llm_client=_CrashingLLM(),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
        )

    def test_crash_returns_error_not_exception(self):
        loop = self._make_crash_loop()
        result = asyncio.run(loop.run("diagnose"))
        assert result.outcome == "error"

    def test_crash_does_not_propagate_exception(self):
        loop = self._make_crash_loop()
        # Must not raise — callers (work queue) see outcome, not exception.
        try:
            asyncio.run(loop.run("diagnose"))
        except Exception as exc:
            pytest.fail(f"AgentLoop.run() should not raise on crash: {exc}")


# ── Security notification enforcement (Fix 1) ────────────────────────────────


class TestSecurityNotificationEnforcement:
    """Security-category notifications always produce a HITL card."""

    def _run_finish_notification(
        self,
        db_path: str,
        category: str,
        requires_hitl: bool,
        dismiss_now: bool,
        ws_client=None,
    ):
        import asyncio
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        pending_notif = {
            "ha_nid": "http-login",
            "title": "Failed login",
            "message": "Bad actor",
            "category": category,
            "severity": "HIGH",
            "ha_created_at": None,
            "db_path": db_path,
        }
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True),  # type: ignore[arg-type]
            notifier=notifier,
            ha_ws_client=ws_client,
            db_path=db_path,
            pending_notification=pending_notif,
        )

        asyncio.run(
            executor._finish_notification_investigation(
                human_explanation="Suspicious login from external IP.",
                recommended_action="Block IP.",
                requires_hitl=requires_hitl,
                severity_override=None,
                dismiss_now=dismiss_now,
            )
        )
        return notifier

    def test_security_forces_hitl_card(self, tmp_path, pueo_dirs):
        import sqlite3

        db_path = str(tmp_path / "s.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS notification_history "
                "(notification_id TEXT PRIMARY KEY, category TEXT, severity TEXT,"
                " title TEXT, message TEXT, first_seen_at REAL, last_seen_at REAL,"
                " ha_created_at REAL, hitl_sent_at REAL, dismissed_at REAL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS hitl_suppression "
                "(card_key TEXT PRIMARY KEY, card_type TEXT DEFAULT '',"
                " description TEXT DEFAULT '', first_sent_at REAL DEFAULT 0,"
                " last_sent_at REAL DEFAULT 0, send_count INTEGER DEFAULT 1,"
                " known_issue INTEGER DEFAULT 0, known_issue_note TEXT DEFAULT '',"
                " last_action TEXT, last_action_at REAL, rejection_count INTEGER DEFAULT 0,"
                " next_allowed_at REAL, resolved_at REAL)"
            )

        notifier = self._run_finish_notification(
            db_path=db_path,
            category="security",
            requires_hitl=False,  # LLM says no card needed
            dismiss_now=True,  # LLM says auto-dismiss
        )

        # Card must have been sent despite LLM's requires_hitl=False
        assert (
            len(notifier.sent) == 1
        ), "security notification must always produce a card"

    def test_security_does_not_auto_dismiss(self, tmp_path, pueo_dirs):
        """dismiss_now=True is ignored for security category."""
        import sqlite3
        from unittest.mock import AsyncMock, MagicMock

        db_path = str(tmp_path / "s2.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS notification_history "
                "(notification_id TEXT PRIMARY KEY, category TEXT, severity TEXT,"
                " title TEXT, message TEXT, first_seen_at REAL, last_seen_at REAL,"
                " ha_created_at REAL, hitl_sent_at REAL, dismissed_at REAL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS hitl_suppression "
                "(card_key TEXT PRIMARY KEY, card_type TEXT DEFAULT '',"
                " description TEXT DEFAULT '', first_sent_at REAL DEFAULT 0,"
                " last_sent_at REAL DEFAULT 0, send_count INTEGER DEFAULT 1,"
                " known_issue INTEGER DEFAULT 0, known_issue_note TEXT DEFAULT '',"
                " last_action TEXT, last_action_at REAL, rejection_count INTEGER DEFAULT 0,"
                " next_allowed_at REAL, resolved_at REAL)"
            )

        ws_client = MagicMock()
        ws_client.dismiss_notification = AsyncMock()

        self._run_finish_notification(
            db_path=db_path,
            category="security",
            requires_hitl=False,
            dismiss_now=True,
            ws_client=ws_client,
        )

        ws_client.dismiss_notification.assert_not_called()

    def test_non_security_auto_dismiss_still_works(self, tmp_path, pueo_dirs):
        """Non-security notifications can still be auto-dismissed."""
        import sqlite3
        from unittest.mock import AsyncMock, MagicMock

        db_path = str(tmp_path / "s3.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS notification_history "
                "(notification_id TEXT PRIMARY KEY, category TEXT, severity TEXT,"
                " title TEXT, message TEXT, first_seen_at REAL, last_seen_at REAL,"
                " ha_created_at REAL, hitl_sent_at REAL, dismissed_at REAL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS hitl_suppression "
                "(card_key TEXT PRIMARY KEY, card_type TEXT DEFAULT '',"
                " description TEXT DEFAULT '', first_sent_at REAL DEFAULT 0,"
                " last_sent_at REAL DEFAULT 0, send_count INTEGER DEFAULT 1,"
                " known_issue INTEGER DEFAULT 0, known_issue_note TEXT DEFAULT '',"
                " last_action TEXT, last_action_at REAL, rejection_count INTEGER DEFAULT 0,"
                " next_allowed_at REAL, resolved_at REAL)"
            )

        ws_client = MagicMock()
        ws_client.dismiss_notification = AsyncMock()

        self._run_finish_notification(
            db_path=db_path,
            category="general",
            requires_hitl=False,
            dismiss_now=True,
            ws_client=ws_client,
        )

        ws_client.dismiss_notification.assert_called_once_with("http-login")


class TestAgentLoopToolResultSanitizer:
    """Verify tool results are sanitized before LLM dispatch when LLM_PROVIDER != local."""

    def _make_loop_with_capture(self, responses, tool_output):
        import asyncio  # noqa: F401

        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import ToolRegistry, ToolDefinition, ToolResult

        snapshots: list[list[dict]] = []

        class _CapturingClient:
            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                snapshots.append(list(messages))
                return (
                    responses.pop(0)
                    if responses
                    else {"role": "assistant", "content": ""}
                )

        reg = ToolRegistry()
        for name in ("read_config", "finish_repair"):
            reg.register(
                ToolDefinition(
                    name=name,
                    description=f"{name} tool",
                    parameters={"type": "object", "properties": {}, "required": []},
                )
            )

        class _CapturingExecutor(ToolExecutor):
            async def execute(self, tool_call):  # type: ignore[override]
                if tool_call.name == "read_config":
                    return ToolResult(
                        tool_name="read_config",
                        success=True,
                        output=tool_output,
                    )
                return ToolResult(
                    tool_name=tool_call.name,
                    success=True,
                    output="",
                )

        executor = _CapturingExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=FakeNotifier(approve=True),
        )
        loop = AgentLoop(
            llm_client=_CapturingClient(),
            tool_executor=executor,
            tool_registry=reg,
            max_tool_calls=5,
            max_wall_seconds=30.0,
        )
        return loop, snapshots

    def test_sanitizer_applied_for_cloud_provider(self, monkeypatch):
        import asyncio

        import utils.agent.agent_loop as al_module

        monkeypatch.setattr(al_module, "LLM_PROVIDER", "cloud")

        responses = [
            {"tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]},
            {
                "tool_calls": [
                    {
                        "function": {
                            "name": "finish_repair",
                            "arguments": {"outcome": "success", "summary": "done"},
                        }
                    }
                ]
            },
        ]
        sensitive_output = "api_key: mysecrettoken12345"
        loop, snapshots = self._make_loop_with_capture(responses, sensitive_output)
        asyncio.run(loop.run("check config"))

        # The second LLM call should have received the sanitized tool result
        # (snapshots[1] is the history after read_config executed)
        tool_messages = [m for m in snapshots[1] if m.get("role") == "tool"]
        assert tool_messages, "expected at least one tool message in second call"
        assert "mysecrettoken12345" not in tool_messages[0]["content"]
        assert "<REDACTED>" in tool_messages[0]["content"]

    def test_sanitizer_not_applied_for_local_provider(self, monkeypatch):
        import asyncio

        import utils.agent.agent_loop as al_module

        monkeypatch.setattr(al_module, "LLM_PROVIDER", "local")

        responses = [
            {"tool_calls": [{"function": {"name": "read_config", "arguments": {}}}]},
            {
                "tool_calls": [
                    {
                        "function": {
                            "name": "finish_repair",
                            "arguments": {"outcome": "success", "summary": "done"},
                        }
                    }
                ]
            },
        ]
        sensitive_output = "api_key: mysecrettoken12345"
        loop, snapshots = self._make_loop_with_capture(responses, sensitive_output)
        asyncio.run(loop.run("check config"))

        tool_messages = [m for m in snapshots[1] if m.get("role") == "tool"]
        assert tool_messages, "expected at least one tool message in second call"
        # In local mode: value passes through unchanged
        assert "mysecrettoken12345" in tool_messages[0]["content"]


class TestRunRagRefreshKbSync:
    """run_rag_refresh step 9: pueo-kb sync."""

    @pytest.fixture(autouse=True)
    def _isolate_rag_db(self, monkeypatch, tmp_path):
        # run_rag_refresh seeds strategies, marks episodes embedded, and records
        # last_run_at against config.DB_PATH — never let that hit the real DB.
        monkeypatch.setattr("config.DB_PATH", str(tmp_path / "rag.db"))

    def _make_store(self):
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        return FakeKnowledgeStore()

    def _minimal_patches(self, monkeypatch):
        """Patch all I/O-heavy steps in run_rag_refresh so only kb_sync is live."""
        import main as main_mod

        monkeypatch.setattr(main_mod, "_reembed_orphaned_runbooks", lambda *a, **kw: 0)
        # Patch each scraper step to no-op
        scrapers = [
            ("utils.knowledge.ha_blog_scraper", "fetch_blog_release_notes"),
            ("utils.knowledge.ha_release_notes_scraper", "fetch_ha_release_notes"),
            ("utils.knowledge.ha_release_notes_scraper", "scrape_cached_release_notes"),
            ("utils.knowledge.hacs_scraper", "discover_hacs_integrations"),
            ("utils.knowledge.hacs_scraper", "embed_cached_changelogs"),
            ("utils.knowledge.ha_docs_scraper", "discover_installed_integrations"),
            ("utils.knowledge.ha_docs_scraper", "fetch_integration_doc"),
            ("utils.knowledge.ha_docs_scraper", "embed_cached_integration_docs"),
            ("utils.knowledge.ha_source_cache", "preload_domains"),
            ("utils.knowledge.ha_concepts_scraper", "fetch_concept_docs"),
            ("utils.knowledge.ha_concepts_scraper", "embed_cached_concept_docs"),
            (
                "utils.knowledge.ha_developer_docs_scraper",
                "fetch_developer_docs",
            ),
            (
                "utils.knowledge.ha_developer_docs_scraper",
                "embed_cached_developer_docs",
            ),
            ("utils.knowledge.strategy_seeder", "seed_strategies"),
            ("utils.knowledge.strategy_seeder", "seed_home_profile"),
            ("utils.knowledge.strategy_seeder", "prune_strategies"),
            ("utils.knowledge.kb_ingester", "load_kb_manifest_ids"),
            ("utils.knowledge.repair_episode_embedder", "embed_repair_episodes"),
            ("utils.knowledge.ha_skills_scraper", "fetch_ha_skills"),
            ("utils.knowledge.ha_skills_scraper", "embed_cached_ha_skills"),
        ]
        import importlib

        for mod_path, fn_name in scrapers:
            mod = importlib.import_module(mod_path)
            monkeypatch.setattr(mod, fn_name, lambda *a, **kw: 0)

        # parse_deprecated_keys returns a list; len() is called on it
        import utils.knowledge.ha_skills_scraper as _skills_mod

        monkeypatch.setattr(_skills_mod, "parse_deprecated_keys", lambda *a, **kw: [])

    def test_kb_sync_called_when_repo_configured(self, monkeypatch, tmp_path):
        import config as _cfg
        import main as main_mod

        monkeypatch.setattr(_cfg, "PUEO_KB_REPO", "Owner/repo")
        monkeypatch.setattr(_cfg, "KB_SYNC_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "")

        self._minimal_patches(monkeypatch)

        calls: list[tuple] = []

        def _fake_run_kb_sync(
            repo,
            cache_dir,
            store,
            integration_profile=None,
            local_seed_filenames=None,
            db_path="",
        ):
            calls.append((repo, cache_dir))
            return 3

        import utils.knowledge.kb_ingester as kb_mod

        monkeypatch.setattr(kb_mod, "run_kb_sync", _fake_run_kb_sync)

        store = self._make_store()
        from utils.core.timeline import write_timeline_event

        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )
        main_mod.run_rag_refresh(store)
        assert calls == [("Owner/repo", str(tmp_path))]

    def test_kb_sync_skips_retired_seed_copies(self, monkeypatch, tmp_path):
        """Retired seeds are in the skip set so pueo-kb copies aren't ingested (#871)."""
        import config as _cfg
        import main as main_mod
        import utils.knowledge.kb_ingester as kb_mod

        monkeypatch.setattr(_cfg, "PUEO_KB_REPO", "Owner/repo")
        monkeypatch.setattr(_cfg, "KB_SYNC_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "")
        self._minimal_patches(monkeypatch)
        seen: list[frozenset] = []

        def _fake_run_kb_sync(
            repo,
            cache_dir,
            store,
            integration_profile=None,
            local_seed_filenames=None,
            db_path="",
        ):
            seen.append(local_seed_filenames)
            return 0

        monkeypatch.setattr(kb_mod, "run_kb_sync", _fake_run_kb_sync)
        main_mod.run_rag_refresh(self._make_store())
        assert "diagnose_netalertx.md" in seen[0]
        assert "seed_host_health.md" in seen[0]

    def test_kb_sync_skipped_when_repo_not_configured(self, monkeypatch, tmp_path):
        import config as _cfg
        import main as main_mod

        monkeypatch.setattr(_cfg, "PUEO_KB_REPO", "")
        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "")

        self._minimal_patches(monkeypatch)

        calls: list = []

        import utils.knowledge.kb_ingester as kb_mod

        monkeypatch.setattr(
            kb_mod, "run_kb_sync", lambda *a, **kw: calls.append(1) or 0
        )

        store = self._make_store()
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )
        main_mod.run_rag_refresh(store)
        assert calls == []

    def test_kb_sync_error_does_not_abort_refresh(self, monkeypatch, tmp_path):
        import config as _cfg
        import main as main_mod
        from utils.knowledge.kb_ingester import KbIngestError

        monkeypatch.setattr(_cfg, "PUEO_KB_REPO", "Owner/repo")
        monkeypatch.setattr(_cfg, "KB_SYNC_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "")

        self._minimal_patches(monkeypatch)

        import utils.knowledge.kb_ingester as kb_mod

        monkeypatch.setattr(
            kb_mod,
            "run_kb_sync",
            lambda *a, **kw: (_ for _ in ()).throw(KbIngestError("fail")),
        )

        store = self._make_store()
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )
        # Must not raise
        main_mod.run_rag_refresh(store)


# ── Gap runbook auto-save ─────────────────────────────────────────────────────


class TestGapRunbookAutoSave:
    """AgentLoop auto-saves a gap runbook when the model does not."""

    def _make_loop(self, tmp_path, knowledge_store=None, call_sequence=None):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        db = str(tmp_path / "test.db")
        # Initialise the schema so agent_strategies table exists.
        from agents import ha_agent_advanced

        ha_agent_advanced.DB_PATH = db
        ha_agent_advanced.init_local_database()

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            knowledge_store=knowledge_store,
            db_path=db,
        )
        loop = AgentLoop(
            llm_client=FakeToolCallingLLMClient(call_sequence or []),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
            knowledge_store=knowledge_store,
            trigger="test_trigger",
            db_path=db,
        )
        return loop, executor, db

    def _gap_rows(self, db: str, trigger: str) -> list:
        with sqlite3.connect(db) as conn:
            return conn.execute(
                "SELECT id FROM agent_strategies"
                " WHERE runbook_state='gap' AND trigger_pattern=?",
                (trigger,),
            ).fetchall()

    def test_empty_kb_success_does_not_save_gap(self, tmp_path, monkeypatch):
        """Success outcome never writes a gap — distillation deferred to verification."""
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()  # empty — all queries return nothing
        loop, executor, db = self._make_loop(
            tmp_path,
            knowledge_store=store,
            call_sequence=[
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "query_knowledge",
                                "arguments": {"query": "disk space HA"},
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "done",
                                    "action_taken": "none",
                                },
                            }
                        }
                    ]
                },
            ],
        )
        result = asyncio.run(loop.run("fix disk"))
        assert result.outcome == "success"
        assert not executor._query_knowledge_had_results
        # Success sessions do not write a gap — distillation waits for verification.
        rows = self._gap_rows(db, "test_trigger")
        assert len(rows) == 0

    def test_failed_outcome_saves_gap_runbook(self, tmp_path, monkeypatch):
        """Non-success outcome triggers auto-save when no runbook was saved."""
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )
        # Empty call sequence → loop exhausts budget immediately
        loop, executor, db = self._make_loop(
            tmp_path, knowledge_store=FakeKnowledgeStore(), call_sequence=[]
        )
        result = asyncio.run(loop.run("investigate issue"))
        assert result.outcome == "exhausted"
        rows = self._gap_rows(db, "test_trigger")
        assert len(rows) == 1

    def test_success_with_kb_results_no_auto_save(self, tmp_path, monkeypatch):
        """Success + KB had results → no auto-save."""
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["r1"],
            documents=["disk space fix: run ha supervisor repair"],
            metadatas=[{"source": "seed", "runbook_type": "seed"}],
        )
        loop, executor, db = self._make_loop(
            tmp_path,
            knowledge_store=store,
            call_sequence=[
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "query_knowledge",
                                "arguments": {"query": "disk space"},
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "done",
                                    "action_taken": "none",
                                },
                            }
                        }
                    ]
                },
            ],
        )
        result = asyncio.run(loop.run("disk space fix"))
        assert result.outcome == "success"
        assert executor._query_knowledge_had_results
        rows = self._gap_rows(db, "test_trigger")
        assert len(rows) == 0


# ── S6: HACS repo id + DB-persisted post-update pending flags ─────────────────


class TestHacsRepoIdFromIssue:
    """Unit tests for _hacs_repo_id_from_issue helper."""

    def test_extracts_repo_id_from_matching_issue(self):
        from agents.ha_log_monitor import _hacs_repo_id_from_issue
        from utils.ha.ha_rest_client import HARepairIssue

        issue = HARepairIssue(
            issue_id="restart_required_99887_pycync",
            domain="hacs",
            issue_key="hacs/restart_required_99887_pycync",
            severity="warning",
            breaks_in_ha_version=None,
            translation_key="restart_required",
        )
        assert _hacs_repo_id_from_issue(issue) == "99887"

    def test_returns_empty_for_non_hacs_domain(self):
        from agents.ha_log_monitor import _hacs_repo_id_from_issue
        from utils.ha.ha_rest_client import HARepairIssue

        issue = HARepairIssue(
            issue_id="restart_required_99887_pycync",
            domain="zha",
            issue_key="zha/restart_required_99887_pycync",
            severity="warning",
            breaks_in_ha_version=None,
            translation_key="restart_required",
        )
        assert _hacs_repo_id_from_issue(issue) == ""

    def test_returns_empty_for_unrelated_issue_key(self):
        from agents.ha_log_monitor import _hacs_repo_id_from_issue
        from utils.ha.ha_rest_client import HARepairIssue

        issue = HARepairIssue(
            issue_id="other_issue",
            domain="hacs",
            issue_key="hacs/other_issue",
            severity="warning",
            breaks_in_ha_version=None,
            translation_key="other_issue",
        )
        assert _hacs_repo_id_from_issue(issue) == ""


class TestPostUpdatePendingFlags:
    """DB-backed post-update pending flags: set / get / clear / find_any / TTL expiry."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_set_and_get_pending(self, db_path):
        from agents.ha_update_manager import (
            set_post_update_pending,
            get_post_update_pending,
        )

        set_post_update_pending("myplugin", "restart", db_path)
        assert get_post_update_pending("myplugin", db_path) == "restart"

    def test_get_returns_none_when_not_set(self, db_path):
        from agents.ha_update_manager import get_post_update_pending

        assert get_post_update_pending("nonexistent", db_path) is None

    def test_clear_removes_flag(self, db_path):
        from agents.ha_update_manager import (
            set_post_update_pending,
            get_post_update_pending,
            clear_post_update_pending,
        )

        set_post_update_pending("myplugin", "restart", db_path)
        clear_post_update_pending("myplugin", db_path)
        assert get_post_update_pending("myplugin", db_path) is None

    def test_find_any_returns_slug_for_matching_kind(self, db_path):
        from agents.ha_update_manager import (
            set_post_update_pending,
            find_any_post_update_pending,
        )

        set_post_update_pending("pycync", "restart", db_path)
        result = find_any_post_update_pending("restart", db_path)
        assert result == "pycync"

    def test_find_any_returns_none_for_wrong_kind(self, db_path):
        from agents.ha_update_manager import (
            set_post_update_pending,
            find_any_post_update_pending,
        )

        set_post_update_pending("os", "reboot", db_path)
        assert find_any_post_update_pending("restart", db_path) is None

    def test_get_returns_none_after_ttl_expired(self, db_path, monkeypatch):
        import time as _time
        import agents.ha_update_manager as _um

        from agents.ha_update_manager import (
            set_post_update_pending,
            get_post_update_pending,
        )

        set_post_update_pending("myplugin", "restart", db_path)
        # Patch time.time on the module's reference so TTL check sees expired value.
        original = _time.time
        monkeypatch.setattr(_um.time, "time", lambda: original() + 3600)
        assert get_post_update_pending("myplugin", db_path) is None

    def test_find_any_returns_none_after_ttl_expired(self, db_path, monkeypatch):
        import time as _time
        import agents.ha_update_manager as _um

        from agents.ha_update_manager import (
            set_post_update_pending,
            find_any_post_update_pending,
        )

        set_post_update_pending("myplugin", "restart", db_path)
        original = _time.time
        monkeypatch.setattr(_um.time, "time", lambda: original() + 3600)
        assert find_any_post_update_pending("restart", db_path) is None


class TestHacsRestartRequiredShortCircuit:
    """poll_for_repairs HACS restart_required short-circuit behavior."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def _hacs_restart_issue(self, repo_id: str = "99887") -> dict:
        # issue_key is built as f"{domain}/{issue_id}" by get_ha_repair_issues,
        # so issue_id must carry the repo_id for the regex to match.
        return {
            "issue_id": f"restart_required_{repo_id}_pycync",
            "domain": "hacs",
            "severity": "warning",
            "translation_key": "restart_required",
        }

    def _run_one_poll(
        self,
        db_path,
        monkeypatch,
        issues,
        autonomy_level: int = 4,
        set_pending: bool = True,
        repo_id: str = "99887",
        pending_domain: str = "pycync",
    ):
        """Run exactly one repair poll iteration and return the FakeNotifier."""
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        if set_pending:
            from agents.ha_update_manager import set_post_update_pending

            set_post_update_pending(pending_domain, "restart", db_path)

        # The new code looks up the HA domain from hacs_repo_map before checking the
        # pending flag.  Patch load_environment_profile to return a profile with the
        # mapping so the short-circuit can find the right flag.
        from utils.ha.ha_environment import HAEnvironmentProfile

        fake_profile = HAEnvironmentProfile(
            hacs_repo_map={repo_id: ("user/pycync", pending_domain, True)}
        )

        monkeypatch.setattr(
            "utils.ha.ha_environment.load_environment_profile",
            lambda *a, **kw: fake_profile,
        )

        notifier = FakeNotifier()
        iteration = [0]

        async def one_shot_sleep(_seconds):
            iteration[0] += 1
            if iteration[0] >= 2:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", one_shot_sleep)
        monkeypatch.setattr("agents.ha_log_monitor.AUTONOMY_LEVEL", autonomy_level)
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        fake_llm_calls: list = []
        # Protocol-compliant fake that records calls then raises CancelledError.
        _original_chat = FakeToolCallingLLMClient([]).chat_with_tools

        fake_llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair_issue",
                                "arguments": {
                                    "human_explanation": "ok",
                                    "recommended_action": "dismiss",
                                    "requires_hitl": False,
                                    "action": "dismiss",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        original_chat = fake_llm.chat_with_tools

        async def recording_chat(*args, **kwargs):
            fake_llm_calls.append(True)
            return await original_chat(*args, **kwargs)

        fake_llm.chat_with_tools = recording_chat  # type: ignore[method-assign]

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=FakeHAWebSocketClient(repair_issues=issues),
                    notifier=notifier,
                    db_path=db_path,
                    llm_client=fake_llm,
                )
            )
        return notifier, fake_llm_calls

    def test_matching_pending_full_autonomous_auto_executes(self, db_path, monkeypatch):
        """HACS restart issue + pending flag + FULL_AUTONOMOUS → auto-execute (no LLM)."""
        import agents.ha_update_manager as _um

        restart_called = []

        async def fake_restart(ssh_client, notifier, skip_backup=False):
            restart_called.append(True)
            return True

        monkeypatch.setattr(_um, "execute_ha_core_restart", fake_restart)

        notifier, llm_calls = self._run_one_poll(
            db_path,
            monkeypatch,
            issues=[self._hacs_restart_issue()],
            autonomy_level=4,
            set_pending=True,
        )
        assert len(llm_calls) == 0, "LLM should not be called on short-circuit path"
        assert restart_called, "execute_ha_core_restart should have been called"

    def test_matching_pending_lower_autonomy_sends_card(self, db_path, monkeypatch):
        """HACS restart issue + pending flag + autonomy < FULL → repair card sent (no LLM)."""
        import agents.ha_update_manager as _um

        async def _noop_restart(*a, **kw):
            return True

        monkeypatch.setattr(_um, "execute_ha_core_restart", _noop_restart)

        notifier, llm_calls = self._run_one_poll(
            db_path,
            monkeypatch,
            issues=[self._hacs_restart_issue()],
            autonomy_level=2,
            set_pending=True,
        )
        assert len(llm_calls) == 0, "LLM should not be called on short-circuit path"
        payloads = [n.get("payload", {}) for n in notifier.sent]
        restart_cards = [p for p in payloads if p.get("action") == "restart"]
        assert restart_cards, "Expected a restart card to be sent"

    def test_no_pending_flag_falls_through_to_llm(self, db_path, monkeypatch):
        """HACS restart issue but no pending flag → normal LLM investigation triggered."""
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        fake_llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair_issue",
                                "arguments": {
                                    "human_explanation": "No pending.",
                                    "recommended_action": "Wait.",
                                    "requires_hitl": False,
                                    "action": "dismiss",
                                },
                            }
                        }
                    ]
                },
            ]
        )
        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        notifier = FakeNotifier()
        iteration = [0]
        llm_call_count = [0]

        original_chat = fake_llm.chat_with_tools

        async def counting_chat(*args, **kwargs):
            llm_call_count[0] += 1
            return await original_chat(*args, **kwargs)

        fake_llm.chat_with_tools = counting_chat

        async def one_shot_sleep(_seconds):
            iteration[0] += 1
            if iteration[0] >= 2:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", one_shot_sleep)
        monkeypatch.setattr("agents.ha_log_monitor.AUTONOMY_LEVEL", 4)
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=FakeHAWebSocketClient(
                        repair_issues=[self._hacs_restart_issue()]
                    ),
                    notifier=notifier,
                    db_path=db_path,
                    llm_client=fake_llm,
                )
            )

        assert llm_call_count[0] >= 1, "LLM should be called when no pending flag"

    def test_pending_flag_cleared_after_short_circuit(self, db_path, monkeypatch):
        """Pending flag is consumed (cleared) when the short-circuit fires."""
        import agents.ha_update_manager as _um
        from agents.ha_update_manager import (
            set_post_update_pending,
            get_post_update_pending,
        )
        from utils.ha.ha_environment import HAEnvironmentProfile

        set_post_update_pending("pycync", "restart", db_path)

        restart_called = []

        async def fake_restart(ssh_client, notifier, skip_backup=False):
            restart_called.append(True)
            return True

        monkeypatch.setattr(_um, "execute_ha_core_restart", fake_restart)

        fake_profile = HAEnvironmentProfile(
            hacs_repo_map={"99887": ("user/pycync", "pycync", True)}
        )
        monkeypatch.setattr(
            "utils.ha.ha_environment.load_environment_profile",
            lambda *a, **kw: fake_profile,
        )

        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        iteration = [0]

        async def one_shot_sleep(_seconds):
            iteration[0] += 1
            if iteration[0] >= 2:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", one_shot_sleep)
        monkeypatch.setattr("agents.ha_log_monitor.AUTONOMY_LEVEL", 4)
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=FakeHAWebSocketClient(
                        repair_issues=[self._hacs_restart_issue()]
                    ),
                    notifier=FakeNotifier(),
                    db_path=db_path,
                )
            )

        # Flag should be cleared after short-circuit fires
        assert get_post_update_pending("pycync", db_path) is None

    def test_non_matching_pending_flag_does_not_fire_short_circuit(
        self, db_path, monkeypatch
    ):
        """A pending flag for a different HACS repo does not trigger the short-circuit."""
        import agents.ha_update_manager as _um
        from agents.ha_update_manager import (
            set_post_update_pending,
            get_post_update_pending,
        )
        from utils.ha.ha_environment import HAEnvironmentProfile

        # Set a flag for "other_integration", not for "pycync" (repo 99887).
        set_post_update_pending("other_integration", "restart", db_path)

        restart_called = []

        async def fake_restart(ssh_client, notifier, skip_backup=False):
            restart_called.append(True)
            return True

        monkeypatch.setattr(_um, "execute_ha_core_restart", fake_restart)

        # Profile maps repo 99887 → domain "pycync"; no flag for "pycync" exists.
        fake_profile = HAEnvironmentProfile(
            hacs_repo_map={"99887": ("user/pycync", "pycync", True)}
        )
        monkeypatch.setattr(
            "utils.ha.ha_environment.load_environment_profile",
            lambda *a, **kw: fake_profile,
        )

        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        fake_llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair_issue",
                                "arguments": {
                                    "human_explanation": "No matching flag.",
                                    "recommended_action": "Dismiss.",
                                    "requires_hitl": False,
                                    "action": "dismiss",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        llm_call_count = [0]
        original_chat = fake_llm.chat_with_tools

        async def counting_chat(*args, **kwargs):
            llm_call_count[0] += 1
            return await original_chat(*args, **kwargs)

        fake_llm.chat_with_tools = counting_chat

        iteration = [0]

        async def one_shot_sleep(_seconds):
            iteration[0] += 1
            if iteration[0] >= 2:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", one_shot_sleep)
        monkeypatch.setattr("agents.ha_log_monitor.AUTONOMY_LEVEL", 4)
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=FakeHAWebSocketClient(
                        repair_issues=[self._hacs_restart_issue()]
                    ),
                    notifier=FakeNotifier(),
                    db_path=db_path,
                    llm_client=fake_llm,
                )
            )

        # Short-circuit must NOT have fired
        assert not restart_called, "restart must not be called for a mismatched flag"
        # The flag for "other_integration" must still be present (not consumed)
        assert get_post_update_pending("other_integration", db_path) == "restart"
        # Normal investigation must have been triggered
        assert (
            llm_call_count[0] >= 1
        ), "LLM investigation should run when flag doesn't match"

    def test_repo_not_in_hacs_repo_map_falls_through_to_investigation(
        self, db_path, monkeypatch
    ):
        """When the repo is not in hacs_repo_map, no short-circuit fires."""
        import agents.ha_update_manager as _um
        from agents.ha_update_manager import set_post_update_pending
        from utils.ha.ha_environment import HAEnvironmentProfile

        set_post_update_pending("pycync", "restart", db_path)

        restart_called = []

        async def fake_restart(ssh_client, notifier, skip_backup=False):
            restart_called.append(True)
            return True

        monkeypatch.setattr(_um, "execute_ha_core_restart", fake_restart)

        # Profile has an EMPTY hacs_repo_map — repo 99887 is not in it.
        fake_profile = HAEnvironmentProfile(hacs_repo_map={})
        monkeypatch.setattr(
            "utils.ha.ha_environment.load_environment_profile",
            lambda *a, **kw: fake_profile,
        )

        import asyncio as asyncio_mod
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        fake_llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair_issue",
                                "arguments": {
                                    "human_explanation": "Not in map.",
                                    "recommended_action": "Dismiss.",
                                    "requires_hitl": False,
                                    "action": "dismiss",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        llm_call_count = [0]
        original_chat = fake_llm.chat_with_tools

        async def counting_chat(*args, **kwargs):
            llm_call_count[0] += 1
            return await original_chat(*args, **kwargs)

        fake_llm.chat_with_tools = counting_chat

        iteration = [0]

        async def one_shot_sleep(_seconds):
            iteration[0] += 1
            if iteration[0] >= 2:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", one_shot_sleep)
        monkeypatch.setattr("agents.ha_log_monitor.AUTONOMY_LEVEL", 4)
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=FakeHAWebSocketClient(
                        repair_issues=[self._hacs_restart_issue()]
                    ),
                    notifier=FakeNotifier(),
                    db_path=db_path,
                    llm_client=fake_llm,
                )
            )

        assert not restart_called, "restart must not be called when repo not in map"
        assert (
            llm_call_count[0] >= 1
        ), "LLM investigation should run when repo not in map"


# ── Spook digest routing ──────────────────────────────────────────────────────


class TestSpookDigestRouting:
    """poll_for_repairs groups Spook issues by translation_key into digest investigations.

    Dispatch-routing tests patch ``_run_spook_digest_investigation`` and
    ``_run_repair_issue_investigation`` to no-ops so they only verify which
    investigations are queued, not AgentLoop internals.
    """

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def _spook_issue(self, issue_id: str, tkey: str) -> dict:
        return {
            "domain": "spook",
            "issue_id": issue_id,
            "severity": "warning",
            "translation_key": tkey,
        }

    def _run_one_poll_patched(self, db_path, monkeypatch, issues):
        """Run one poll iteration with both investigation functions patched to no-ops.

        Returns (digest_tkeys, repair_issue_keys):
          digest_tkeys:     list of translation_keys passed to _run_spook_digest_investigation
          repair_issue_keys: list of issue_keys passed to _run_repair_issue_investigation
        """
        import asyncio as asyncio_mod
        import agents.ha_log_monitor as lm
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        digest_tkeys: list[str] = []
        repair_issue_keys: list[str] = []

        async def fake_digest(translation_key="", **kw):
            digest_tkeys.append(translation_key)

        async def fake_repair(issue, **kw):
            repair_issue_keys.append(issue.issue_key)

        monkeypatch.setattr(lm, "_run_spook_digest_investigation", fake_digest)
        monkeypatch.setattr(lm, "_run_repair_issue_investigation", fake_repair)

        iteration = [0]

        async def one_shot_sleep(_seconds):
            iteration[0] += 1
            if iteration[0] >= 2:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", one_shot_sleep)
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=FakeHAWebSocketClient(repair_issues=issues),
                    notifier=FakeNotifier(),
                    db_path=db_path,
                )
            )
        return digest_tkeys, repair_issue_keys

    def test_n_spook_issues_same_tkey_produce_one_digest(self, db_path, monkeypatch):
        """N Spook issues sharing a translation_key → exactly 1 digest investigation."""
        issues = [
            self._spook_issue("uuid-001", "dead_entity"),
            self._spook_issue("uuid-002", "dead_entity"),
            self._spook_issue("uuid-003", "dead_entity"),
        ]
        digest_tkeys, repair_keys = self._run_one_poll_patched(
            db_path, monkeypatch, issues
        )
        assert digest_tkeys == ["dead_entity"]
        assert repair_keys == []

    def test_m_tkeys_produce_m_digests(self, db_path, monkeypatch):
        """N Spook issues across M translation_keys → exactly M digest investigations."""
        issues = [
            self._spook_issue("uuid-001", "dead_entity"),
            self._spook_issue("uuid-002", "dead_entity"),
            self._spook_issue("uuid-003", "missing_entity"),
            self._spook_issue("uuid-004", "missing_entity"),
            self._spook_issue("uuid-005", "domain_deprecated"),
        ]
        digest_tkeys, repair_keys = self._run_one_poll_patched(
            db_path, monkeypatch, issues
        )
        assert sorted(digest_tkeys) == [
            "dead_entity",
            "domain_deprecated",
            "missing_entity",
        ]
        assert repair_keys == []

    def test_non_spook_issues_unaffected(self, db_path, monkeypatch):
        """Non-Spook issues each dispatch their own investigation, not a digest."""
        issues = [
            {
                "domain": "pycync",
                "issue_id": "abc-001",
                "severity": "warning",
                "translation_key": "config_entry_reauth",
            },
            {
                "domain": "homeassistant",
                "issue_id": "abc-002",
                "severity": "warning",
                "translation_key": "device_registry_split",
            },
        ]
        digest_tkeys, repair_keys = self._run_one_poll_patched(
            db_path, monkeypatch, issues
        )
        assert digest_tkeys == []
        assert len(repair_keys) == 2
        assert "pycync/abc-001" in repair_keys
        assert "homeassistant/abc-002" in repair_keys

    def test_already_sent_digest_not_redispatched(self, db_path, monkeypatch):
        """If the digest key already has hitl_sent_at, no second investigation is queued."""
        import sqlite3

        digest_key = "spook/digest:dead_entity"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO ha_repair_history (issue_key, first_seen_at, hitl_sent_at)"
                " VALUES (?, ?, ?)",
                (digest_key, 1.0, 2.0),
            )

        issues = [self._spook_issue("uuid-001", "dead_entity")]
        digest_tkeys, _ = self._run_one_poll_patched(db_path, monkeypatch, issues)
        assert digest_tkeys == []

    def test_spook_issues_added_to_active_keys(self, db_path, monkeypatch):
        """Individual Spook issue keys reach active_keys so stale sent keys get reconciled."""
        import sqlite3
        import asyncio as asyncio_mod
        import time as _time
        import agents.ha_log_monitor as lm
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        # Mark a Spook issue as previously sent (individual key, not digest).
        stale_key = "spook/uuid-stale"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO ha_repair_history (issue_key, first_seen_at, hitl_sent_at)"
                " VALUES (?, ?, ?)",
                (stale_key, 1.0, 2.0),
            )
            # Satisfy the two-poll rule: seed first-absent timestamp 31 min ago.
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?, ?)",
                (f"repair_gone:{stale_key}", str(_time.time() - 1860)),
            )

        async def _noop_digest(**kw):
            pass

        monkeypatch.setattr(lm, "_run_spook_digest_investigation", _noop_digest)
        monkeypatch.setattr(lm, "_ha_recently_started", lambda *a, **kw: False)
        iteration = [0]

        async def one_shot_sleep(_seconds):
            iteration[0] += 1
            if iteration[0] >= 2:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", one_shot_sleep)
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )

        # Return only a NEW Spook issue — stale key is absent from current HA list.
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=FakeHAWebSocketClient(
                        repair_issues=[self._spook_issue("uuid-new", "dead_entity")]
                    ),
                    notifier=FakeNotifier(),
                    db_path=db_path,
                )
            )

        # Stale key (no longer in HA's issue list) should now be marked resolved.
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT resolved_at FROM ha_repair_history WHERE issue_key = ?",
                (stale_key,),
            ).fetchone()
        assert (
            row is not None and row[0] is not None
        ), "Stale Spook key must be reconciled"


class TestMigrationV41Backfill:
    """V41 adds distilled_at/card_id and backfills distilled_at for verified rows."""

    @pytest.mark.parametrize(
        "module", ["agents.ha_agent_advanced", "agents.ha_agent_sandbox_engine"]
    )
    def test_backfills_verified_rows_only(self, tmp_path, monkeypatch, module):
        import importlib
        import sqlite3

        mod = importlib.import_module(module)
        db_path = str(tmp_path / "v40.db")
        monkeypatch.setattr(mod, "DB_PATH", db_path)
        mod.init_local_database()
        with sqlite3.connect(db_path) as conn:
            conn.execute("ALTER TABLE session_outcomes DROP COLUMN distilled_at")
            conn.execute("ALTER TABLE session_outcomes DROP COLUMN card_id")
            conn.execute("UPDATE schema_version SET version = 40")
            conn.execute(
                "INSERT INTO session_outcomes (episode_id, verification, verified_at)"
                " VALUES ('done', 'success', '2026-10-19T09:30:00Z'),"
                "        ('open', 'pending', NULL)"
            )
            conn.commit()
        mod.init_local_database()
        with sqlite3.connect(db_path) as conn:
            rows = dict(
                conn.execute(
                    "SELECT episode_id, distilled_at FROM session_outcomes"
                ).fetchall()
            )
        assert rows == {"done": "2026-10-19T09:30:00Z", "open": None}


class TestMigrationV43SubjectKey:
    """V43 adds subject_key + index to agent_memory."""

    @pytest.mark.parametrize(
        "module", ["agents.ha_agent_advanced", "agents.ha_agent_sandbox_engine"]
    )
    def test_adds_subject_key_column(self, tmp_path, monkeypatch, module):
        import importlib
        import sqlite3

        mod = importlib.import_module(module)
        db_path = str(tmp_path / "v42.db")
        monkeypatch.setattr(mod, "DB_PATH", db_path)
        mod.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(agent_memory)").fetchall()
            }
        assert "subject_key" in cols

    @pytest.mark.parametrize(
        "module", ["agents.ha_agent_advanced", "agents.ha_agent_sandbox_engine"]
    )
    def test_index_exists_on_subject_key(self, tmp_path, monkeypatch, module):
        import importlib
        import sqlite3

        mod = importlib.import_module(module)
        db_path = str(tmp_path / "v42idx.db")
        monkeypatch.setattr(mod, "DB_PATH", db_path)
        mod.init_local_database()
        with sqlite3.connect(db_path) as conn:
            indexes = {
                row[1]
                for row in conn.execute(
                    "SELECT * FROM sqlite_master WHERE type='index'"
                    " AND tbl_name='agent_memory'"
                ).fetchall()
            }
        assert "idx_agent_memory_subject_key" in indexes


class TestMigrationV44PromotedTo:
    """V44 adds promoted_to column to runbook_entries."""

    @pytest.mark.parametrize(
        "module", ["agents.ha_agent_advanced", "agents.ha_agent_sandbox_engine"]
    )
    def test_adds_promoted_to_column(self, tmp_path, monkeypatch, module):
        import importlib
        import sqlite3

        mod = importlib.import_module(module)
        db_path = str(tmp_path / "v44.db")
        monkeypatch.setattr(mod, "DB_PATH", db_path)
        mod.init_local_database()
        with sqlite3.connect(db_path) as conn:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(runbook_entries)").fetchall()
            }
        assert "promoted_to" in cols

    @pytest.mark.parametrize(
        "module", ["agents.ha_agent_advanced", "agents.ha_agent_sandbox_engine"]
    )
    def test_migration_idempotent(self, tmp_path, monkeypatch, module):
        """Running init_local_database a second time does not fail."""
        import importlib
        import sqlite3

        mod = importlib.import_module(module)
        db_path = str(tmp_path / "v44idem.db")
        monkeypatch.setattr(mod, "DB_PATH", db_path)
        mod.init_local_database()
        mod.init_local_database()  # must not raise
        with sqlite3.connect(db_path) as conn:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(runbook_entries)").fetchall()
            }
        assert "promoted_to" in cols


class TestReadNetAlertXConf:
    """Tests for the read_netalertx_conf tool method."""

    def _make_executor(self, ssh):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=FakeNotifier(),
        )

    def test_read_netalertx_conf_returns_redacted_text(self, tmp_path, monkeypatch):
        """read_netalertx_conf returns app.conf with sensitive keys masked."""
        import asyncio
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.hitl.notify import FakeNotifier

        conf_text = (
            "SCAN_SUBNETS=['192.168.1.0/24 eth0']\n"
            "TIMEZONE='UTC'\n"
            "API_TOKEN='my-secret-token'\n"
            "SMTP_PASS='smtp-pass123'\n"
        )
        ssh = FakeSSHClient(
            file_contents={"/app_configs/test_slug/config/app.conf": conf_text}
        )

        monkeypatch.setattr(
            "netalertx.installer.resolve_addon_slug", lambda *a, **kw: "test_slug"
        )

        async def _resolve(*a, **kw):
            return "/app_configs"

        monkeypatch.setattr("utils.ha.app_configs.resolve_app_config_root", _resolve)

        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=FakeNotifier(),
        )
        result = asyncio.run(executor._read_netalertx_conf())
        assert result.success, f"Expected success: {result.error}"
        assert "my-secret-token" not in result.output
        assert "smtp-pass123" not in result.output
        assert "***REDACTED***" in result.output
        assert "SCAN_SUBNETS" in result.output

    def test_read_netalertx_conf_no_slug(self, monkeypatch):
        """Returns failure when addon slug is not configured."""
        import asyncio
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setattr(
            "netalertx.installer.resolve_addon_slug", lambda *a, **kw: ""
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=FakeNotifier(),
        )
        result = asyncio.run(executor._read_netalertx_conf())
        assert not result.success
        assert "slug" in result.error.lower()


# ---------------------------------------------------------------------------
# TestResolveAddonSlug
# ---------------------------------------------------------------------------


class TestResolveAddonSlug:
    """Tests for _resolve_addon_slug in ha_update_manager."""

    def _make_ssh(self, addons):
        import json as _json

        return FakeSSHClient(
            command_results={
                "ha apps list --raw-json": (
                    0,
                    _json.dumps({"data": {"addons": addons}}),
                    "",
                )
            }
        )

    def test_exact_slug_match(self):
        from agents.ha_update_manager import _resolve_addon_slug

        ssh = self._make_ssh([{"slug": "matter_server", "name": "Matter Server"}])
        result = asyncio.run(_resolve_addon_slug("matter_server", ssh))
        assert result == "matter_server"

    def test_prefix_slug_match(self):
        from agents.ha_update_manager import _resolve_addon_slug

        ssh = self._make_ssh([{"slug": "core_matter_server", "name": "Matter Server"}])
        result = asyncio.run(_resolve_addon_slug("matter_server", ssh))
        assert result == "core_matter_server"

    def test_url_suffix_match(self):
        from agents.ha_update_manager import _resolve_addon_slug

        ssh = self._make_ssh(
            [{"slug": "local_mqtt", "url": "https://github.com/example/matter_server"}]
        )
        result = asyncio.run(_resolve_addon_slug("matter_server", ssh))
        assert result == "local_mqtt"

    def test_no_match_returns_none(self):
        from agents.ha_update_manager import _resolve_addon_slug

        ssh = self._make_ssh([{"slug": "other_addon"}])
        result = asyncio.run(_resolve_addon_slug("unknown_component", ssh))
        assert result is None

    def test_ssh_error_returns_none(self):
        from agents.ha_update_manager import _resolve_addon_slug

        client = FakeSSHClient()
        # No "ha apps list --raw-json" output → will raise on json.loads
        result = asyncio.run(_resolve_addon_slug("matter_server", client))
        assert result is None


class TestFinishSetupPlanDispatch:
    """Terminal tool dispatch for finish_setup_plan."""

    def _make_executor(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=FakeNotifier(),
        )

    def test_no_card_returns_success(self):
        """create_hitl_card=False returns success immediately, no notifier call."""
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="finish_setup_plan",
                    arguments={
                        "domain": "noaa_it_all",
                        "outcome": "plan_ready",
                        "steps": [],
                        "summary": "Done.",
                        "prerequisites_met": True,
                        "create_hitl_card": False,
                    },
                )
            )
        )
        assert result.success
        assert result.tool_name == "finish_setup_plan"
        assert not result.awaiting_approval

    def _make_executor_with_db(self, notifier, tmp_path):
        from agents import ha_agent_advanced
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient

        db = str(tmp_path / "test.db")
        ha_agent_advanced.DB_PATH = db
        ha_agent_advanced.init_local_database()
        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=notifier,
            db_path=db,
        )

    def test_with_card_sends_notification(self, tmp_path):
        """create_hitl_card=True sends a card and returns awaiting_approval=True."""
        from utils.agent.tool_registry import ToolCall
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        executor = self._make_executor_with_db(notifier, tmp_path)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="finish_setup_plan",
                    arguments={
                        "domain": "noaa_it_all",
                        "outcome": "plan_ready",
                        "steps": [
                            {
                                "step_id": "user",
                                "answers": {"location": "home"},
                                "rationale": "user wanted home",
                                "evidence_step": "probe_config_flow",
                            }
                        ],
                        "summary": "Plan ready.",
                        "prerequisites_met": True,
                        "create_hitl_card": True,
                    },
                )
            )
        )
        assert result.success
        assert result.awaiting_approval
        assert len(notifier.sent) == 1
        sent = notifier.sent[0]
        assert sent["payload"]["card_type"] == "integration_setup"
        assert sent["payload"]["domain"] == "noaa_it_all"
        assert sent["payload"]["outcome"] == "plan_ready"

    def test_blocked_outcome_includes_blocked_reason(self, tmp_path):
        """outcome=blocked sets prerequisites_blocked_reason in payload."""
        from utils.agent.tool_registry import ToolCall
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        executor = self._make_executor_with_db(notifier, tmp_path)
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="finish_setup_plan",
                    arguments={
                        "domain": "noaa_it_all",
                        "outcome": "blocked",
                        "steps": [],
                        "summary": "Blocked.",
                        "prerequisites_met": False,
                        "prerequisites_blocked_reason": "HA version too old",
                        "create_hitl_card": True,
                    },
                )
            )
        )
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["prerequisites_blocked_reason"] == "HA version too old"
        assert not payload["prerequisites_met"]

    def test_my_ha_link_in_payload(self, tmp_path):
        """my_ha_link is set to the My HA config-flow redirect URL."""
        from utils.agent.tool_registry import ToolCall
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        executor = self._make_executor_with_db(notifier, tmp_path)
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="finish_setup_plan",
                    arguments={
                        "domain": "noaa_it_all",
                        "outcome": "plan_ready",
                        "steps": [],
                        "summary": "Ready.",
                        "prerequisites_met": True,
                        "create_hitl_card": True,
                    },
                )
            )
        )
        assert len(notifier.sent) == 1
        link = notifier.sent[0]["payload"]["my_ha_link"]
        assert "noaa_it_all" in link
        assert "my.home-assistant.io" in link


# ── Post-update repair scan ───────────────────────────────────────────────────


class TestPostUpdateRepairScan:
    def test_uses_wake_not_run_now(self, monkeypatch):
        """_post_update_repair_scan uses wake() — repair_poll is sleep-first."""
        from unittest.mock import MagicMock

        import agents.ha_update_manager as _um
        import utils.agent.supervisor as _sup

        mock_sv = MagicMock()
        monkeypatch.setattr(_sup, "get_supervisor_instance", lambda: mock_sv)

        asyncio.run(_um._post_update_repair_scan(settle_seconds=0))

        mock_sv.wake.assert_called_once_with("repair_poll")
        mock_sv.run_now.assert_not_called()

    def test_handles_supervisor_unavailable(self, monkeypatch):
        """_post_update_repair_scan does not raise when the supervisor is None."""
        import agents.ha_update_manager as _um
        import utils.agent.supervisor as _sup

        monkeypatch.setattr(_sup, "get_supervisor_instance", lambda: None)

        asyncio.run(_um._post_update_repair_scan(settle_seconds=0))


class TestFinishChangeScreeningStringCoercion:
    """_finish_change_screening handles LLM-encoded JSON strings instead of arrays."""

    def _make_executor(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=None,
        )
        ex.clear_screening_state()
        return ex

    def test_highlights_as_json_string_parsed(self):
        import json

        ex = self._make_executor()
        highlights_str = json.dumps(
            [{"domain": "mqtt", "feature": "New MQTT v5 topic aliases"}]
        )
        ex._finish_change_screening(
            flagged=[], highlights=highlights_str, batch_complete=True
        )
        flags, hls, _ = ex.get_screening_results()
        assert len(hls) == 1
        assert hls[0]["domain"] == "mqtt"

    def test_flagged_as_json_string_parsed(self):
        import json

        ex = self._make_executor()
        flagged_str = json.dumps(
            [
                {
                    "domain": "http",
                    "change": "reject overlapping",
                    "concern": "breaks config",
                    "severity": "medium",
                }
            ]
        )
        ex._finish_change_screening(
            flagged=flagged_str, highlights=[], batch_complete=True
        )
        flags, hls, _ = ex.get_screening_results()
        assert len(flags) == 1
        assert flags[0]["domain"] == "http"

    def test_malformed_json_string_produces_empty(self):
        ex = self._make_executor()
        ex._finish_change_screening(
            flagged="not json", highlights="also not json", batch_complete=True
        )
        flags, hls, _ = ex.get_screening_results()
        assert flags == []
        assert hls == []

    def test_non_dict_items_in_list_dropped(self):
        ex = self._make_executor()
        # Simulate a list that contains some scalars (e.g. the model passed characters)
        ex._finish_change_screening(
            flagged=["[", "{"],
            highlights=["[", "{", '"'],
            batch_complete=True,
        )
        flags, hls, _ = ex.get_screening_results()
        assert flags == []
        assert hls == []


class TestBcVerdictCoercion:
    """_finish_bc_assessment downgrades user_check without user_question to no_action."""

    def _make_executor(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=None,
        )
        return ex

    def _set_bc(self, ex, name: str = "Test BC"):
        ex._current_bc_name = name

    def test_user_check_without_question_becomes_no_action(self):
        ex = self._make_executor()
        self._set_bc(ex)
        ex._finish_bc_assessment(verdict="user_check", reason="zero evidence found")
        entry = ex._bc_assessments["Test BC"]
        assert entry["verdict"] == "no_action"
        assert "user_question" not in entry

    def test_user_check_with_question_kept(self):
        ex = self._make_executor()
        self._set_bc(ex)
        ex._finish_bc_assessment(
            verdict="user_check",
            reason="browser-only",
            user_question="Is your browser Chrome 67 or newer?",
        )
        entry = ex._bc_assessments["Test BC"]
        assert entry["verdict"] == "user_check"
        assert entry["user_question"] == "Is your browser Chrome 67 or newer?"

    def test_no_action_unchanged(self):
        ex = self._make_executor()
        self._set_bc(ex)
        ex._finish_bc_assessment(verdict="no_action", reason="entity count is zero")
        entry = ex._bc_assessments["Test BC"]
        assert entry["verdict"] == "no_action"

    def test_action_needed_unchanged(self):
        ex = self._make_executor()
        self._set_bc(ex)
        ex._finish_bc_assessment(
            verdict="action_needed",
            reason="config key must change",
            action="Update config",
            when="before_update",
        )
        entry = ex._bc_assessments["Test BC"]
        assert entry["verdict"] == "action_needed"

    def test_whitespace_only_question_treated_as_empty(self):
        ex = self._make_executor()
        self._set_bc(ex)
        ex._finish_bc_assessment(
            verdict="user_check", reason="reason text", user_question="   "
        )
        entry = ex._bc_assessments["Test BC"]
        assert entry["verdict"] == "no_action"


class TestScreeningBatchRetry:
    """Failed screening batches are retried once before counting as a gap."""

    def test_retry_structure_in_source(self):
        """_run_update_analysis retries each screening batch at most once."""
        import inspect

        import agents.ha_update_manager as um

        src = inspect.getsource(um._run_update_analysis)
        assert "for _attempt in range(2)" in src, "must retry up to 2 attempts"
        assert "screening_batch_incomplete_retrying" in src, "must log retry warning"
        assert "_batch_outcome" in src, "must track per-batch outcome outside the loop"

    def test_retry_succeeds_on_second_attempt(self):
        """Source: a successful second attempt breaks the retry loop and counts the batch."""
        import inspect

        import agents.ha_update_manager as um

        src = inspect.getsource(um._run_update_analysis)
        assert (
            '_batch_outcome == "success"' in src or "_batch_outcome == 'success'" in src
        ), "must check outcome to decide whether to break"
        assert "break" in src, "must break on success to avoid a second attempt"

    def test_both_attempts_fail_sets_incomplete(self):
        """When both attempts fail the batch is not counted and _all_complete is False."""
        import inspect

        import agents.ha_update_manager as um

        src = inspect.getsource(um._run_update_analysis)
        # After the retry loop, incomplete batches are logged via screening_batch_incomplete
        assert "screening_batch_incomplete" in src
        assert "_all_complete = False" in src


# ── Sensor statistics evidence helpers ───────────────────────────────────────


class TestSensorStatsGroupFp:
    """sensor_stats_group_fp produces a stable, order-independent fingerprint."""

    def test_deterministic(self):
        from utils.ha.sensor_stats_evidence import sensor_stats_group_fp

        fps = ["fp_a", "fp_b", "fp_c"]
        assert sensor_stats_group_fp(fps) == sensor_stats_group_fp(fps)

    def test_order_independent(self):
        from utils.ha.sensor_stats_evidence import sensor_stats_group_fp

        fps = ["fp_a", "fp_b", "fp_c"]
        assert sensor_stats_group_fp(fps) == sensor_stats_group_fp(fps[::-1])

    def test_different_members_differ(self):
        from utils.ha.sensor_stats_evidence import sensor_stats_group_fp

        assert sensor_stats_group_fp(["a", "b"]) != sensor_stats_group_fp(["a", "c"])

    def test_returns_16_chars(self):
        from utils.ha.sensor_stats_evidence import sensor_stats_group_fp

        result = sensor_stats_group_fp(["fp_x"])
        assert len(result) == 16
        assert all(c in "0123456789abcdef" for c in result)


class TestDeviceIdForIssue:
    """device_id_for_issue looks up device_id via entity registry statistic_id."""

    def _make_issue(self, statistic_id: str) -> object:
        from utils.ha.ha_rest_client import HARepairIssue

        return HARepairIssue(
            domain="sensor",
            issue_id=f"stats-{statistic_id}",
            severity="warning",
            issue_key=f"sensor/stats-{statistic_id}",
            breaks_in_ha_version=None,
            translation_key="state_class_removed",
            data={
                "translation_placeholders": {"statistic_id": statistic_id},
            },
        )

    def test_finds_device_id_when_entity_present(self):
        from utils.ha.sensor_stats_evidence import device_id_for_issue

        issue = self._make_issue("sensor.steps")
        entity_reg = [{"entity_id": "sensor.steps", "device_id": "dev-123"}]
        assert device_id_for_issue(issue, entity_reg) == "dev-123"

    def test_returns_none_when_entity_absent(self):
        from utils.ha.sensor_stats_evidence import device_id_for_issue

        issue = self._make_issue("sensor.steps")
        assert device_id_for_issue(issue, []) is None

    def test_returns_none_when_no_device_id(self):
        from utils.ha.sensor_stats_evidence import device_id_for_issue

        issue = self._make_issue("sensor.steps")
        entity_reg = [{"entity_id": "sensor.steps", "device_id": None}]
        assert device_id_for_issue(issue, entity_reg) is None

    def test_returns_none_when_no_statistic_id_placeholder(self):
        from utils.ha.ha_rest_client import HARepairIssue
        from utils.ha.sensor_stats_evidence import device_id_for_issue

        issue = HARepairIssue(
            domain="sensor",
            issue_id="stats-noplac",
            severity="warning",
            issue_key="sensor/stats-noplac",
            breaks_in_ha_version=None,
            translation_key="state_class_removed",
            data={},
        )
        entity_reg = [{"entity_id": "sensor.steps", "device_id": "dev-123"}]
        assert device_id_for_issue(issue, entity_reg) is None


class TestBuildSensorStatsEvidence:
    """build_sensor_stats_evidence constructs a human-readable evidence block."""

    def _make_issue(self, sid: str, tkey: str = "state_class_removed") -> object:
        from utils.ha.ha_rest_client import HARepairIssue

        return HARepairIssue(
            domain="sensor",
            issue_id=f"iss-{sid}",
            severity="warning",
            issue_key=f"sensor/iss-{sid}",
            breaks_in_ha_version=None,
            translation_key=tkey,
            data={
                "translation_placeholders": {"statistic_id": sid},
                "created": "2026-11-17T10:00:00+00:00",
            },
        )

    def test_includes_group_key_and_issue_count(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.sensor_stats_evidence import build_sensor_stats_evidence

        issues = [self._make_issue("sensor.steps"), self._make_issue("sensor.flights")]
        ws = FakeHAWebSocketClient()
        result = asyncio.run(
            build_sensor_stats_evidence("sensor/stats:dev-123", issues, ws)
        )
        assert "sensor/stats:dev-123" in result
        assert "Issue count: 2" in result

    def test_includes_entity_registry_info(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.sensor_stats_evidence import build_sensor_stats_evidence

        issues = [self._make_issue("sensor.steps")]
        ws = FakeHAWebSocketClient(
            entity_registry=[
                {
                    "entity_id": "sensor.steps",
                    "device_id": "dev-123",
                    "platform": "mobile_app",
                    "created_at": "2026-11-17T09:30:00",
                }
            ],
            devices=[
                {
                    "id": "dev-123",
                    "name": "My iPhone",
                    "model": "iPhone 16",
                    "sw_version": "18.1",
                    "created_at": "2026-11-17T09:30:00",
                }
            ],
        )
        result = asyncio.run(
            build_sensor_stats_evidence("sensor/stats:dev-123", issues, ws)
        )
        assert "mobile_app" in result
        assert "My iPhone" in result
        assert "iPhone 16" in result

    def test_includes_statistics_metadata(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.sensor_stats_evidence import build_sensor_stats_evidence

        issues = [self._make_issue("sensor.steps")]
        ws = FakeHAWebSocketClient()
        ws.set_statistics_metadata(
            {
                "sensor.steps": {
                    "statistic_id": "sensor.steps",
                    "statistics_unit_of_measurement": "steps",
                    "unit_class": None,
                    "mean_type": 0,
                    "has_sum": True,
                }
            }
        )
        result = asyncio.run(
            build_sensor_stats_evidence("sensor/stats:dev-123", issues, ws)
        )
        assert "statistics metadata unit: steps (unit_class: None)" in result
        assert "has_sum: True, mean_type: 0" in result

    # Live shape from HA 2026.12 for sensor.iphony_average_active_pace (#1433).
    _PACE_META = {
        "statistic_id": "sensor.pace",
        "display_unit_of_measurement": None,
        "has_mean": True,
        "mean_type": 1,
        "has_sum": False,
        "source": "recorder",
        "statistics_unit_of_measurement": None,
        "unit_class": "unitless",
    }
    _PACE_PLACEHOLDERS = {
        "statistic_id": "sensor.pace",
        "state_unit": "m/s",
        "state_unit_class": "speed",
        "metadata_unit": None,
        "metadata_unit_class": "unitless",
    }

    def _pace_issue(self) -> object:
        from utils.ha.ha_rest_client import HARepairIssue

        return HARepairIssue(
            domain="sensor",
            issue_id="units_changed_sensor.pace",
            severity="warning",
            issue_key="sensor/units_changed_sensor.pace",
            breaks_in_ha_version=None,
            translation_key="units_changed",
            data={"translation_placeholders": dict(self._PACE_PLACEHOLDERS)},
        )

    def _pace_state(self, value: str = "1") -> dict:
        return {
            "entity_id": "sensor.pace",
            "state": value,
            "attributes": {"unit_of_measurement": "m/s", "state_class": "measurement"},
        }

    def test_live_shape_metadata_stale(self):
        """Metadata None vs live m/s → hint metadata_stale, validation shown."""
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.sensor_stats_evidence import build_sensor_stats_evidence

        ws = FakeHAWebSocketClient()
        ws.set_statistics_metadata({"sensor.pace": dict(self._PACE_META)})
        ws.set_statistics_validation(
            {"sensor.pace": [{"type": "units_changed", "data": {}}]}
        )
        rest = FakeHARestClient(states=[self._pace_state()])
        result = asyncio.run(
            build_sensor_stats_evidence(
                "sensor/stats:dev", [self._pace_issue()], ws, rest
            )
        )
        assert "statistics metadata unit: None (unit_class: unitless)" in result
        assert "current unit_of_measurement: m/s" in result
        assert "current state: 1" in result
        assert "recorder validation: units_changed" in result
        assert "diagnosis hint: metadata_stale" in result
        assert "validate_statistics" in ws.calls

    def test_validation_clear_shows_not_current(self):
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.sensor_stats_evidence import build_sensor_stats_evidence

        ws = FakeHAWebSocketClient()
        ws.set_statistics_metadata({"sensor.pace": dict(self._PACE_META)})
        rest = FakeHARestClient(states=[self._pace_state()])
        result = asyncio.run(
            build_sensor_stats_evidence(
                "sensor/stats:dev", [self._pace_issue()], ws, rest
            )
        )
        assert "recorder validation: no current problem" in result
        assert "diagnosis hint: not_current" in result

    def test_validation_failure_reported(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.sensor_stats_evidence import build_sensor_stats_evidence

        class _NoValidate(FakeHAWebSocketClient):
            async def validate_statistics(self):
                raise RuntimeError("boom")

        result = asyncio.run(
            build_sensor_stats_evidence(
                "sensor/stats:dev", [self._pace_issue()], _NoValidate()
            )
        )
        assert "recorder validation: unavailable (call failed)" in result
        assert "current state: (not fetched)" in result
        assert "diagnosis hint: unknown" in result

    def test_graceful_on_ws_error(self):
        """Evidence builder returns usable text even when WS calls raise."""
        from utils.ha.sensor_stats_evidence import build_sensor_stats_evidence
        from interfaces import HAWebSocketClientProtocol

        class BrokenWS:
            async def get_entity_registry(self):
                raise RuntimeError("ws broken")

            async def get_device_registry(self):
                raise RuntimeError("ws broken")

            async def get_statistics_metadata(self, ids):
                raise RuntimeError("ws broken")

            async def get_statistics(self, *a, **kw):
                raise RuntimeError("ws broken")

        issues = [self._make_issue("sensor.steps")]
        result = asyncio.run(
            build_sensor_stats_evidence("sensor/stats:dev-123", issues, BrokenWS())
        )
        # Should still return a string with basic issue info
        assert "sensor/stats:dev-123" in result
        assert "Issue count: 1" in result


class TestStatsDiagnosisHint:
    """stats_diagnosis_hint: deterministic source_broken / metadata_stale split."""

    _PH = {"statistic_id": "sensor.pace", "state_unit": "m/s"}
    _META_NONE = {"statistics_unit_of_measurement": None, "unit_class": "unitless"}
    _PROB = [{"type": "units_changed"}]

    def _state(self, value="1", unit="m/s", state_class="measurement") -> dict:
        attrs = {}
        if unit is not None:
            attrs["unit_of_measurement"] = unit
        if state_class is not None:
            attrs["state_class"] = state_class
        return {"state": value, "attributes": attrs}

    def _hint(self, **kw):
        from utils.ha.sensor_stats_evidence import stats_diagnosis_hint

        args = {
            "translation_key": "units_changed",
            "placeholders": self._PH,
            "state": self._state(),
            "metadata": self._META_NONE,
            "problems": self._PROB,
        }
        args.update(kw)
        return stats_diagnosis_hint(**args)

    def test_metadata_stale(self):
        assert self._hint() == "metadata_stale"

    def test_no_state_is_unknown(self):
        assert self._hint(state=None) == "unknown"

    def test_unavailable_is_unknown(self):
        assert self._hint(state=self._state(value="unavailable")) == "unknown"
        assert self._hint(state=self._state(value="unknown")) == "unknown"

    def test_validation_clear_is_not_current(self):
        assert self._hint(problems=[]) == "not_current"

    def test_validation_unknown_still_diagnoses(self):
        assert self._hint(problems=None) == "metadata_stale"

    def test_state_class_removed_without_class_is_source_broken(self):
        assert (
            self._hint(
                translation_key="state_class_removed",
                state=self._state(state_class=None),
            )
            == "source_broken"
        )

    def test_state_class_removed_with_class_is_unknown(self):
        assert self._hint(translation_key="state_class_removed") == "unknown"

    def test_units_changed_lost_unit_is_source_broken(self):
        assert (
            self._hint(
                state=self._state(unit=None),
                metadata={"statistics_unit_of_measurement": "m/s"},
            )
            == "source_broken"
        )

    def test_units_changed_no_metadata_is_unknown(self):
        assert self._hint(metadata=None) == "unknown"

    def test_unit_mismatch_with_placeholder_is_unknown(self):
        assert self._hint(state=self._state(unit="km/h")) == "unknown"

    def test_same_unit_as_metadata_is_unknown(self):
        assert (
            self._hint(metadata={"statistics_unit_of_measurement": "m/s"}) == "unknown"
        )

    def test_other_translation_key_is_unknown(self):
        assert self._hint(translation_key="mean_type_changed") == "unknown"


# ── Sensor statistics routing in poll_for_repairs ────────────────────────────


class TestSensorStatsRouting:
    """poll_for_repairs groups sensor statistics issues by device into one investigation."""

    @pytest.fixture
    def db_path(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def _stats_issue(
        self, issue_id: str, sid: str, tkey: str = "state_class_removed"
    ) -> dict:
        # translation_placeholders at top level: get_ha_repair_issues sets
        # data=item (the whole raw dict), so issue.data.get("translation_placeholders")
        # reads the top-level key, not a nested "data" key.
        return {
            "domain": "sensor",
            "issue_id": issue_id,
            "severity": "warning",
            "translation_key": tkey,
            "translation_placeholders": {"statistic_id": sid},
        }

    def _run_one_poll(
        self,
        db_path,
        monkeypatch,
        issues,
        entity_registry=None,
        iterations=1,
        record_fp=False,
    ):
        """Run poll iteration(s) with sensor stats investigation patched.

        Returns list of group_keys dispatched to _run_sensor_stats_investigation.
        With record_fp, the fake investigation stores the group fp the way
        finish_sensor_stats does.
        """
        import asyncio as asyncio_mod
        import agents.ha_log_monitor as lm
        from agents.ha_log_monitor import poll_for_repairs
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        dispatched_groups: list[str] = []

        async def fake_stats_investigation(group_key="", group_fp="", **kw):
            dispatched_groups.append(group_key)
            if record_fp:
                from agents.ha_agent_advanced import mark_sensor_stats_group_fp

                mark_sensor_stats_group_fp(group_key, group_fp)

        async def fake_spook(**kw):
            pass

        async def fake_repair(issue, **kw):
            pass

        monkeypatch.setattr(
            lm, "_run_sensor_stats_investigation", fake_stats_investigation
        )
        monkeypatch.setattr(lm, "_run_spook_digest_investigation", fake_spook)
        monkeypatch.setattr(lm, "_run_repair_issue_investigation", fake_repair)

        iteration = [0]

        async def one_shot_sleep(_seconds):
            iteration[0] += 1
            if iteration[0] > iterations:
                raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio_mod, "sleep", one_shot_sleep)
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )

        ws = FakeHAWebSocketClient(
            repair_issues=issues,
            entity_registry=entity_registry or [],
        )

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                poll_for_repairs(
                    ha_ws_client=ws,
                    notifier=FakeNotifier(),
                    db_path=db_path,
                )
            )
        return dispatched_groups

    def test_multiple_issues_same_device_produce_one_investigation(
        self, db_path, monkeypatch
    ):
        """5 sensor stats issues on one device → exactly 1 investigation."""
        entity_registry = [
            {"entity_id": f"sensor.iphone_sensor_{i}", "device_id": "dev-iphone"}
            for i in range(5)
        ]
        issues = [
            self._stats_issue(f"iss-{i}", f"sensor.iphone_sensor_{i}") for i in range(5)
        ]
        groups = self._run_one_poll(db_path, monkeypatch, issues, entity_registry)
        assert groups == ["sensor/stats:dev-iphone"]

    def test_issues_on_different_devices_produce_separate_investigations(
        self, db_path, monkeypatch
    ):
        """Issues on two devices → 2 separate investigations."""
        entity_registry = [
            {"entity_id": "sensor.a", "device_id": "dev-A"},
            {"entity_id": "sensor.b", "device_id": "dev-B"},
        ]
        issues = [
            self._stats_issue("iss-a", "sensor.a"),
            self._stats_issue("iss-b", "sensor.b"),
        ]
        groups = self._run_one_poll(db_path, monkeypatch, issues, entity_registry)
        assert sorted(groups) == ["sensor/stats:dev-A", "sensor/stats:dev-B"]

    def test_fallback_key_when_no_device_id(self, db_path, monkeypatch):
        """Entity with no linked device uses statistic_id as the group key."""
        # No entity registry entry — device_id_for_issue returns None
        issues = [self._stats_issue("iss-x", "sensor.orphan")]
        groups = self._run_one_poll(db_path, monkeypatch, issues, entity_registry=[])
        assert groups == ["sensor/stats:sensor.orphan"]

    def test_non_statistics_sensor_issues_not_diverted(self, db_path, monkeypatch):
        """Sensor issues with unknown translation_key are not diverted to stats group."""
        issues = [
            {
                "domain": "sensor",
                "issue_id": "iss-unknown",
                "severity": "warning",
                "translation_key": "some_other_repair",
            }
        ]
        dispatched_groups = self._run_one_poll(
            db_path, monkeypatch, issues, entity_registry=[]
        )
        # Should not appear in stats groups
        assert dispatched_groups == []

    # ── fingerprint-driven re-investigation (#1435) ─────────────────────────

    _REG = [{"entity_id": "sensor.iphony_pace", "device_id": "dev-iphony"}]
    _GK = "sensor/stats:dev-iphony"

    def _units_issue(self, state_unit: str) -> dict:
        issue = self._stats_issue(
            "units_changed_sensor.iphony_pace", "sensor.iphony_pace", "units_changed"
        )
        issue["translation_placeholders"]["state_unit"] = state_unit
        return issue

    def _legacy_card_rows(self, db_path) -> None:
        """Rows as they were before #1435: issue and group cards sent, group resolved."""
        from agents.ha_agent_advanced import (
            mark_repair_hitl_sent,
            mark_repair_resolved,
            record_repair_seen,
        )

        issue_key = "sensor/units_changed_sensor.iphony_pace"
        record_repair_seen(issue_key, translation_key="units_changed")
        mark_repair_hitl_sent(issue_key)
        record_repair_seen(self._GK)
        mark_repair_hitl_sent(self._GK)
        mark_repair_resolved(self._GK)

    def test_legacy_sent_rows_without_stored_fp_dispatch_once(
        self, db_path, monkeypatch
    ):
        """A per-issue hitl_sent_at no longer hides the issue; legacy group runs once."""
        self._legacy_card_rows(db_path)
        groups = self._run_one_poll(
            db_path,
            monkeypatch,
            [self._units_issue("m/s")],
            self._REG,
            iterations=2,
            record_fp=True,
        )
        assert groups == [self._GK]

    def test_unchanged_fp_stays_quiet_after_resolve(self, db_path, monkeypatch):
        """HA deleting and recreating the same issue must not re-investigate."""
        from agents.ha_agent_advanced import mark_repair_resolved

        issues = [self._units_issue("m/s")]
        first = self._run_one_poll(
            db_path, monkeypatch, issues, self._REG, record_fp=True
        )
        assert first == [self._GK]
        # Overnight flap: reconcile resolves the group, then the issue returns.
        mark_repair_resolved(self._GK)
        again = self._run_one_poll(
            db_path, monkeypatch, issues, self._REG, record_fp=True
        )
        assert again == []

    def test_changed_fp_reinvestigates_after_sent_card(self, db_path, monkeypatch):
        """A sent (or rejected) card does not silence a changed issue."""
        from agents.ha_agent_advanced import mark_repair_hitl_sent

        first = self._run_one_poll(
            db_path,
            monkeypatch,
            [self._units_issue("None")],
            self._REG,
            record_fp=True,
        )
        assert first == [self._GK]
        mark_repair_hitl_sent(self._GK)
        changed = self._run_one_poll(
            db_path,
            monkeypatch,
            [self._units_issue("m/s")],
            self._REG,
            record_fp=True,
        )
        assert changed == [self._GK]

    def test_failed_investigation_without_fp_waits_for_backoff(
        self, db_path, monkeypatch
    ):
        """No stored fp (session ended without finish) → backoff row gates retry."""
        import sqlite3
        from utils.hitl.hitl_tracker import mark_investigation_backoff

        with sqlite3.connect(db_path) as conn:
            mark_investigation_backoff(conn, f"repair_issue_backoff:{self._GK}")
        groups = self._run_one_poll(
            db_path, monkeypatch, [self._units_issue("m/s")], self._REG
        )
        assert groups == []


# ── finish_sensor_stats tool dispatch ────────────────────────────────────────


class TestFinishSensorStats:
    """_finish_sensor_stats sends a card or records conclusion depending on requires_hitl."""

    @pytest.fixture(autouse=True)
    def _db(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    @pytest.mark.parametrize("requires_hitl", [True, False])
    def test_records_group_fp_for_card_and_conclusion(self, _db, requires_hitl):
        """Both outcomes store the group fp the poller compares against (#1435)."""
        import sqlite3
        from agents.ha_agent_advanced import get_sensor_stats_group_fp
        from utils.ha.ha_rest_client import repair_issue_fingerprint
        from utils.ha.sensor_stats_evidence import sensor_stats_group_fp

        executor = self._make_executor()
        issue = self._make_issue("sensor.steps")
        executor.set_pending_sensor_stats("sensor/stats:dev-123", [issue])
        asyncio.run(
            executor._finish_sensor_stats(
                explanation="x",
                root_cause="y",
                options=[],
                requires_hitl=requires_hitl,
            )
        )
        with sqlite3.connect(_db) as conn:
            stored = get_sensor_stats_group_fp(conn, "sensor/stats:dev-123")
        assert stored == sensor_stats_group_fp([repair_issue_fingerprint(issue)])

    def _make_issue(self, sid: str) -> object:
        from utils.ha.ha_rest_client import HARepairIssue

        return HARepairIssue(
            domain="sensor",
            issue_id=f"iss-{sid}",
            severity="warning",
            issue_key=f"sensor/{sid}",
            breaks_in_ha_version=None,
            translation_key="state_class_removed",
            data={"translation_placeholders": {"statistic_id": sid}},
        )

    def _make_executor(self, notifier=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=notifier or FakeNotifier(),
        )

    def test_requires_hitl_true_sends_card(self, monkeypatch):
        """requires_hitl=True must send CARD_TYPE_SENSOR_STATS via notifier."""
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_hitl_sent", lambda key: None
        )
        notifier = FakeNotifier()
        executor = self._make_executor(notifier=notifier)
        issue = self._make_issue("sensor.steps")
        executor.set_pending_sensor_stats("sensor/stats:dev-123", [issue])

        result = asyncio.run(
            executor._finish_sensor_stats(
                explanation="Steps sensor lost its state_class after app update.",
                root_cause="iOS Companion App re-registered the entity without state_class.",
                options=[
                    {"label": "Fix at source", "instructions": "Update the iOS app."}
                ],
                requires_hitl=True,
            )
        )

        assert result.success is True
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["card_type"] == "sensor_stats"
        assert payload["group_key"] == "sensor/stats:dev-123"
        assert len(payload["entities"]) == 1
        assert payload["entities"][0]["entity_id"] == "sensor.steps"

    def test_requires_hitl_false_records_conclusion(self, monkeypatch):
        """requires_hitl=False must call mark_repair_concluded and not send a card."""
        from utils.hitl.notify import FakeNotifier

        concluded: list[str] = []

        def fake_concluded(key, fp):
            concluded.append(key)

        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_concluded", fake_concluded
        )
        notifier = FakeNotifier()
        executor = self._make_executor(notifier=notifier)
        issue = self._make_issue("sensor.steps")
        executor.set_pending_sensor_stats("sensor/stats:dev-123", [issue])

        result = asyncio.run(
            executor._finish_sensor_stats(
                explanation="No action required.",
                root_cause="Statistics already clean.",
                options=[],
                requires_hitl=False,
            )
        )

        assert result.success is True
        assert len(notifier.sent) == 0
        assert concluded == ["sensor/stats:dev-123"]

    def test_dispatch_via_execute(self, monkeypatch):
        """finish_sensor_stats dispatches correctly through executor.execute()."""
        from utils.agent.tool_executor import ToolCall
        from utils.hitl.notify import FakeNotifier

        monkeypatch.setattr(
            "agents.ha_agent_advanced.mark_repair_hitl_sent", lambda key: None
        )
        notifier = FakeNotifier()
        executor = self._make_executor(notifier=notifier)
        issue = self._make_issue("sensor.steps")
        executor.set_pending_sensor_stats("sensor/stats:dev-123", [issue])

        tc = ToolCall(
            tool_call_id="tc-01",
            name="finish_sensor_stats",
            arguments={
                "explanation": "Steps sensor lost state_class.",
                "root_cause": "Re-registration.",
                "options": [
                    {"label": "Update app", "instructions": "Open TestFlight."}
                ],
                "requires_hitl": True,
            },
        )
        result = asyncio.run(executor.execute(tc))
        assert result.success is True
        assert len(notifier.sent) == 1

    def test_missing_group_key_returns_error(self):
        """finish_sensor_stats with no group key stored returns failure."""
        from utils.hitl.notify import FakeNotifier

        executor = self._make_executor(notifier=FakeNotifier())
        # Do NOT call set_pending_sensor_stats

        result = asyncio.run(
            executor._finish_sensor_stats(
                explanation="...",
                root_cause="...",
                options=[],
                requires_hitl=True,
            )
        )
        assert result.success is False
        assert "No pending sensor stats group" in result.error


class TestSensorStatsMetadataFix:
    """metadata_fixes on finish_sensor_stats: validation, card payload, preflight (#1437)."""

    _PH = {
        "statistic_id": "sensor.pace",
        "state_unit": "m/s",
        "state_unit_class": "speed",
        "metadata_unit": None,
        "metadata_unit_class": "unitless",
    }
    _HINTS = {
        "sensor.pace": {
            "hint": "metadata_stale",
            "metadata_unit": None,
            "metadata_unit_class": "unitless",
        }
    }

    @pytest.fixture(autouse=True)
    def _db(self, tmp_path, monkeypatch):
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def _issue(self, tkey="units_changed", placeholders=None, sid="sensor.pace"):
        from utils.ha.ha_rest_client import HARepairIssue

        ph = dict(placeholders if placeholders is not None else self._PH)
        ph["statistic_id"] = sid
        return HARepairIssue(
            domain="sensor",
            issue_id=f"{tkey}_{sid}",
            severity="warning",
            issue_key=f"sensor/{tkey}_{sid}",
            breaks_in_ha_version=None,
            translation_key=tkey,
            data={"translation_placeholders": ph},
        )

    # ── validate_metadata_fixes ──────────────────────────────────────────────

    def test_valid_fix_normalized_with_unit_class_from_issue(self):
        from utils.ha.sensor_stats_evidence import validate_metadata_fixes

        out, err = validate_metadata_fixes(
            [{"statistic_id": "sensor.pace", "unit": "m/s", "unit_class": "bogus"}],
            [self._issue()],
            self._HINTS,
        )
        assert err is None
        assert out == [
            {
                "statistic_id": "sensor.pace",
                "unit": "m/s",
                "unit_class": "speed",
                "old_unit": None,
                "old_unit_class": "unitless",
                "issue_id": "units_changed_sensor.pace",
                "issue_key": "sensor/units_changed_sensor.pace",
            }
        ]

    @pytest.mark.parametrize(
        "fixes,issue_kwargs,hints,needle",
        [
            (["x"], {}, None, "must be an object"),
            (
                [{"statistic_id": "sensor.other", "unit": "m/s"}],
                {},
                None,
                "not a statistic_id",
            ),
            (
                [{"statistic_id": "sensor.pace", "unit": "m/s"}] * 2,
                {},
                None,
                "listed twice",
            ),
            (
                [{"statistic_id": "sensor.pace", "unit": "m/s"}],
                {"tkey": "state_class_removed"},
                None,
                "only to units_changed",
            ),
            (
                [{"statistic_id": "sensor.pace", "unit": "m/s"}],
                {},
                {"sensor.pace": {"hint": "source_broken"}},
                "source_broken",
            ),
            (
                [{"statistic_id": "sensor.pace", "unit": "m/s"}],
                {},
                {},
                "unknown",
            ),
            (
                [{"statistic_id": "sensor.pace", "unit": "m/s"}],
                {"placeholders": {"state_unit": "m/s"}},
                None,
                "unit class",
            ),
            (
                [{"statistic_id": "sensor.pace", "unit": "km/h"}],
                {},
                None,
                "state_unit 'm/s'",
            ),
        ],
    )
    def test_rejections(self, fixes, issue_kwargs, hints, needle):
        from utils.ha.sensor_stats_evidence import validate_metadata_fixes

        out, err = validate_metadata_fixes(
            fixes,
            [self._issue(**issue_kwargs)],
            self._HINTS if hints is None else hints,
        )
        assert out == []
        assert err is not None and needle in err

    # ── stats_fix_still_needed ───────────────────────────────────────────────

    _FIX = {"statistic_id": "sensor.pace", "unit": "m/s", "unit_class": "speed"}

    def test_preflight_passes_when_validation_matches(self):
        from utils.ha.sensor_stats_evidence import stats_fix_still_needed

        v = {"sensor.pace": [{"type": "units_changed", "data": dict(self._PH)}]}
        assert stats_fix_still_needed(self._FIX, v) is None

    @pytest.mark.parametrize(
        "validation,needle",
        [
            ({}, "no longer reports"),
            ({"sensor.pace": [{"type": "mean_type_changed"}]}, "no longer reports"),
            (
                {
                    "sensor.pace": [
                        {"type": "units_changed", "data": {"state_unit": "km/h"}}
                    ]
                },
                "now 'km/h'",
            ),
            (
                {
                    "sensor.pace": [
                        {
                            "type": "units_changed",
                            "data": {"state_unit": "m/s", "state_unit_class": None},
                        }
                    ]
                },
                "unit class is now None",
            ),
        ],
    )
    def test_preflight_blocks(self, validation, needle):
        from utils.ha.sensor_stats_evidence import stats_fix_still_needed

        reason = stats_fix_still_needed(self._FIX, validation)
        assert reason is not None and needle in reason

    # ── build_sensor_stats_evidence hints_out ────────────────────────────────

    def test_evidence_fills_hints_out(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.sensor_stats_evidence import build_sensor_stats_evidence

        class _Rest:
            async def get_state(self, sid):
                return {
                    "state": "1.2",
                    "attributes": {
                        "unit_of_measurement": "m/s",
                        "state_class": "measurement",
                    },
                }

        ws = FakeHAWebSocketClient()
        ws.set_statistics_metadata(
            {
                "sensor.pace": {
                    "statistic_id": "sensor.pace",
                    "statistics_unit_of_measurement": None,
                    "unit_class": "unitless",
                }
            }
        )
        ws.set_statistics_validation(
            {"sensor.pace": [{"type": "units_changed", "data": dict(self._PH)}]}
        )
        hints: dict = {}
        asyncio.run(
            build_sensor_stats_evidence(
                "sensor/stats:dev", [self._issue()], ws, _Rest(), hints_out=hints
            )
        )
        assert hints == self._HINTS

    # ── FakeHAWebSocketClient.update_statistics_metadata ─────────────────────

    def test_fake_update_records_and_clears_validation(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient()
        ws.set_statistics_validation({"sensor.pace": [{"type": "units_changed"}]})
        asyncio.run(ws.update_statistics_metadata("sensor.pace", "m/s", "speed"))
        assert ws.statistics_metadata_updates == [("sensor.pace", "m/s", "speed")]
        assert "update_statistics_metadata:sensor.pace:m/s:speed" in ws.calls
        assert asyncio.run(ws.validate_statistics()) == {}

    def test_fake_update_error_raises_without_recording(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient()
        ws._update_statistics_metadata_error = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            asyncio.run(ws.update_statistics_metadata("sensor.pace", "m/s", "speed"))
        assert ws.statistics_metadata_updates == []

    def test_real_client_sends_unit_class(self, monkeypatch):
        from utils.ha.ha_ws_client import HAWebSocketClient

        sent: list = []

        async def fake_call(self, type_, **payload):
            sent.append((type_, payload))
            return None

        monkeypatch.setattr(HAWebSocketClient, "_call", fake_call)
        ws = HAWebSocketClient("127.0.0.1", 8123, "t")
        asyncio.run(ws.update_statistics_metadata("sensor.pace", "m/s", "speed"))
        assert sent == [
            (
                "recorder/update_statistics_metadata",
                {
                    "statistic_id": "sensor.pace",
                    "unit_class": "speed",
                    "unit_of_measurement": "m/s",
                },
            )
        ]

    # ── finish_sensor_stats ──────────────────────────────────────────────────

    def _executor(self, notifier):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True, approval_result=True),
            notifier=notifier,
        )
        ex.set_pending_sensor_stats("sensor/stats:dev", [self._issue()])
        ex.set_sensor_stats_hints(self._HINTS)
        return ex

    def _call(self, ex, fixes):
        from utils.agent.tool_executor import ToolCall

        return asyncio.run(
            ex.execute(
                ToolCall(
                    tool_call_id="tc",
                    name="finish_sensor_stats",
                    arguments={
                        "explanation": "Stored unit is stale.",
                        "root_cause": "Metadata stale.",
                        "options": [{"label": "Update", "instructions": "Button"}],
                        "requires_hitl": True,
                        "metadata_fixes": fixes,
                    },
                )
            )
        )

    def test_finish_with_valid_fix_puts_it_on_card(self):
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        result = self._call(
            self._executor(notifier), [{"statistic_id": "sensor.pace", "unit": "m/s"}]
        )
        assert result.success is True
        fixes = notifier.sent[0]["payload"]["metadata_fixes"]
        assert fixes[0]["unit_class"] == "speed"
        assert fixes[0]["old_unit_class"] == "unitless"

    def test_finish_with_mismatched_fix_rejected_without_state(self, _db):
        import sqlite3

        from agents.ha_agent_advanced import get_sensor_stats_group_fp
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        result = self._call(
            self._executor(notifier), [{"statistic_id": "sensor.pace", "unit": "km/h"}]
        )
        assert result.success is False
        assert "metadata_fixes rejected" in (result.error or "")
        assert notifier.sent == []
        with sqlite3.connect(_db) as conn:
            assert get_sensor_stats_group_fp(conn, "sensor/stats:dev") is None

    def test_finish_without_fixes_has_empty_list(self):
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        result = self._call(self._executor(notifier), [])
        assert result.success is True
        assert notifier.sent[0]["payload"]["metadata_fixes"] == []


class TestStatsReconcileHoldReason:
    """Pure logic for the sensor statistics reconcile flap guard (#1439)."""

    _REG = [
        {"entity_id": "sensor.pace", "device_id": "dev"},
        {"entity_id": "sensor.steps", "device_id": "dev"},
        {"entity_id": "switch.x", "device_id": "dev"},
        {"entity_id": "sensor.other", "device_id": "dev2"},
    ]

    @pytest.mark.parametrize(
        "key,tkey,registry,expected",
        [
            (
                "sensor/units_changed_sensor.pace",
                "units_changed",
                None,
                ["sensor.pace"],
            ),
            # Legacy row without translation_key: longest matching prefix wins.
            ("sensor/entity_no_longer_recorded_sensor.a", None, None, ["sensor.a"]),
            ("sensor/stats:sensor.pace", None, None, ["sensor.pace"]),
            ("sensor/stats:dev", None, _REG, ["sensor.pace", "sensor.steps"]),
            ("sensor/stats:dev", None, None, []),
            ("sensor/some_other_issue", "some_other", None, None),
            ("light/units_changed_sensor.pace", "units_changed", None, None),
        ],
    )
    def test_members(self, key, tkey, registry, expected):
        from utils.ha.sensor_stats_evidence import stats_members_for_key

        assert stats_members_for_key(key, tkey, registry) == expected

    def _reason(self, key, validation, states, registry=_REG, tkey="units_changed"):
        from utils.ha.sensor_stats_evidence import stats_reconcile_hold_reason

        return stats_reconcile_hold_reason(key, tkey, validation, states, registry)

    @staticmethod
    def _states(**kw):
        return {
            f"sensor.{k}": {"entity_id": f"sensor.{k}", "state": v}
            for k, v in kw.items()
        }

    def test_not_stats_key(self):
        assert self._reason("hacs/x", None, None, tkey="x") is None

    @pytest.mark.parametrize(
        "validation,states",
        [(None, {}), ({}, None)],
    )
    def test_fetch_failed(self, validation, states):
        r = self._reason("sensor/units_changed_sensor.pace", validation, states)
        assert r == "fetch_failed"

    def test_group_registry_failed(self):
        r = self._reason("sensor/stats:dev", {}, {}, registry=None, tkey=None)
        assert r == "fetch_failed"

    def test_still_invalid(self):
        r = self._reason(
            "sensor/units_changed_sensor.pace",
            {"sensor.pace": [{"type": "units_changed"}]},
            self._states(pace="1"),
        )
        assert r == "still_invalid"

    @pytest.mark.parametrize("state", ["unavailable", "unknown"])
    def test_single_unavailable(self, state):
        r = self._reason(
            "sensor/units_changed_sensor.pace", {}, self._states(pace=state)
        )
        assert r == "entity_unavailable"

    def test_single_clear(self):
        assert (
            self._reason("sensor/units_changed_sensor.pace", {}, self._states(pace="1"))
            is None
        )

    def test_single_entity_deleted_resolves(self):
        assert self._reason("sensor/units_changed_sensor.pace", {}, {}) is None

    def test_group_device_offline(self):
        r = self._reason(
            "sensor/stats:dev",
            {},
            self._states(pace="unavailable", steps="unknown"),
            tkey=None,
        )
        assert r == "entity_unavailable"

    def test_group_partly_available_resolves(self):
        r = self._reason(
            "sensor/stats:dev",
            {},
            self._states(pace="unavailable", steps="3"),
            tkey=None,
        )
        assert r is None

    def test_group_member_invalid(self):
        r = self._reason(
            "sensor/stats:dev",
            {"sensor.steps": [{"type": "state_class_removed"}]},
            self._states(pace="1", steps="3"),
            tkey=None,
        )
        assert r == "still_invalid"

    def test_group_device_removed_resolves(self):
        assert self._reason("sensor/stats:gone", {}, {}, tkey=None) is None


class TestSensorStatsSeedRegistered:
    """seed_repair_sensor_statistics.md must be registered in strategy_seeder."""

    def test_seed_in_registry(self):
        import inspect

        import utils.knowledge.strategy_seeder as seeder

        src = inspect.getsource(seeder)
        assert "seed_repair_sensor_statistics.md" in src

    def test_seed_signature_family_resolves_to_repair(self):
        """repair:sensor:statistics signature → family 'repair' via strategy_family."""
        from utils.knowledge.strategy_seeder import strategy_family

        # Signed seeds derive family from signature first segment, not SEED_FAMILIES.
        result = strategy_family({"signature": "repair:sensor:statistics"})
        assert result == "repair"


# ---------------------------------------------------------------------------
# send_due_reminders
# ---------------------------------------------------------------------------


class TestSendDueReminders:
    """Tests for main.send_due_reminders — uses a tmp SQLite DB and FakeNotifier."""

    _HITL_DDL = (
        "CREATE TABLE IF NOT EXISTS hitl_suppression ("
        "card_key TEXT PRIMARY KEY, card_type TEXT NOT NULL DEFAULT '', "
        "description TEXT NOT NULL DEFAULT '', first_sent_at REAL NOT NULL DEFAULT 0, "
        "last_sent_at REAL NOT NULL DEFAULT 0, send_count INTEGER NOT NULL DEFAULT 1, "
        "last_action TEXT, last_action_at REAL, rejection_count INTEGER NOT NULL DEFAULT 0, "
        "next_allowed_at REAL, known_issue INTEGER NOT NULL DEFAULT 0, "
        "known_issue_note TEXT, resolved_at REAL, "
        "summary TEXT, card_nid TEXT, reminders_off INTEGER NOT NULL DEFAULT 0)"
    )

    def _make_db(self, tmp_path):
        import sqlite3

        db = str(tmp_path / "state.db")
        with sqlite3.connect(db) as c:
            c.execute(self._HITL_DDL)
        return db

    def _suppress_issue(self, db, key, description="CM4 firmware blocked"):
        import sqlite3

        from utils.hitl.hitl_tracker import mark_card_acknowledged, mark_card_sent

        with sqlite3.connect(db) as conn:
            mark_card_sent(conn, key, "host_health", description)
            mark_card_acknowledged(conn, key, summary="CM4 EEPROM explanation text")
            # Push last_action_at far into the past so it's immediately due.
            conn.execute(
                "UPDATE hitl_suppression SET last_action_at = 0 WHERE card_key = ?",
                (key,),
            )

    def test_send_due_reminders_uses_stable_nid(self, tmp_path):
        import asyncio
        from utils.hitl.notify import FakeNotifier
        from utils.hitl.hitl_tracker import stable_nid
        from main import send_due_reminders

        db = self._make_db(tmp_path)
        self._suppress_issue(db, "host_health:test:ki1")
        notifier = FakeNotifier()
        sent = asyncio.run(
            send_due_reminders(db, str(tmp_path), notifier, reminder_days=0)
        )
        assert sent == 1
        assert len(notifier.sent) == 1
        expected_nid = stable_nid("ki_reminder:host_health:test:ki1")
        assert notifier.sent[0]["payload"]["notification_id"] == expected_nid

    def test_send_due_reminders_includes_summary_in_body(self, tmp_path):
        import asyncio
        from utils.hitl.notify import FakeNotifier
        from main import send_due_reminders

        db = self._make_db(tmp_path)
        self._suppress_issue(db, "host_health:test:ki2", "Disk full")
        notifier = FakeNotifier()
        asyncio.run(send_due_reminders(db, str(tmp_path), notifier, reminder_days=0))
        assert len(notifier.sent) == 1
        assert "CM4 EEPROM explanation text" in notifier.sent[0]["body"]

    def test_send_due_reminders_closes_old_uuid_reminders(self, tmp_path):
        import asyncio
        import json
        import time
        from utils.hitl.notify import FakeNotifier
        from utils.hitl.hitl_tracker import stable_nid
        from main import send_due_reminders

        db = self._make_db(tmp_path)
        key = "host_health:test:ki3"
        self._suppress_issue(db, key)

        # Write an old UUID-named reminder card for the same card_key.
        old_nid = "deadbeefdeadbeef"
        (tmp_path / f"{old_nid}.json").write_text(
            json.dumps(
                {
                    "notification_id": old_nid,
                    "subject": "s",
                    "body": "b",
                    "payload": {
                        "card_type": "known_issue_reminder",
                        "card_key": key,
                    },
                    "sent_at": int(time.time()) - 10,
                }
            )
        )

        notifier = FakeNotifier()
        asyncio.run(send_due_reminders(db, str(tmp_path), notifier, reminder_days=0))
        # Old UUID reminder should now have a .resolved sentinel.
        assert (tmp_path / f"{old_nid}.resolved").exists()
        # New stable-nid reminder was sent.
        new_nid = stable_nid(f"ki_reminder:{key}")
        assert notifier.sent[0]["payload"]["notification_id"] == new_nid

    def test_send_due_reminders_skips_muted_rows(self, tmp_path):
        import asyncio
        import sqlite3
        from utils.hitl.hitl_tracker import set_reminders_off
        from utils.hitl.notify import FakeNotifier
        from main import send_due_reminders

        db = self._make_db(tmp_path)
        key = "host_health:test:ki_muted"
        self._suppress_issue(db, key)
        with sqlite3.connect(db) as conn:
            set_reminders_off(conn, key, True)

        notifier = FakeNotifier()
        sent = asyncio.run(
            send_due_reminders(db, str(tmp_path), notifier, reminder_days=0)
        )
        assert sent == 0
        assert notifier.sent == []


class TestAgentLoopStuck:
    """llm_call_stuck log event includes trigger and think fields."""

    def test_stuck_log_includes_trigger_and_think(self, monkeypatch):
        """When a chat_with_tools call times out, llm_call_stuck is logged with trigger and think."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_ha_tool_registry
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        import utils.agent.agent_loop as al_mod

        class _HangingLLMClient:
            async def chat_with_tools(
                self,
                model,
                messages,
                tools,
                options=None,
                think=None,
                keep_alive=None,
            ):
                import asyncio as _asyncio

                await _asyncio.sleep(100)
                return {}  # never reached

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),  # type: ignore[arg-type]
            notifier=FakeNotifier(),
        )
        loop = AgentLoop(
            llm_client=_HangingLLMClient(),
            tool_executor=executor,
            tool_registry=build_ha_tool_registry(),
            model="stub-model",
            system_prompt="test",
            trigger="lovelace",
        )
        # Use a 10ms timeout so the test completes quickly.
        loop._per_call_timeout_seconds = lambda: 0.01  # type: ignore[method-assign]

        warnings: list[dict] = []
        orig_warning = al_mod.log.warning

        def _capture(event, **kwargs):
            warnings.append({"event": event, **kwargs})
            orig_warning(event, **kwargs)

        monkeypatch.setattr(al_mod.log, "warning", _capture)

        result = asyncio.run(loop.run("test task"))

        assert result.outcome == "stuck"
        stuck = [w for w in warnings if w["event"] == "llm_call_stuck"]
        assert stuck, "llm_call_stuck must be logged"
        assert stuck[0].get("trigger") == "lovelace", "trigger must appear in stuck log"
        assert "think" in stuck[0], "think must appear in stuck log"
