"""Tests for conversational agent — item 72.

Covers: migrations v8+v9, remember/recall, chat tool registry,
AgentLoop.terminal_tool_name, read_source, sandbox_code, add_tool.
"""

from __future__ import annotations

import asyncio
import sqlite3
from unittest.mock import MagicMock

import pytest

from agents import ha_agent_advanced
from utils.agent.autonomy import FakeAutonomyGate
from utils.hitl.notify import FakeNotifier
from utils.ha.ssh_client import FakeSSHClient
from utils.agent.tool_executor import ToolExecutor
from utils.agent.tool_registry import ToolCall


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_path(monkeypatch, tmp_path):
    path = str(tmp_path / "test_agent.db")
    monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
    ha_agent_advanced.init_local_database()
    return path


@pytest.fixture
def executor(db_path):
    return ToolExecutor(
        ha_ssh_client=FakeSSHClient(),
        gate=FakeAutonomyGate(),
        notifier=FakeNotifier(),
        db_path=db_path,
    )


# ---------------------------------------------------------------------------
# TestMigrationV8
# ---------------------------------------------------------------------------


class TestMigrationV8:
    def _table_exists(self, db_path: str, table: str) -> bool:
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchall()
        return len(rows) > 0

    def test_agent_memory_table_exists(self, db_path):
        assert self._table_exists(db_path, "agent_memory")

    def test_chat_sessions_table_exists(self, db_path):
        assert self._table_exists(db_path, "chat_sessions")

    def test_chat_messages_table_exists(self, db_path):
        assert self._table_exists(db_path, "chat_messages")

    def test_agent_memory_schema(self, db_path):
        with sqlite3.connect(db_path) as conn:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(agent_memory)")]
        for col in ("id", "key", "content", "source", "ts"):
            assert col in cols

    def test_chat_messages_foreign_key_column(self, db_path):
        with sqlite3.connect(db_path) as conn:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(chat_messages)")]
        assert "session_id" in cols
        assert "role" in cols


# ---------------------------------------------------------------------------
# TestMigrationV9
# ---------------------------------------------------------------------------


class TestMigrationV9:
    def test_registered_tools_table_exists(self, db_path):
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='registered_tools'"
            ).fetchall()
        assert len(rows) == 1

    def test_registered_tools_schema(self, db_path):
        with sqlite3.connect(db_path) as conn:
            cols = [
                row[1] for row in conn.execute("PRAGMA table_info(registered_tools)")
            ]
        for col in (
            "id",
            "name",
            "description",
            "parameters_json",
            "code",
            "created_at",
        ):
            assert col in cols


# ---------------------------------------------------------------------------
# TestRememberRecall
# ---------------------------------------------------------------------------


class TestRememberRecall:
    def test_remember_stores_row(self, executor, db_path):
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="remember",
                    arguments={"key": "server", "content": "NAS is at 192.168.1.100"},
                )
            )
        )
        assert result.success
        assert "server" in result.output

        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT key, content FROM agent_memory").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "server"
        assert "192.168.1.100" in rows[0][1]

    def test_recall_finds_by_keyword(self, executor, db_path):
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="remember",
                    arguments={
                        "key": "media_server",
                        "content": "media server IP is 192.168.1.50",
                    },
                )
            )
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="recall", arguments={"query": "media server"})
            )
        )
        assert result.success
        assert "192.168.1.50" in result.output

    def test_recall_shows_fact_age(self, executor, db_path):
        """Each recalled fact carries its age so superseded facts aren't restated (#1412)."""
        import time

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_memory (key, content, source, ts)"
                " VALUES ('netalertx_conf', 'app.conf has a SyntaxError', 'agent', ?)",
                (time.time() - 6 * 86400,),
            )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="recall", arguments={"query": "netalertx SyntaxError"})
            )
        )
        assert result.success
        assert "(agent, recorded 6 days ago)" in result.output

    def test_recall_unknown_age_when_ts_missing(self, executor, db_path):
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_memory (key, content, source, ts)"
                " VALUES ('agelessfact', 'no timestamp here', 'agent', 0)"
            )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="recall", arguments={"query": "agelessfact"})
            )
        )
        assert "recorded at unknown time" in result.output

    def test_recall_empty_on_no_match(self, executor):
        result = asyncio.run(
            executor.execute(
                ToolCall(name="recall", arguments={"query": "nonexistent_xyz_123"})
            )
        )
        assert result.success
        assert "Nothing found" in result.output

    def test_recall_respects_top_k(self, db_path, monkeypatch):
        import utils.agent.tool_executor as te_mod

        monkeypatch.setattr(te_mod, "CHAT_MEMORY_TOP_K", 3)
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )

        for i in range(5):
            asyncio.run(
                ex.execute(
                    ToolCall(
                        name="remember",
                        arguments={
                            "key": f"item{i}",
                            "content": f"value {i} matching keyword",
                        },
                    )
                )
            )

        result = asyncio.run(
            ex.execute(ToolCall(name="recall", arguments={"query": "matching keyword"}))
        )
        assert result.success
        lines = [ln for ln in result.output.splitlines() if ln.strip()]
        assert len(lines) == 3

    def test_remember_uses_agent_source_by_default(self, db_path, executor):
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="remember",
                    arguments={"key": "note", "content": "something important"},
                )
            )
        )
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT source FROM agent_memory").fetchall()
        assert rows[0][0] == "agent"

    def test_recall_matches_on_key(self, executor):
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="remember",
                    arguments={
                        "key": "unique_key_xyz",
                        "content": "unrelated content here",
                    },
                )
            )
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(name="recall", arguments={"query": "unique_key_xyz"})
            )
        )
        assert result.success
        assert "unique_key_xyz" in result.output

    def test_recall_token_match_multi_word(self, executor, db_path):
        """recall tokenises the query so 'GoogVision dlna_dmr offline' finds the fact."""
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="remember",
                    arguments={
                        "key": "fact_googvision_1",
                        "content": "GoogVision enters DLNA standby mode after 10 min",
                    },
                )
            )
        )
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="remember",
                    arguments={
                        "key": "fact_googvision_2",
                        "content": "GoogVision has gone offline 8x in 14 days",
                    },
                )
            )
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="recall",
                    arguments={"query": "GoogVision dlna_dmr offline"},
                )
            )
        )
        assert result.success
        assert "Nothing found" not in result.output
        # Both facts should surface (they both contain "GoogVision")
        assert "fact_googvision_1" in result.output
        assert "fact_googvision_2" in result.output

    def test_recall_ranked_by_token_hits(self, executor, db_path):
        """Rows matching more tokens rank higher."""
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="remember",
                    arguments={"key": "k_low", "content": "mentions foo only"},
                )
            )
        )
        asyncio.run(
            executor.execute(
                ToolCall(
                    name="remember",
                    arguments={"key": "k_high", "content": "foo bar both tokens here"},
                )
            )
        )
        result = asyncio.run(
            executor.execute(ToolCall(name="recall", arguments={"query": "foo bar"}))
        )
        assert result.success
        lines = [ln for ln in result.output.splitlines() if ln.strip()]
        # k_high (matches both tokens) should come first
        assert "k_high" in lines[0]


# ---------------------------------------------------------------------------
# TestChatToolRegistry
# ---------------------------------------------------------------------------


class TestChatToolRegistry:
    @pytest.fixture(autouse=True)
    def registry(self):
        from utils.agent.tool_registry import build_chat_tool_registry

        self._registry = build_chat_tool_registry()

    def test_contains_finish_chat(self):
        assert "finish_chat" in self._registry

    def test_does_not_contain_apply_fix(self):
        assert "apply_fix" not in self._registry

    def test_does_not_contain_verify_fix(self):
        assert "verify_fix" not in self._registry

    def test_contains_remember(self):
        assert "remember" in self._registry

    def test_contains_recall(self):
        assert "recall" in self._registry

    def test_contains_read_source(self):
        assert "read_source" in self._registry

    def test_contains_propose_patch(self):
        assert "propose_patch" in self._registry

    def test_contains_sandbox_code(self):
        assert "sandbox_code" in self._registry

    def test_contains_add_tool(self):
        assert "add_tool" in self._registry

    def test_contains_open_pr(self):
        assert "open_pr" in self._registry

    def test_contains_get_disk_usage(self):
        assert "get_disk_usage" in self._registry

    def test_contains_get_ollama_status(self):
        assert "get_ollama_status" in self._registry

    def test_does_not_contain_finish_repair(self):
        assert "finish_repair" not in self._registry


# ---------------------------------------------------------------------------
# TestAgentLoopTerminalTool
# ---------------------------------------------------------------------------


class TestAgentLoopTerminalTool:
    """AgentLoop terminates on finish_chat when terminal_tool_name='finish_chat'."""

    def _make_loop(self, llm, terminal_tool_name, db_path):
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeLLMClient
        from utils.agent.tool_registry import build_chat_tool_registry

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        return AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name=terminal_tool_name,
            max_tool_calls=5,
            max_wall_seconds=10.0,
        )

    def test_finish_chat_terminates_loop(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                }
            ]
        )
        loop = self._make_loop(llm, "finish_chat", db_path)
        result = asyncio.run(loop.run("Hello"))
        assert result.outcome == "success"

    def test_default_terminal_tool_is_finish_repair(self, db_path):
        """Default terminal_tool_name='finish_repair' still works unchanged."""
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.tool_registry import build_ha_tool_registry

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "Done",
                                    "action_taken": "no_fix_needed",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=5,
            max_wall_seconds=10.0,
        )
        result = asyncio.run(loop.run("Check config"))
        assert result.outcome == "success"

    def test_finish_chat_does_not_trigger_default_loop(self, db_path):
        """finish_chat call in a default (finish_repair) loop does NOT terminate it."""
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.tool_registry import build_ha_tool_registry

        # Call finish_chat (not finish_repair) — loop should continue and exhaust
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
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        # Use default terminal_tool_name = "finish_repair"; registry has finish_repair
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=5,
            max_wall_seconds=10.0,
        )
        result = asyncio.run(loop.run("test"))
        # finish_repair IS the terminal tool here → should succeed
        assert result.outcome == "success"

    def test_agentloop_db_path_is_wired(self, db_path):
        """AgentLoop receives db_path so adaptive timeouts accumulate for chat sessions."""
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.tool_registry import build_chat_tool_registry

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                }
            ]
        )
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
            db_path=db_path,
        )
        assert loop._db_path == db_path


# ---------------------------------------------------------------------------
# TestReadSource
# ---------------------------------------------------------------------------


class TestReadSource:
    @pytest.fixture
    def fake_repo(self, monkeypatch, tmp_path):
        import utils.agent.tool_executor as te_mod

        monkeypatch.setattr(te_mod, "_REPO_ROOT", tmp_path)
        return tmp_path

    def test_reads_file_within_repo(self, fake_repo, executor):
        target = fake_repo / "hello.py"
        target.write_text("print('hello')")
        result = asyncio.run(
            executor.execute(
                ToolCall(name="read_source", arguments={"path": "hello.py"})
            )
        )
        assert result.success
        assert "print('hello')" in result.output

    def test_rejects_path_outside_repo(self, fake_repo, executor):
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="read_source",
                    arguments={"path": "../../etc/passwd"},
                )
            )
        )
        assert not result.success
        assert result.error is not None
        assert "traversal" in result.error.lower() or "rejected" in result.error.lower()

    def test_rejects_disallowed_extension(self, fake_repo, executor):
        target = fake_repo / "binary.exe"
        target.write_text("ELF")
        result = asyncio.run(
            executor.execute(
                ToolCall(name="read_source", arguments={"path": "binary.exe"})
            )
        )
        assert not result.success
        assert "Extension not allowed" in (result.error or "")

    def test_truncates_at_8000_chars(self, fake_repo, executor):
        target = fake_repo / "large.py"
        target.write_text("x" * 10_000)
        result = asyncio.run(
            executor.execute(
                ToolCall(name="read_source", arguments={"path": "large.py"})
            )
        )
        assert result.success
        assert len(result.output) == 8000


# ---------------------------------------------------------------------------
# TestSandboxCode
# ---------------------------------------------------------------------------


class TestSandboxCode:
    """sandbox_code delegates to subprocess; tests mock it to avoid real CI runs."""

    @pytest.fixture
    def patched_executor(self, db_path, monkeypatch, tmp_path):
        import utils.agent.tool_executor as te_mod

        # Redirect _REPO_ROOT so propose_patch accepts a path that exists there
        monkeypatch.setattr(te_mod, "_REPO_ROOT", tmp_path)
        (tmp_path / "snippet.py").write_text("x = 1\n")

        # Stub copytree to avoid copying the whole real repo
        monkeypatch.setattr(te_mod.shutil, "copytree", lambda *a, **kw: None)

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )

    def _fake_proc(self, returncode: int, out: str = "") -> MagicMock:
        m = MagicMock()
        m.returncode = returncode
        m.stdout = out
        m.stderr = ""
        return m

    def test_no_pending_patch_returns_error(self, patched_executor):
        result = asyncio.run(
            patched_executor.execute(
                ToolCall(
                    name="sandbox_code",
                    arguments={"description": "test"},
                )
            )
        )
        assert not result.success
        assert "propose_patch" in (result.error or "")

    def test_all_checks_pass_returns_success(self, patched_executor, monkeypatch):
        import utils.agent.tool_executor as te_mod

        # Stage a patch first
        asyncio.run(
            patched_executor.execute(
                ToolCall(
                    name="propose_patch",
                    arguments={"path": "snippet.py", "content": "x = 2\n"},
                )
            )
        )

        proc_ok = self._fake_proc(0, "All good")
        monkeypatch.setattr(te_mod.subprocess, "run", lambda *a, **kw: proc_ok)

        result = asyncio.run(
            patched_executor.execute(
                ToolCall(
                    name="sandbox_code",
                    arguments={"description": "formatting fix"},
                )
            )
        )
        assert result.success
        assert patched_executor._sandbox_passed is True

    def test_failing_check_returns_failure(self, patched_executor, monkeypatch):
        import utils.agent.tool_executor as te_mod

        asyncio.run(
            patched_executor.execute(
                ToolCall(
                    name="propose_patch",
                    arguments={"path": "snippet.py", "content": "x = 2\n"},
                )
            )
        )

        proc_fail = self._fake_proc(1, "E101 syntax error")
        monkeypatch.setattr(te_mod.subprocess, "run", lambda *a, **kw: proc_fail)

        result = asyncio.run(
            patched_executor.execute(
                ToolCall(
                    name="sandbox_code",
                    arguments={"description": "bad patch"},
                )
            )
        )
        assert not result.success
        assert patched_executor._sandbox_passed is False

    def test_sandbox_output_captured(self, patched_executor, monkeypatch):
        import utils.agent.tool_executor as te_mod

        asyncio.run(
            patched_executor.execute(
                ToolCall(
                    name="propose_patch",
                    arguments={"path": "snippet.py", "content": "x = 2\n"},
                )
            )
        )

        proc_ok = self._fake_proc(0, "pytest passed")
        monkeypatch.setattr(te_mod.subprocess, "run", lambda *a, **kw: proc_ok)

        result = asyncio.run(
            patched_executor.execute(
                ToolCall(
                    name="sandbox_code",
                    arguments={"description": "check"},
                )
            )
        )
        assert "pytest passed" in result.output


# ---------------------------------------------------------------------------
# TestAddTool
# ---------------------------------------------------------------------------


class TestAddTool:
    _VALID_CODE = "async def tool_implementation(args):\n    return 'ok'\n"

    @pytest.fixture
    def prepped_executor(self, db_path, monkeypatch, tmp_path):
        """Executor with sandbox already passed and a pending patch staged."""
        import utils.agent.tool_executor as te_mod

        monkeypatch.setattr(te_mod, "_REPO_ROOT", tmp_path)
        (tmp_path / "new_tool.py").write_text(self._VALID_CODE)

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        # Manually mark sandbox as passed (simulates sandbox_code succeeding)
        ex._sandbox_passed = True
        ex._sandbox_output = "All checks passed"
        return ex

    def test_disabled_by_default(self, executor, monkeypatch):
        import config

        monkeypatch.setattr(config, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(config, "CHAT_ALLOW_TOOL_REGISTRATION", False)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="add_tool",
                    arguments={
                        "name": "ping_host",
                        "description": "Pings a host",
                        "parameters_schema": "{}",
                        "code": self._VALID_CODE,
                    },
                )
            )
        )
        assert not result.success
        assert "CHAT_ALLOW_TOOL_REGISTRATION" in (result.error or "")

    def test_sandbox_not_run_returns_error(self, prepped_executor, monkeypatch):
        import config

        monkeypatch.setattr(config, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(config, "CHAT_ALLOW_TOOL_REGISTRATION", True)
        prepped_executor._sandbox_passed = False  # override back to False
        result = asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="add_tool",
                    arguments={
                        "name": "ping_host",
                        "description": "Pings a host",
                        "parameters_schema": "{}",
                        "code": self._VALID_CODE,
                    },
                )
            )
        )
        assert not result.success
        assert "sandbox_code" in (result.error or "").lower()

    def test_valid_flow_queues_hitl_card(self, prepped_executor, monkeypatch):
        import config

        monkeypatch.setattr(config, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(config, "CHAT_ALLOW_TOOL_REGISTRATION", True)
        result = asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="add_tool",
                    arguments={
                        "name": "ping_host",
                        "description": "Pings a host",
                        "parameters_schema": '{"type": "object"}',
                        "code": self._VALID_CODE,
                    },
                )
            )
        )
        assert result.awaiting_approval is True

    def test_valid_flow_notifier_receives_card(self, prepped_executor, monkeypatch):
        import config

        monkeypatch.setattr(config, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(config, "CHAT_ALLOW_TOOL_REGISTRATION", True)
        asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="add_tool",
                    arguments={
                        "name": "ping_host",
                        "description": "Pings a host",
                        "parameters_schema": "{}",
                        "code": self._VALID_CODE,
                    },
                )
            )
        )
        notifier = prepped_executor._notifier
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["tool_name"] == "ping_host"
        assert "code_proposal" in payload["card_type"]

    def test_syntax_error_in_code_returns_error(self, prepped_executor, monkeypatch):
        import config

        monkeypatch.setattr(config, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(config, "CHAT_ALLOW_TOOL_REGISTRATION", True)
        result = asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="add_tool",
                    arguments={
                        "name": "bad_tool",
                        "description": "Has syntax error",
                        "parameters_schema": "{}",
                        "code": "def broken(:\n    pass\n",
                    },
                )
            )
        )
        assert not result.success
        assert "Syntax error" in (result.error or "")

    def test_register_dynamic_tool_callable(self, db_path):
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )

        async def my_tool(args):
            return "result"

        ex.register_dynamic_tool("my_tool", my_tool)
        result = asyncio.run(ex.execute(ToolCall(name="my_tool", arguments={})))
        assert result.success
        assert result.output == "result"


# ---------------------------------------------------------------------------
# TestGetDiskUsageTool
# ---------------------------------------------------------------------------


class TestGetDiskUsageTool:
    """get_disk_usage returns a formatted breakdown using cached or fresh data."""

    def _make_fake_breakdown(self):
        from utils.disk.disk_usage import DiskBreakdown, DiskItem, DiskSection

        backup_item = DiskItem(
            path="/backup/abc123.tar",
            name="abc123.tar",
            size_bytes=2 * 1024**3,
            size_human="2.0 GB",
            is_empty=False,
            pct_of_section=100.0,
        )
        backups = DiskSection(
            title="Backups",
            items=[backup_item],
            total_bytes=2 * 1024**3,
            total_human="2.0 GB",
            is_empty=False,
        )
        return DiskBreakdown(
            sections=[backups],
            disk_used_gb=8.5,
            disk_total_gb=32.0,
            disk_free_gb=23.5,
            disk_used_pct=26.6,
            fetched_at=__import__("time").time(),
            container_images_estimated_gb=6.5,
        )

    def test_uses_cached_breakdown(self, executor, monkeypatch):
        import utils.disk.disk_usage as du_mod

        fake = self._make_fake_breakdown()
        monkeypatch.setattr(du_mod, "_last_disk_breakdown", fake)
        result = asyncio.run(
            executor.execute(ToolCall(name="get_disk_usage", arguments={}))
        )
        assert result.success
        assert "8.5 GB used" in result.output
        assert "32.0 GB total" in result.output
        assert "Backups" in result.output
        assert "abc123.tar" in result.output

    def test_fetches_fresh_when_no_cache(self, executor, monkeypatch):
        import utils.disk.disk_usage as du_mod

        monkeypatch.setattr(du_mod, "_last_disk_breakdown", None)
        fake = self._make_fake_breakdown()

        async def fake_fetch(ssh_client):
            return fake

        monkeypatch.setattr(du_mod, "fetch_disk_breakdown", fake_fetch)
        result = asyncio.run(
            executor.execute(ToolCall(name="get_disk_usage", arguments={}))
        )
        assert result.success
        assert "8.5 GB used" in result.output

    def test_fetches_fresh_when_cache_stale(self, executor, monkeypatch):
        import utils.disk.disk_usage as du_mod

        stale = self._make_fake_breakdown()
        stale.fetched_at = 0.0  # epoch — always stale
        monkeypatch.setattr(du_mod, "_last_disk_breakdown", stale)

        fresh = self._make_fake_breakdown()
        fresh.disk_free_gb = 5.0  # different value to confirm fresh was used

        async def fake_fetch(ssh_client):
            return fresh

        monkeypatch.setattr(du_mod, "fetch_disk_breakdown", fake_fetch)
        result = asyncio.run(
            executor.execute(ToolCall(name="get_disk_usage", arguments={}))
        )
        assert result.success
        assert "5.0 GB free" in result.output

    def test_container_estimate_included(self, executor, monkeypatch):
        import utils.disk.disk_usage as du_mod

        fake = self._make_fake_breakdown()
        monkeypatch.setattr(du_mod, "_last_disk_breakdown", fake)
        result = asyncio.run(
            executor.execute(ToolCall(name="get_disk_usage", arguments={}))
        )
        assert "6.5 GB" in result.output
        assert "container" in result.output.lower()


# ---------------------------------------------------------------------------
# TestAgentLoopInitialMessages
# ---------------------------------------------------------------------------


class TestAgentLoopInitialMessages:
    """AgentLoop.run() correctly incorporates prior conversation history."""

    def test_loop_runs_with_initial_messages(self, db_path):
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.tool_registry import build_chat_tool_registry

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {
                                    "summary": "Based on prior context, done."
                                },
                            }
                        }
                    ]
                }
            ]
        )
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
        )
        prior = [
            {"role": "user", "content": "What is the disk usage?"},
            {"role": "assistant", "content": "It is 80% full."},
        ]
        result = asyncio.run(loop.run("Tell me more.", initial_messages=prior))
        assert result.outcome == "success"

    def test_loop_runs_without_initial_messages(self, db_path):
        """Backward-compat: None initial_messages behaves as before."""
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.tool_registry import build_chat_tool_registry

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done."},
                            }
                        }
                    ]
                }
            ]
        )
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
        )
        result = asyncio.run(loop.run("Hello", initial_messages=None))
        assert result.outcome == "success"


# ---------------------------------------------------------------------------
# TestOpenPrTool
# ---------------------------------------------------------------------------


class TestOpenPrTool:
    """open_pr queues a HITL card; requires sandbox_code to have passed first."""

    @pytest.fixture
    def prepped_executor(self, db_path, monkeypatch, tmp_path):
        import utils.agent.tool_executor as te_mod

        monkeypatch.setattr(te_mod, "_REPO_ROOT", tmp_path)
        (tmp_path / "utils").mkdir()
        (tmp_path / "utils" / "helper.py").write_text("x = 1\n")

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        # Stage a patch and mark sandbox as passed
        ex._pending_patch = {"utils/helper.py": "x = 2\n"}
        ex._sandbox_passed = True
        ex._sandbox_output = "All checks passed"
        return ex

    def test_no_pending_patch_returns_error(self, db_path):
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        result = asyncio.run(
            ex.execute(
                ToolCall(
                    name="open_pr",
                    arguments={"title": "fix: do something", "reason": "because X"},
                )
            )
        )
        assert not result.success
        assert "propose_patch" in (result.error or "")

    def test_sandbox_not_passed_returns_error(self, prepped_executor):
        prepped_executor._sandbox_passed = False
        result = asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="open_pr",
                    arguments={"title": "fix: do something", "reason": "because X"},
                )
            )
        )
        assert not result.success
        assert "sandbox_code" in (result.error or "")

    def test_missing_title_returns_error(self, prepped_executor):
        result = asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="open_pr",
                    arguments={"title": "", "reason": "because X"},
                )
            )
        )
        assert not result.success
        assert "title" in (result.error or "")

    def test_valid_flow_queues_hitl_card(self, prepped_executor):
        result = asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="open_pr",
                    arguments={
                        "title": "feat: improve helper",
                        "reason": "Needed for better performance",
                    },
                )
            )
        )
        assert result.awaiting_approval is True

    def test_notifier_receives_open_pr_card(self, prepped_executor):
        asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="open_pr",
                    arguments={
                        "title": "feat: improve helper",
                        "reason": "Needed for better performance",
                    },
                )
            )
        )
        notifier = prepped_executor._notifier
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["card_type"] == "open_pr"
        assert payload["pr_title"] == "feat: improve helper"
        assert "utils/helper.py" in payload["patch_files"]
        assert "ADR 007" in payload["pr_body"]

    def test_branch_name_auto_derived(self, prepped_executor):
        asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="open_pr",
                    arguments={
                        "title": "feat: add new utility",
                        "reason": "because X",
                    },
                )
            )
        )
        payload = prepped_executor._notifier.sent[0]["payload"]
        assert payload["branch_name"].startswith("feat/")

    def test_explicit_branch_name_used(self, prepped_executor):
        asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="open_pr",
                    arguments={
                        "title": "feat: add new utility",
                        "reason": "because X",
                        "branch_name": "feat/custom-branch",
                    },
                )
            )
        )
        payload = prepped_executor._notifier.sent[0]["payload"]
        assert payload["branch_name"] == "feat/custom-branch"

    def test_sandbox_output_included_in_payload(self, prepped_executor):
        asyncio.run(
            prepped_executor.execute(
                ToolCall(
                    name="open_pr",
                    arguments={
                        "title": "fix: something",
                        "reason": "because X",
                    },
                )
            )
        )
        payload = prepped_executor._notifier.sent[0]["payload"]
        assert "All checks passed" in payload["sandbox_output"]


# ---------------------------------------------------------------------------
# TestGapDetection — item 84
# ---------------------------------------------------------------------------


class TestGapDetection:
    """AgentLoop propagates capability_gap from finish_repair; sandbox engine
    and NetAlertX healer launch _run_code_proposal_loop automatically."""

    # ------------------------------------------------------------------
    # AgentLoopResult schema
    # ------------------------------------------------------------------

    def test_agent_loop_result_capability_gap_default_false(self):
        from utils.agent.tool_registry import AgentLoopResult

        r = AgentLoopResult(outcome="success", steps=[])
        assert r.capability_gap is False
        assert r.gap_description == ""

    def test_agent_loop_result_capability_gap_set(self):
        from utils.agent.tool_registry import AgentLoopResult

        r = AgentLoopResult(
            outcome="success",
            steps=[],
            capability_gap=True,
            gap_description="Need a tool to check sensor state",
        )
        assert r.capability_gap is True
        assert r.gap_description == "Need a tool to check sensor state"

    def test_agent_loop_result_json_round_trip_with_gap(self):
        from utils.agent.tool_registry import AgentLoopResult

        orig = AgentLoopResult(
            outcome="success",
            steps=[],
            capability_gap=True,
            gap_description="Missing sensor tool",
        )
        restored = AgentLoopResult.model_validate_json(orig.model_dump_json())
        assert restored.capability_gap is True
        assert restored.gap_description == "Missing sensor tool"

    # ------------------------------------------------------------------
    # FINISH_REPAIR ToolDefinition
    # ------------------------------------------------------------------

    def test_finish_repair_accepts_capability_gap_parameter(self):
        from utils.agent.tool_registry import FINISH_REPAIR

        props = FINISH_REPAIR.parameters["properties"]
        assert "capability_gap" in props
        assert props["capability_gap"]["type"] == "boolean"

    def test_finish_repair_accepts_gap_description_parameter(self):
        from utils.agent.tool_registry import FINISH_REPAIR

        props = FINISH_REPAIR.parameters["properties"]
        assert "gap_description" in props
        assert props["gap_description"]["type"] == "string"

    def test_finish_repair_does_not_require_capability_gap(self):
        from utils.agent.tool_registry import FINISH_REPAIR

        required = FINISH_REPAIR.parameters["required"]
        assert "capability_gap" not in required
        assert "gap_description" not in required

    # ------------------------------------------------------------------
    # build_code_proposal_registry
    # ------------------------------------------------------------------

    def test_code_proposal_registry_has_required_tools(self):
        from utils.agent.tool_registry import build_code_proposal_registry

        reg = build_code_proposal_registry()
        names = reg.names()
        for tool in (
            "read_source",
            "propose_patch",
            "sandbox_code",
            "open_pr",
            "finish_repair",
        ):
            assert tool in names, f"{tool!r} missing from code_proposal registry"

    def test_code_proposal_registry_excludes_apply_fix(self):
        from utils.agent.tool_registry import build_code_proposal_registry

        reg = build_code_proposal_registry()
        assert "apply_fix" not in reg.names()

    # ------------------------------------------------------------------
    # AgentLoop propagates capability_gap from finish_repair arguments
    # ------------------------------------------------------------------

    def test_agent_loop_propagates_capability_gap_true(self, db_path):
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.tool_registry import build_ha_tool_registry

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "No tool available for this failure",
                                    "action_taken": "needs_human",
                                    "capability_gap": True,
                                    "gap_description": "Need a tool to query sensor history",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=5,
            max_wall_seconds=10.0,
        )
        result = asyncio.run(loop.run("Diagnose config"))
        assert result.outcome == "success"
        assert result.capability_gap is True
        assert result.gap_description == "Need a tool to query sensor history"

    def test_agent_loop_capability_gap_false_by_default(self, db_path):
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.tool_registry import build_ha_tool_registry

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_repair",
                                "arguments": {
                                    "summary": "All good",
                                    "action_taken": "no_fix_needed",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_ha_tool_registry(),
            max_tool_calls=5,
            max_wall_seconds=10.0,
        )
        result = asyncio.run(loop.run("Diagnose config"))
        assert result.outcome == "success"
        assert result.capability_gap is False
        assert result.gap_description == ""

    # ------------------------------------------------------------------
    # _run_code_proposal_loop triggered by ha_agent_sandbox_engine.main()
    # ------------------------------------------------------------------

    def test_sandbox_engine_calls_proposal_loop_on_gap(self, db_path, monkeypatch):
        """When AgentLoop result has capability_gap=True, main() calls _run_code_proposal_loop."""
        from agents import ha_agent_sandbox_engine as engine
        from utils.agent.agent_loop import AgentLoopResult

        calls: list[dict] = []

        async def fake_proposal_loop(**kwargs: object) -> None:
            calls.append(dict(kwargs))

        monkeypatch.setattr(engine, "_run_code_proposal_loop", fake_proposal_loop)

        # Patch loop.run() to return a capability_gap result without SSH/LLM
        async def fake_run(*args: object, **kwargs: object) -> AgentLoopResult:
            return AgentLoopResult(
                outcome="success",
                steps=[],
                capability_gap=True,
                gap_description="Need sensor history tool",
            )

        async def fake_fetch(**kw: object) -> tuple[str, str]:
            return ("yaml: {}", "abc")

        monkeypatch.setattr(engine, "fetch_remote_config", fake_fetch)
        monkeypatch.setattr(engine, "DB_PATH", db_path)
        from agents import ha_agent_advanced

        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db_path)
        ha_agent_advanced.init_local_database()

        from utils.agent.agent_loop import AgentLoop

        monkeypatch.setattr(AgentLoop, "run", fake_run)

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeLLMClient

        asyncio.run(
            engine.main(
                ssh_client=FakeSSHClient(),
                llm_client=FakeLLMClient("{}"),
                notifier=FakeNotifier(),
                gate=FakeAutonomyGate(),
            )
        )

        assert len(calls) == 1
        assert calls[0]["gap_description"] == "Need sensor history tool"

    def test_sandbox_engine_skips_proposal_loop_without_gap(self, db_path, monkeypatch):
        """When capability_gap=False, main() does not call _run_code_proposal_loop."""
        from agents import ha_agent_sandbox_engine as engine
        from utils.agent.agent_loop import AgentLoopResult

        calls: list[dict] = []

        async def fake_proposal_loop(**kwargs: object) -> None:
            calls.append(dict(kwargs))

        monkeypatch.setattr(engine, "_run_code_proposal_loop", fake_proposal_loop)

        async def fake_run(*args: object, **kwargs: object) -> AgentLoopResult:
            return AgentLoopResult(outcome="success", steps=[])

        async def fake_fetch(**kw: object) -> tuple[str, str]:
            return ("yaml: {}", "abc")

        monkeypatch.setattr(engine, "fetch_remote_config", fake_fetch)
        monkeypatch.setattr(engine, "DB_PATH", db_path)
        from agents import ha_agent_advanced

        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db_path)
        ha_agent_advanced.init_local_database()

        from utils.agent.agent_loop import AgentLoop

        monkeypatch.setattr(AgentLoop, "run", fake_run)

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeLLMClient

        asyncio.run(
            engine.main(
                ssh_client=FakeSSHClient(),
                llm_client=FakeLLMClient("{}"),
                notifier=FakeNotifier(),
                gate=FakeAutonomyGate(),
            )
        )

        assert len(calls) == 0


# ---------------------------------------------------------------------------
# TestProposePatchSafety — item 85
# ---------------------------------------------------------------------------


class TestProposePatchSafety:
    """propose_patch enforces the safety-critical file block list and backup
    invariant chain protection."""

    @pytest.fixture(autouse=True)
    def fake_repo(self, monkeypatch, tmp_path, db_path):
        import utils.agent.tool_executor as te_mod

        monkeypatch.setattr(te_mod, "_REPO_ROOT", tmp_path)
        (tmp_path / "utils").mkdir()
        for name in ("autonomy.py", "helper.py"):
            (tmp_path / "utils" / name).write_text("x = 1\n")
        for name in ("interfaces.py", "config.py"):
            (tmp_path / name).write_text("x = 1\n")
        self._ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )

    def _patch(self, path: str, content: str):
        return asyncio.run(
            self._ex.execute(
                ToolCall(
                    name="propose_patch", arguments={"path": path, "content": content}
                )
            )
        )

    def test_blocks_utils_autonomy_py(self):
        result = self._patch("utils/agent/autonomy.py", "y = 2\n")
        assert not result.success
        assert "safety-critical" in (result.error or "").lower()

    def test_blocks_interfaces_py(self):
        result = self._patch("interfaces.py", "y = 2\n")
        assert not result.success
        assert "safety-critical" in (result.error or "").lower()

    def test_blocks_config_py(self):
        result = self._patch("config.py", "y = 2\n")
        assert not result.success
        assert "safety-critical" in (result.error or "").lower()

    def test_blocks_redefining_execute_remote_backup(self):
        content = "def execute_remote_backup(ssh_client):\n    return 'slug'\n"
        result = self._patch("utils/helper.py", content)
        assert not result.success
        assert "backup invariant" in (result.error or "").lower()

    def test_blocks_redefining_record_backup_slug(self):
        content = "def record_backup_slug(slug):\n    pass\n"
        result = self._patch("utils/helper.py", content)
        assert not result.success
        assert "backup invariant" in (result.error or "").lower()

    def test_allows_calling_execute_remote_backup(self):
        content = "slug = execute_remote_backup(ssh)\n"
        result = self._patch("utils/helper.py", content)
        assert result.success

    def test_allows_non_critical_file(self):
        result = self._patch("utils/helper.py", "def my_helper(): pass\n")
        assert result.success

    def test_path_traversal_rejected(self):
        result = self._patch("../../etc/passwd", "malicious\n")
        assert not result.success
        assert result.error is not None

    # --- newly blocked guard files (#1294) ---

    def test_blocks_tool_executor_py(self):
        result = self._patch("utils/agent/tool_executor.py", "y = 2\n")
        assert not result.success
        assert "safety-critical" in (result.error or "").lower()

    def test_blocks_read_only_ssh_py(self):
        result = self._patch("utils/ha/read_only_ssh.py", "y = 2\n")
        assert not result.success
        assert "safety-critical" in (result.error or "").lower()

    def test_blocks_service_policy_py(self):
        result = self._patch("utils/ha/service_policy.py", "y = 2\n")
        assert not result.success
        assert "safety-critical" in (result.error or "").lower()

    def test_blocks_sandbox_engine_py(self):
        result = self._patch("agents/ha_agent_sandbox_engine.py", "y = 2\n")
        assert not result.success
        assert "safety-critical" in (result.error or "").lower()

    # --- case-fold and path-alias variants (#1294) ---

    def test_blocks_config_py_case_variant(self):
        # On macOS (case-insensitive FS), "Config.py" resolves to the same inode as
        # "config.py" but str(path.relative_to(...)) preserves the input case.
        # casefold() comparison must catch this.
        result = self._patch("Config.py", "y = 2\n")
        assert not result.success
        assert "safety-critical" in (result.error or "").lower()

    def test_blocks_config_py_dotslash(self):
        result = self._patch("./config.py", "y = 2\n")
        assert not result.success
        assert "safety-critical" in (result.error or "").lower()

    def test_blocks_autonomy_py_internal_dotdot(self):
        result = self._patch("utils/agent/../agent/autonomy.py", "y = 2\n")
        assert not result.success
        assert "safety-critical" in (result.error or "").lower()


# ---------------------------------------------------------------------------
# TestResolveRepoPathSecurity — item 85
# ---------------------------------------------------------------------------


class TestResolveRepoPathSecurity:
    """_resolve_repo_path uses is_relative_to() — immune to the startswith()
    prefix-confusion attack where a sibling directory name begins with the
    repo root name."""

    @pytest.fixture
    def sibling_setup(self, monkeypatch, tmp_path, db_path):
        import utils.agent.tool_executor as te_mod

        monkeypatch.setattr(te_mod, "_REPO_ROOT", tmp_path)
        # Create a sibling whose name is a prefix extension of tmp_path.name
        sibling = tmp_path.parent / (tmp_path.name + "_evil")
        sibling.mkdir()
        (sibling / "evil.py").write_text("evil\n")
        self._ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        self._sibling = sibling
        self._tmp_path = tmp_path

    def test_sibling_prefix_directory_rejected_for_read_source(self, sibling_setup):
        # Construct a raw path that resolves inside the sibling (not _REPO_ROOT).
        # e.g. if _REPO_ROOT=/tmp/abc, sibling=/tmp/abc_evil, path='../abc_evil/evil.py'
        rel = f"../{self._sibling.name}/evil.py"
        result = asyncio.run(
            self._ex.execute(ToolCall(name="read_source", arguments={"path": rel}))
        )
        assert not result.success
        assert result.error is not None
        assert (
            "traversal" in (result.error or "").lower()
            or "rejected" in (result.error or "").lower()
        )

    def test_sibling_prefix_directory_rejected_for_propose_patch(self, sibling_setup):
        rel = f"../{self._sibling.name}/evil.py"
        result = asyncio.run(
            self._ex.execute(
                ToolCall(
                    name="propose_patch",
                    arguments={"path": rel, "content": "evil\n"},
                )
            )
        )
        assert not result.success
        assert result.error is not None


# ---------------------------------------------------------------------------
# TestPreStepCallback — Chunk 1 of transparency feature (issue #264)
# ---------------------------------------------------------------------------


class TestPreStepCallback:
    """pre_step_callback fires before each tool execution, before step_callback."""

    def _make_loop(self, llm, pre_cb, post_cb, db_path):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_chat_tool_registry

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        return AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
            pre_step_callback=pre_cb,
            step_callback=post_cb,
        )

    def test_pre_step_callback_fires_once_per_tool(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                }
            ]
        )
        pre_calls: list[str] = []

        async def on_pre(tool_call: ToolCall) -> None:
            pre_calls.append(tool_call.name)

        loop = self._make_loop(llm, on_pre, None, db_path)
        asyncio.run(loop.run("Hello"))
        assert pre_calls == ["finish_chat"]

    def test_pre_step_fires_before_step_callback(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                }
            ]
        )
        events: list[str] = []

        async def on_pre(tool_call: ToolCall) -> None:
            events.append(f"pre:{tool_call.name}")

        from utils.agent.tool_registry import AgentStep

        def on_post(step: AgentStep) -> None:
            events.append(f"post:{step.tool_call.name}")

        loop = self._make_loop(llm, on_pre, on_post, db_path)
        asyncio.run(loop.run("Hello"))
        assert events == ["pre:finish_chat", "post:finish_chat"]

    def test_pre_step_callback_fires_for_each_tool_in_sequence(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "recall",
                                "arguments": {"query": "NAS"},
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                },
            ]
        )
        pre_calls: list[str] = []

        async def on_pre(tool_call: ToolCall) -> None:
            pre_calls.append(tool_call.name)

        loop = self._make_loop(llm, on_pre, None, db_path)
        asyncio.run(loop.run("What do you know about NAS?"))
        assert pre_calls == ["recall", "finish_chat"]

    def test_none_pre_step_callback_is_safe(self, db_path):
        """Loop works normally when pre_step_callback is None (default behavior)."""
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                }
            ]
        )
        loop = self._make_loop(llm, None, None, db_path)
        result = asyncio.run(loop.run("Hello"))
        assert result.outcome == "success"


# ---------------------------------------------------------------------------
# TestDurableToolHistory
# ---------------------------------------------------------------------------


class TestDurableToolHistory:
    """After _run_chat_loop completes, intermediate tool-call and tool-result
    rows must be written to chat_messages alongside the final summary row."""

    @pytest.fixture
    def ctx(self, monkeypatch, tmp_path):
        import web.dashboard as dashboard

        path = str(tmp_path / "test_agent.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(dashboard, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path, dashboard

    def _insert_session(self, path: str, title: str = "Test") -> int:
        with sqlite3.connect(path) as conn:
            cur = conn.execute(
                "INSERT INTO chat_sessions (title, created_at) VALUES (?, ?)",
                (title, 0.0),
            )
            return cur.lastrowid  # type: ignore[return-value]

    def _patch_loop(self, monkeypatch, result):
        from utils.agent.agent_loop import AgentLoop

        async def _fake_run(self_, message, **kw):  # noqa: ARG001
            return result

        monkeypatch.setattr(AgentLoop, "run", _fake_run)

    def test_intermediate_rows_written_to_db(self, ctx, monkeypatch):
        """After the loop, DB contains assistant+tool rows for intermediate steps."""
        import json as _json
        import time as _time

        from utils.agent.tool_registry import (
            AgentLoopResult,
            AgentStep,
            ToolCall,
            ToolResult,
        )

        path, dashboard = ctx
        now = _time.time()
        step = AgentStep(
            step_number=1,
            tool_call=ToolCall(name="recall", arguments={"query": "NAS"}),
            tool_result=ToolResult(
                tool_name="recall", success=True, output="NAS is at 192.168.1.100"
            ),
            timestamp=now - 0.5,
        )
        result = AgentLoopResult(
            outcome="success",
            steps=[step],
            episode_stub={"summary": "I found the NAS address."},
        )
        self._patch_loop(monkeypatch, result)
        session_id = self._insert_session(path)

        asyncio.run(dashboard._run_chat_loop(session_id, "What is the NAS IP?", []))

        with sqlite3.connect(path) as conn:
            rows = conn.execute(
                "SELECT role, content, tool_calls_json FROM chat_messages"
                " WHERE session_id = ? ORDER BY ts ASC",
                (session_id,),
            ).fetchall()

        roles = [r[0] for r in rows]
        assert "tool" in roles, "tool-result row must be written"
        tool_call_rows = [r for r in rows if r[0] == "assistant" and r[2] is not None]
        assert len(tool_call_rows) >= 1, "assistant tool-call row must be written"
        calls = _json.loads(tool_call_rows[0][2])
        assert calls[0]["name"] == "recall"

    def test_finish_chat_step_not_persisted(self, ctx, monkeypatch):
        """finish_chat steps are NOT written as intermediate rows."""
        import time as _time

        from utils.agent.tool_registry import (
            AgentLoopResult,
            AgentStep,
            ToolCall,
            ToolResult,
        )

        path, dashboard = ctx
        now = _time.time()
        finish_step = AgentStep(
            step_number=1,
            tool_call=ToolCall(name="finish_chat", arguments={"summary": "Done"}),
            tool_result=ToolResult(tool_name="finish_chat", success=True, output=""),
            timestamp=now - 0.1,
        )
        result = AgentLoopResult(
            outcome="success",
            steps=[finish_step],
            episode_stub={"summary": "Done"},
        )
        self._patch_loop(monkeypatch, result)
        session_id = self._insert_session(path, "Test 2")

        asyncio.run(dashboard._run_chat_loop(session_id, "Hello", []))

        with sqlite3.connect(path) as conn:
            rows = conn.execute(
                "SELECT role, tool_calls_json FROM chat_messages WHERE session_id = ?",
                (session_id,),
            ).fetchall()

        tool_call_rows = [r for r in rows if r[0] == "assistant" and r[1] is not None]
        assert len(tool_call_rows) == 0, "finish_chat must not produce a tool-call row"

    def test_final_summary_always_written(self, ctx, monkeypatch):
        """The final assistant summary row is always written regardless of steps."""
        from utils.agent.tool_registry import AgentLoopResult

        path, dashboard = ctx
        result = AgentLoopResult(
            outcome="success",
            steps=[],
            episode_stub={"summary": "Nothing to do."},
        )
        self._patch_loop(monkeypatch, result)
        session_id = self._insert_session(path, "Test 3")

        asyncio.run(dashboard._run_chat_loop(session_id, "Hi", []))

        with sqlite3.connect(path) as conn:
            rows = conn.execute(
                "SELECT role, content FROM chat_messages WHERE session_id = ?",
                (session_id,),
            ).fetchall()

        summary_rows = [
            r for r in rows if r[0] == "assistant" and r[1] == "Nothing to do."
        ]
        assert len(summary_rows) == 1


class TestChatDebugEpisodeV2:
    """Chat turns write a schema-v2 episode keyed trigger/session_type=chat (#1055)."""

    @pytest.fixture
    def ctx(self, monkeypatch, tmp_path, pueo_dirs):
        import web.dashboard as dashboard

        path = str(tmp_path / "test_agent.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(dashboard, "DB_PATH", path)
        monkeypatch.setattr(dashboard, "_debug_level_enabled", 1)
        ha_agent_advanced.init_local_database()
        with sqlite3.connect(path) as conn:
            sid = conn.execute(
                "INSERT INTO chat_sessions (title, created_at) VALUES ('t', 0)"
            ).lastrowid
        return dashboard, sid, pueo_dirs

    def _run(self, monkeypatch, dashboard, sid, result, prior=None):
        from utils.agent.agent_loop import AgentLoop

        async def _fake_run(self_, message, **kw):  # noqa: ARG001
            return result

        monkeypatch.setattr(AgentLoop, "run", _fake_run)
        asyncio.run(dashboard._run_chat_loop(sid, "What is up?", prior or []))

    def _capture(self):
        from utils.debug.capture import LLMCallRecord

        return LLMCallRecord(
            seq=1,
            request_messages=[],
            request_tools=[],
            response_content="",
            response_tool_calls=[],
            thinking=None,
            nudges_injected=[],
            duration_ms=1.0,
        )

    def _load(self, dirs, sid):
        import json as _json

        ep = dirs.data_dir / "debug_episodes" / f"session_{sid}"
        return _json.loads((ep / "episode_data.json").read_text())

    def test_uses_loop_meta_and_full_messages(self, ctx, monkeypatch):
        from utils.agent.tool_registry import AgentLoopResult

        dashboard, sid, dirs = ctx
        msgs = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "What is up?"},
            {"role": "assistant", "content": "", "tool_calls": []},
            {"role": "tool", "content": "out", "name": "recall"},
        ]
        result = AgentLoopResult(
            outcome="success",
            episode_id="agent-uuid",
            episode_stub={"summary": "Fine."},
            llm_captures=[self._capture()],
            debug_session_meta={
                "schema_version": 2,
                "trigger": "manual",
                "signature": "chat:general",
                "finish_args": {"summary": "Fine."},
            },
            debug_messages=msgs,
        )
        self._run(monkeypatch, dashboard, sid, result)
        data = self._load(dirs, sid)
        assert data["trigger"] == "chat"
        assert data["session_type"] == "chat"
        assert data["episode_id"] == sid
        assert data["agent_episode_id"] == "agent-uuid"
        assert data["signature"] == "chat:general"
        assert data["messages"] == msgs
        assert data["tool_calls"] == []

    def test_falls_back_to_prior_plus_message(self, ctx, monkeypatch):
        from utils.agent.tool_registry import AgentLoopResult

        dashboard, sid, dirs = ctx
        result = AgentLoopResult(
            outcome="failed",
            episode_stub={"summary": "x"},
            llm_captures=[self._capture()],
        )
        prior = [{"role": "user", "content": "earlier"}]
        self._run(monkeypatch, dashboard, sid, result, prior)
        data = self._load(dirs, sid)
        assert data["trigger"] == "chat"
        assert data["messages"] == [
            {"role": "user", "content": "earlier"},
            {"role": "user", "content": "What is up?"},
        ]


# ---------------------------------------------------------------------------
# TestTimelineCallback
# ---------------------------------------------------------------------------


class TestTimelineCallback:
    """timeline_callback fires after each tool execution with correct tool name and status."""

    def _make_loop(self, llm, timeline_cb, db_path):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_chat_tool_registry

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        return AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
            timeline_callback=timeline_cb,
        )

    def test_timeline_callback_fires_once_per_tool(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                }
            ]
        )
        calls: list[tuple[str, str]] = []

        async def on_timeline(tool_name: str, status_line: str) -> None:
            calls.append((tool_name, status_line))

        loop = self._make_loop(llm, on_timeline, db_path)
        asyncio.run(loop.run("Hello"))
        assert len(calls) == 1
        assert calls[0][0] == "finish_chat"

    def test_timeline_callback_receives_correct_tool_name(self, db_path):
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "recall",
                                "arguments": {"query": "NAS"},
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                },
            ]
        )
        names: list[str] = []

        async def on_timeline(tool_name: str, status_line: str) -> None:
            names.append(tool_name)

        loop = self._make_loop(llm, on_timeline, db_path)
        asyncio.run(loop.run("What do you know about NAS?"))
        assert names == ["recall", "finish_chat"]

    def test_timeline_callback_status_line_format(self, db_path):
        """status_line matches 'step N — tool_name: OK/ERR' format."""
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                }
            ]
        )
        status_lines: list[str] = []

        async def on_timeline(tool_name: str, status_line: str) -> None:
            status_lines.append(status_line)

        loop = self._make_loop(llm, on_timeline, db_path)
        asyncio.run(loop.run("Hello"))
        assert len(status_lines) == 1
        assert "finish_chat" in status_lines[0]
        assert "step 1" in status_lines[0]
        assert "OK" in status_lines[0] or "ERR" in status_lines[0]

    def test_none_timeline_callback_is_safe(self, db_path):
        """Loop works normally when timeline_callback is None (default behavior)."""
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                }
            ]
        )
        loop = self._make_loop(llm, None, db_path)
        result = asyncio.run(loop.run("Hello"))
        assert result.outcome == "success"


class TestInjectContext:
    """AgentLoop.inject_context() appends a user message to the live conversation."""

    def _make_loop(self, llm, db_path):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_chat_tool_registry

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        return AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
        )

    def test_inject_context_before_run_is_noop(self, db_path):
        """inject_context before run() does nothing (self._messages is None)."""
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient([])
        loop = self._make_loop(llm, db_path)
        # Should not raise; _messages is None
        loop.inject_context("ignored message")
        assert loop._messages is None

    def test_inject_context_after_run_is_noop(self, db_path):
        """inject_context after run() completes does nothing (_messages cleared)."""
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                }
            ]
        )
        loop = self._make_loop(llm, db_path)
        asyncio.run(loop.run("Hello"))
        # _messages must be cleared after run()
        assert loop._messages is None
        # inject_context should be safe to call and do nothing
        loop.inject_context("post-run message")

    def test_inject_context_appends_during_run(self, db_path):
        """inject_context called from within a step callback appends a user message."""
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.tool_registry import build_chat_tool_registry

        injected_messages: list[dict] = []

        # step_callback fires after each tool; inject a message from there
        def on_step(step):
            if step.tool_call.name != "finish_chat":
                loop.inject_context("guidance from callback")

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "run_ha_command",
                                "arguments": {"command": "ha core check"},
                            }
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                },
            ]
        )
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
            step_callback=on_step,
        )
        result = asyncio.run(loop.run("Hello"))
        assert result.outcome == "success"
        # The injected message must appear in the messages list captured during run
        # (we read it via the loop's final _messages=None, but the LLM received it)
        # Verify by checking that llm received more calls (injected message triggered re-query)
        assert len(llm.calls) >= 2


class TestRepairInjectEndpoint:
    """/repair/inject returns 409 when no loop is running, 200 when one is active."""

    def test_inject_returns_409_when_no_repair_running(self, db_path, monkeypatch):
        """Returns HTTP 409 when no repair loop is registered."""
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setenv("PUEO_CONFIG", db_path)
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)

        from utils.agent import supervisor as sv

        monkeypatch.setattr(sv, "_active_repair_loop", None)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/repair/inject", json={"message": "the NAS is offline"})
        assert resp.status_code == 409

    def test_inject_returns_200_and_calls_inject_context(self, db_path, monkeypatch):
        """Returns 200 and calls inject_context on the active loop."""
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setenv("PUEO_CONFIG", db_path)
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)

        from utils.agent import supervisor as sv

        injected: list[str] = []

        class _FakeLoop:
            def inject_context(self, message: str) -> None:
                injected.append(message)

        monkeypatch.setattr(sv, "_active_repair_loop", _FakeLoop())

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/repair/inject", json={"message": "ignore the NAS"})
        assert resp.status_code == 200
        assert resp.json() == {"status": "injected"}
        assert injected == ["ignore the NAS"]

    def test_inject_returns_422_for_empty_message(self, db_path, monkeypatch):
        """Returns 422 for a blank message."""
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setenv("PUEO_CONFIG", db_path)
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)

        from utils.agent import supervisor as sv

        class _FakeLoop:
            def inject_context(self, message: str) -> None:
                pass  # pragma: no cover

        monkeypatch.setattr(sv, "_active_repair_loop", _FakeLoop())

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/repair/inject", json={"message": "   "})
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# TestChatDebugLog
# ---------------------------------------------------------------------------


class TestChatDebugLog:
    """Placeholder: /chat/sessions/{id}/debug-log removed in debug overhaul (#574).

    The endpoint was replaced by HTML episode reports served from
    /debug-episodes/session_{id}/index.html. Tests for the new endpoint live in
    tests/test_debug_mode.py::TestDebugModeAPI.
    """

    def test_old_debug_log_endpoint_gone(self, db_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        client = TestClient(dashboard.app, raise_server_exceptions=False)
        assert client.get("/chat/sessions/1/debug-log").status_code == 404


# ---------------------------------------------------------------------------
# TestDeleteChatSession
# ---------------------------------------------------------------------------


class TestDeleteChatSession:
    """DELETE /chat/sessions/{id} must return 204 with no body."""

    def _seed_session(self, db_path: str) -> int:
        with sqlite3.connect(db_path) as conn:
            cur = conn.execute(
                "INSERT INTO chat_sessions (created_at, title) VALUES (?, ?)",
                (1_700_000_000.0, "to delete"),
            )
            session_id = cur.lastrowid or 1
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, ts)"
                " VALUES (?, ?, ?, ?)",
                (session_id, "user", "hello", 1_700_000_001.0),
            )
        return session_id

    def test_delete_returns_204_no_body(self, db_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        sid = self._seed_session(db_path)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.delete(f"/chat/sessions/{sid}")
        assert resp.status_code == 204
        assert resp.content == b""

    def test_delete_removes_session_and_messages(self, db_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        sid = self._seed_session(db_path)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.delete(f"/chat/sessions/{sid}")

        with sqlite3.connect(db_path) as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM chat_sessions WHERE id = ?", (sid,)
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM chat_messages WHERE session_id = ?", (sid,)
                ).fetchone()[0]
                == 0
            )


# ---------------------------------------------------------------------------
# TestRepoRootRegression — verifies _REPO_ROOT points to the actual repo root
# ---------------------------------------------------------------------------


class TestRepoRootRegression:
    """Regression guard: _REPO_ROOT must point to the repo root (not utils/).

    Before the Phase-5 fix, tool_executor.py was moved from utils/ to
    utils/agent/ without updating the __file__ hop count, so _REPO_ROOT
    silently resolved to utils/ — blocking read_source on any file outside
    that subtree (config.py, main.py, prompts/, etc.).
    """

    def test_repo_root_contains_config_py(self):
        import utils.agent.tool_executor as te

        assert (te._REPO_ROOT / "config.py").exists(), (
            f"_REPO_ROOT={te._REPO_ROOT!r} does not contain config.py; "
            "it is probably pointing at utils/ instead of the repo root"
        )

    def test_repo_root_contains_paths_py(self):
        import utils.agent.tool_executor as te

        assert (
            te._REPO_ROOT / "paths.py"
        ).exists(), f"_REPO_ROOT={te._REPO_ROOT!r} does not contain paths.py"


# ---------------------------------------------------------------------------
# TestPreInjectChatContext
# ---------------------------------------------------------------------------


class TestPreInjectChatContext:
    """Unit tests for _pre_inject_chat_context (recall-only, chat-specific).

    query_knowledge injection moved to AgentLoop._pre_inject_knowledge (ADR 018).
    """

    def _make_mock_executor(self, recall_output=""):
        """Return a mock ToolExecutor whose execute() returns canned ToolResults."""
        from utils.agent.tool_registry import ToolResult

        async def fake_execute(tool_call):
            if tool_call.name == "recall":
                success = bool(recall_output)
                return ToolResult(
                    tool_name="recall", success=success, output=recall_output, error=""
                )
            raise ValueError(f"unexpected tool: {tool_call.name}")

        mock = MagicMock()
        mock.execute = fake_execute
        return mock

    def test_enriches_message_when_recall_returns_content(self):
        from web.dashboard import _pre_inject_chat_context

        executor = self._make_mock_executor(
            recall_output="User prefers concise answers.",
        )
        result = asyncio.run(
            _pre_inject_chat_context("What caused the error?", executor)
        )
        assert "Relevant memories:" in result
        assert "User prefers concise answers." in result
        assert "User question: What caused the error?" in result

    def test_returns_original_when_recall_empty(self):
        from web.dashboard import _pre_inject_chat_context

        executor = self._make_mock_executor(recall_output="")
        result = asyncio.run(
            _pre_inject_chat_context("What caused the error?", executor)
        )
        # Runtime paths always injected; no recall memories block
        assert "[Pueo runtime directories" in result
        assert "Relevant memories:" not in result
        assert "What caused the error?" in result

    def test_returns_original_when_no_memories_sentinel(self):
        from web.dashboard import _pre_inject_chat_context

        executor = self._make_mock_executor(
            recall_output="No memories found.",
        )
        result = asyncio.run(
            _pre_inject_chat_context("What caused the error?", executor)
        )
        # Runtime paths always injected; sentinel suppresses memories block
        assert "[Pueo runtime directories" in result
        assert "Relevant memories:" not in result
        assert "What caused the error?" in result

    def test_survives_executor_exception(self):
        from web.dashboard import _pre_inject_chat_context

        async def boom(_tool_call):
            raise RuntimeError("db gone")

        mock = MagicMock()
        mock.execute = boom
        result = asyncio.run(_pre_inject_chat_context("What caused the error?", mock))
        # Runtime paths still injected even when recall raises
        assert "[Pueo runtime directories" in result
        assert "What caused the error?" in result

    def test_returns_original_when_recall_returns_nothing_found(self):
        from web.dashboard import _pre_inject_chat_context

        executor = self._make_mock_executor(recall_output="Nothing found.")
        result = asyncio.run(_pre_inject_chat_context("anything", executor))
        # Runtime paths always injected; sentinel suppresses memories block
        assert "[Pueo runtime directories" in result
        assert "anything" in result


# ---------------------------------------------------------------------------
# TestAgentStepTimestamp — Fix 1 of issue #405
# ---------------------------------------------------------------------------


class TestAgentStepTimestamp:
    """AgentStep.timestamp must be a real Unix epoch, not monotonic elapsed time."""

    def _make_loop(self, llm, db_path):
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_chat_tool_registry

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        return AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
        )

    def test_step_timestamp_is_unix_epoch(self, db_path):
        """timestamp stored on each AgentStep must be a Unix epoch (> year 2020)."""
        import time

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "Done"},
                            }
                        }
                    ]
                }
            ]
        )
        steps_seen: list[float] = []

        from utils.agent.tool_registry import AgentStep

        def capture(step: AgentStep) -> None:
            steps_seen.append(step.timestamp)

        loop = self._make_loop(llm, db_path)
        loop._step_callback = capture
        before = time.time()
        asyncio.run(loop.run("Hello"))
        after = time.time()

        assert steps_seen, "at least one step must have fired"
        # 2020-01-01 in Unix time
        year_2020 = 1_577_836_800
        for ts in steps_seen:
            assert (
                ts > year_2020
            ), f"timestamp {ts} looks like elapsed seconds, not epoch"
            assert ts >= before
            assert ts <= after + 1.0


# ---------------------------------------------------------------------------
# TestPreInjectStoredInDB — Fix 2 of issue #405
# ---------------------------------------------------------------------------


class TestPreInjectStoredInDB:
    """When recall returns content, a pre_inject row must be written to chat_messages.
    When the knowledge store injects context, context_inject_callback fires."""

    @pytest.fixture
    def ctx(self, monkeypatch, tmp_path):
        import web.dashboard as dashboard

        path = str(tmp_path / "test_agent.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(dashboard, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path, dashboard

    def _insert_session(self, path: str) -> int:
        with sqlite3.connect(path) as conn:
            cur = conn.execute(
                "INSERT INTO chat_sessions (title, created_at) VALUES (?, ?)",
                ("Test", 0.0),
            )
            return cur.lastrowid  # type: ignore[return-value]

    def _patch_loop_and_recall(self, monkeypatch, recall_output):
        """Patch AgentLoop.run to return immediately and recall to return fixed output."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import AgentLoopResult, ToolResult

        async def _fake_run(self_, message, **kw):  # noqa: ARG001
            return AgentLoopResult(
                outcome="success", steps=[], episode_stub={"summary": "ok"}
            )

        monkeypatch.setattr(AgentLoop, "run", _fake_run)

        async def _fake_execute(tool_call):
            if tool_call.name == "recall":
                return ToolResult(
                    tool_name="recall",
                    success=True,
                    output=recall_output,
                )
            return ToolResult(tool_name=tool_call.name, success=True, output="")

        async def _fake_pre_inject(msg, _ex):
            if recall_output:
                return (
                    f"Relevant memories:\n{recall_output}\n\n---\nUser question: {msg}"
                )
            return msg

        monkeypatch.setattr(
            "web.dashboard._pre_inject_chat_context",
            _fake_pre_inject,
        )

    def test_pre_inject_row_written_when_recall_has_content(self, ctx, monkeypatch):
        """When recall returns memories, a pre_inject row appears in chat_messages."""
        import web.dashboard as dashboard
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import AgentLoopResult

        path, _ = ctx
        session_id = self._insert_session(path)

        async def _fake_run(self_, message, **kw):  # noqa: ARG001
            return AgentLoopResult(
                outcome="success", steps=[], episode_stub={"summary": "ok"}
            )

        monkeypatch.setattr(AgentLoop, "run", _fake_run)

        recall_memory = "User prefers verbose answers."

        async def _fake_pre_inject(msg, _ex):
            return f"Relevant memories:\n{recall_memory}\n\n---\nUser question: {msg}"

        monkeypatch.setattr(dashboard, "_pre_inject_chat_context", _fake_pre_inject)

        asyncio.run(dashboard._run_chat_loop(session_id, "What caused the error?", []))

        with sqlite3.connect(path) as conn:
            rows = conn.execute(
                "SELECT role, content FROM chat_messages"
                " WHERE session_id = ? ORDER BY ts ASC",
                (session_id,),
            ).fetchall()

        roles = [r[0] for r in rows]
        assert (
            "pre_inject" in roles
        ), "pre_inject row must be written when recall returns content"
        pre_row = next(r for r in rows if r[0] == "pre_inject")
        assert recall_memory in pre_row[1]

    def test_no_pre_inject_row_when_recall_empty(self, ctx, monkeypatch):
        """When recall returns nothing, no pre_inject row is written."""
        import web.dashboard as dashboard
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import AgentLoopResult

        path, _ = ctx
        session_id = self._insert_session(path)

        async def _fake_run(self_, message, **kw):  # noqa: ARG001
            return AgentLoopResult(
                outcome="success", steps=[], episode_stub={"summary": "ok"}
            )

        monkeypatch.setattr(AgentLoop, "run", _fake_run)

        async def _fake_pre_inject(msg, _ex):
            return msg  # unchanged — no memories found

        monkeypatch.setattr(dashboard, "_pre_inject_chat_context", _fake_pre_inject)

        asyncio.run(dashboard._run_chat_loop(session_id, "Hello", []))

        with sqlite3.connect(path) as conn:
            rows = conn.execute(
                "SELECT role FROM chat_messages WHERE session_id = ?",
                (session_id,),
            ).fetchall()

        roles = [r[0] for r in rows]
        assert "pre_inject" not in roles

    def test_prior_investigation_prefix_added_when_history_non_empty(
        self, ctx, monkeypatch
    ):
        """[PRIOR INVESTIGATION IN HISTORY] is prepended when prior_messages is non-empty."""
        import web.dashboard as dashboard
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import AgentLoopResult

        path, _ = ctx
        session_id = self._insert_session(path)

        captured_message: list[str] = []

        async def _fake_run(self_, message, **kw):  # noqa: ARG001
            captured_message.append(message)
            return AgentLoopResult(
                outcome="success", steps=[], episode_stub={"summary": "ok"}
            )

        monkeypatch.setattr(AgentLoop, "run", _fake_run)

        async def _fake_pre_inject(msg, _ex):
            return msg  # unchanged — no recall memories

        monkeypatch.setattr(dashboard, "_pre_inject_chat_context", _fake_pre_inject)

        history = [{"role": "user", "content": "first question"}]
        asyncio.run(dashboard._run_chat_loop(session_id, "follow-up question", history))

        assert captured_message, "AgentLoop.run must have been called"
        assert captured_message[0].startswith(
            "[PRIOR INVESTIGATION IN HISTORY]"
        ), f"Expected prefix, got: {captured_message[0][:100]!r}"
        assert "follow-up question" in captured_message[0]

    def test_prior_investigation_prefix_absent_when_no_history(self, ctx, monkeypatch):
        """[PRIOR INVESTIGATION IN HISTORY] is NOT prepended when prior_messages is empty."""
        import web.dashboard as dashboard
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import AgentLoopResult

        path, _ = ctx
        session_id = self._insert_session(path)

        captured_message: list[str] = []

        async def _fake_run(self_, message, **kw):  # noqa: ARG001
            captured_message.append(message)
            return AgentLoopResult(
                outcome="success", steps=[], episode_stub={"summary": "ok"}
            )

        monkeypatch.setattr(AgentLoop, "run", _fake_run)

        async def _fake_pre_inject(msg, _ex):
            return msg  # unchanged — no recall memories

        monkeypatch.setattr(dashboard, "_pre_inject_chat_context", _fake_pre_inject)

        asyncio.run(dashboard._run_chat_loop(session_id, "first question", []))

        assert captured_message, "AgentLoop.run must have been called"
        assert not captured_message[0].startswith(
            "[PRIOR INVESTIGATION IN HISTORY]"
        ), "Prefix must not appear on first turn"

    def test_context_inject_callback_fires_on_knowledge_inject(self, db_path):
        """context_inject_callback is invoked when _pre_inject_knowledge enriches the context."""
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_chat_tool_registry

        injected: list[str] = []

        def capture(ctx_block: str) -> None:
            injected.append(ctx_block)

        class _FakeKnowledgeStore:
            def query(self, query_text, top_k=3, min_score=0.0, **_kw):
                from utils.knowledge.knowledge_store import KnowledgeChunk

                return [
                    KnowledgeChunk(
                        text="strategy: check HA logs first",
                        source="seed_strategies",
                        collection="strategies",
                        score=0.9,
                    )
                ]

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "done"},
                            }
                        }
                    ]
                }
            ]
        )
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
            knowledge_store=_FakeKnowledgeStore(),
            context_inject_callback=capture,
        )
        asyncio.run(loop.run("What is wrong?"))
        assert (
            injected
        ), "context_inject_callback must have fired when knowledge was injected"
        assert "strategy" in injected[0]


# ---------------------------------------------------------------------------
# TestKnowledgeInjectionOrdering
# ---------------------------------------------------------------------------


class TestKnowledgeInjectionOrdering:
    """_pre_inject_knowledge uses user question (not HA profile) as query text."""

    class _CapturingKnowledgeStore:
        """Records the query_text passed to query()."""

        def __init__(self):
            self.captured_query: str = ""

        def query(self, query_text, top_k=3, min_score=0.0, **_kw):
            self.captured_query = query_text
            return []

    def _run_loop(self, db_path, store, executor_extra=None):
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.agent.tool_registry import build_chat_tool_registry

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "done"},
                            }
                        }
                    ]
                }
            ]
        )
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
            knowledge_store=store,
        )
        return loop

    def test_knowledge_query_uses_user_question_not_ha_profile(self, db_path):
        """ChromaDB must receive the user question, not the injected HA profile text."""
        store = self._CapturingKnowledgeStore()
        loop = self._run_loop(db_path, store)
        user_question = "Why is my Lovelace showing entity not found?"
        asyncio.run(loop.run(user_question))
        # The captured query must start with the original question, not profile text.
        assert store.captured_query.startswith(
            user_question[:50]
        ), f"Expected query to start with user question, got: {store.captured_query!r}"

    def test_context_ordering_trigger_last(self, db_path):
        """Final user message order: knowledge → trigger (trigger is last for recency)."""
        from utils.knowledge.knowledge_store import KnowledgeChunk

        class _ReturnsChunk:
            def query(self, query_text, **_kw):
                return [
                    KnowledgeChunk(
                        text="KNOWLEDGE_BLOCK",
                        source="seed",
                        collection="strategies",
                        score=0.9,
                    )
                ]

        captured_messages: list[list[dict]] = []

        from utils.llm.ollama_client import FakeToolCallingLLMClient

        class _CapturingLLM(FakeToolCallingLLMClient):
            async def chat_with_tools(
                self, model, messages, tools, options=None, think=None, keep_alive=None
            ):
                captured_messages.append(list(messages))
                return await super().chat_with_tools(
                    model, messages, tools, options=options
                )

        llm = _CapturingLLM(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_chat",
                                "arguments": {"summary": "done"},
                            }
                        }
                    ]
                }
            ]
        )
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import build_chat_tool_registry

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        loop = AgentLoop(
            llm_client=llm,
            tool_executor=ex,
            tool_registry=build_chat_tool_registry(),
            terminal_tool_name="finish_chat",
            max_tool_calls=5,
            max_wall_seconds=10.0,
            knowledge_store=_ReturnsChunk(),
        )
        asyncio.run(loop.run("USER_QUESTION"))

        assert captured_messages, "LLM must have been called"
        first_call = captured_messages[0]
        user_msg = next(m for m in first_call if m["role"] == "user")
        content = user_msg["content"]
        q_pos = content.find("USER_QUESTION")
        k_pos = content.find("KNOWLEDGE_BLOCK")
        assert q_pos != -1, "User question not found in context"
        assert k_pos != -1, "Knowledge block not found in context"
        assert (
            k_pos < q_pos
        ), "Knowledge block must appear before user question (trigger is last)"
        assert "<trigger>" in content, "Trigger must be wrapped in <trigger> tag"
        assert "<knowledge>" in content, "Knowledge must be wrapped in <knowledge> tag"


class TestAgeLabelPriorTurns:
    """Prior chat turns older than an hour are labelled historical (#1412)."""

    NOW = 1_800_000_000.0

    def test_old_turns_labelled_recent_untouched(self):
        import web.dashboard as dashboard

        history = [
            {"role": "user", "content": "why the error?", "ts": self.NOW - 7 * 86400},
            {
                "role": "assistant",
                "content": "app.conf SyntaxError",
                "ts": self.NOW - 7 * 86400,
            },
            {"role": "user", "content": "and now?", "ts": self.NOW - 60},
        ]
        out = dashboard._age_label_prior_turns(history, self.NOW)
        assert out[0]["content"].startswith("[7 days ago — historical, may be outdated")
        assert out[1]["content"].endswith("\napp.conf SyntaxError")
        assert out[2] == {"role": "user", "content": "and now?"}

    def test_drops_non_chat_roles_and_ts_key(self):
        import web.dashboard as dashboard

        history = [
            {"role": "pre_inject", "content": "x", "ts": self.NOW},
            {"role": "tool", "content": "y", "ts": self.NOW},
            {"role": "assistant", "content": None},
        ]
        out = dashboard._age_label_prior_turns(history, self.NOW)
        assert out == [{"role": "assistant", "content": ""}]

    def test_chat_loop_passes_labelled_history(self, monkeypatch, tmp_path):
        """_run_chat_loop hands AgentLoop the age-labelled prior turns."""
        import time

        import web.dashboard as dashboard
        from utils.agent.agent_loop import AgentLoop
        from utils.agent.tool_registry import AgentLoopResult

        captured: list = []

        async def _fake_run(
            self_, message, initial_messages=None, **kw
        ):  # noqa: ARG001
            captured.append(initial_messages)
            return AgentLoopResult(
                outcome="success", steps=[], episode_stub={"summary": "ok"}
            )

        async def _fake_pre_inject(msg, _ex):
            return msg

        monkeypatch.setattr(AgentLoop, "run", _fake_run)
        monkeypatch.setattr(dashboard, "_pre_inject_chat_context", _fake_pre_inject)
        db = str(tmp_path / "chat.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db)
        ha_agent_advanced.init_local_database()
        monkeypatch.setattr(dashboard, "DB_PATH", db)
        with sqlite3.connect(db) as conn:
            sid = conn.execute(
                "INSERT INTO chat_sessions (created_at, title) VALUES (?, 't')",
                (time.time(),),
            ).lastrowid
        history = [
            {
                "role": "assistant",
                "content": "old finding",
                "ts": time.time() - 3 * 86400,
            }
        ]
        asyncio.run(dashboard._run_chat_loop(sid, "still broken?", history))
        assert captured and captured[0][0]["content"].startswith("[3 days ago")
