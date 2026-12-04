#!/usr/bin/env python3
"""HITL, autonomy gate, and notification tests — notifiers, pipeline gate, AutonomyGate levels."""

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


_ORIGINAL_CONFIG = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8123\n"
_FIXED_CONFIG = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8124\n"
_BAD_FIX = "http:\n  server_port: 8124\n"  # missing homeassistant: block
# ── utils/notify.py ──────────────────────────────────────────────────────────────


class TestFakeNotifier:
    def test_send_records_call(self):
        from utils.hitl.notify import FakeNotifier

        n = FakeNotifier()
        asyncio.run(n.send("subject", "body", {"notification_id": "x"}))
        assert len(n.sent) == 1
        assert n.sent[0]["subject"] == "subject"

    def test_send_records_payload(self):
        from utils.hitl.notify import FakeNotifier

        n = FakeNotifier()
        asyncio.run(
            n.send("s", "b", {"notification_id": "abc", "severity": "CRITICAL"})
        )
        assert n.sent[0]["payload"]["severity"] == "CRITICAL"

    def test_wait_for_approval_returns_true_when_configured(self):
        from utils.hitl.notify import FakeNotifier

        n = FakeNotifier(approve=True)
        result = asyncio.run(n.wait_for_approval("any-id"))
        assert result is True

    def test_wait_for_approval_returns_false_when_rejected(self):
        from utils.hitl.notify import FakeNotifier

        n = FakeNotifier(approve=False)
        result = asyncio.run(n.wait_for_approval("any-id"))
        assert result is False

    def test_multiple_sends_accumulate(self):
        from utils.hitl.notify import FakeNotifier

        n = FakeNotifier()
        asyncio.run(n.send("s1", "b1", {}))
        asyncio.run(n.send("s2", "b2", {}))
        assert len(n.sent) == 2


class TestFileNotifier:
    def test_send_writes_json_file(self, tmp_path):
        from utils.hitl.notify import FileNotifier
        import json

        n = FileNotifier(watch_dir=str(tmp_path))
        asyncio.run(n.send("Test subject", "Test body", {"notification_id": "nid-1"}))
        files = list(tmp_path.glob("*.json"))
        assert len(files) == 1
        data = json.loads(files[0].read_text())
        assert data["subject"] == "Test subject"
        assert data["notification_id"] == "nid-1"

    def test_send_creates_watch_dir_if_missing(self, tmp_path):
        from utils.hitl.notify import FileNotifier

        new_dir = tmp_path / "hitl"
        n = FileNotifier(watch_dir=str(new_dir))
        asyncio.run(n.send("s", "b", {"notification_id": "x"}))
        assert new_dir.exists()

    def test_wait_for_approval_resolves_approved(self, tmp_path):
        from utils.hitl.notify import FileNotifier

        n = FileNotifier(watch_dir=str(tmp_path), poll_interval=0.01)
        (tmp_path / "nid-ok.approved").touch()
        result = asyncio.run(n.wait_for_approval("nid-ok"))
        assert result is True

    def test_wait_for_approval_resolves_rejected(self, tmp_path):
        from utils.hitl.notify import FileNotifier

        n = FileNotifier(watch_dir=str(tmp_path), poll_interval=0.01)
        (tmp_path / "nid-no.rejected").touch()
        result = asyncio.run(n.wait_for_approval("nid-no"))
        assert result is False

    def test_resend_clears_stale_approved(self, tmp_path):
        from utils.hitl.notify import FileNotifier

        n = FileNotifier(watch_dir=str(tmp_path))
        asyncio.run(n.send("s", "b", {"notification_id": "card-1"}))
        (tmp_path / "card-1.approved").touch()
        asyncio.run(n.send("s2", "b2", {"notification_id": "card-1"}))
        assert not (tmp_path / "card-1.approved").exists()
        assert (tmp_path / "card-1.json").exists()

    def test_resend_clears_stale_rejected(self, tmp_path):
        from utils.hitl.notify import FileNotifier

        n = FileNotifier(watch_dir=str(tmp_path))
        asyncio.run(n.send("s", "b", {"notification_id": "card-2"}))
        (tmp_path / "card-2.rejected").touch()
        asyncio.run(n.send("s2", "b2", {"notification_id": "card-2"}))
        assert not (tmp_path / "card-2.rejected").exists()

    def test_resend_clears_multiple_stale_files(self, tmp_path):
        from utils.hitl.notify import FileNotifier

        n = FileNotifier(watch_dir=str(tmp_path))
        asyncio.run(n.send("s", "b", {"notification_id": "card-3"}))
        (tmp_path / "card-3.approved").touch()
        (tmp_path / "card-3.deferred").touch()
        asyncio.run(n.send("s2", "b2", {"notification_id": "card-3"}))
        assert not (tmp_path / "card-3.approved").exists()
        assert not (tmp_path / "card-3.deferred").exists()
        assert (tmp_path / "card-3.json").exists()


class TestGetNotifier:
    def test_default_returns_file_notifier(self, tmp_path):
        from utils.hitl.notify import FileNotifier, get_notifier

        n = get_notifier("file", notify_watch_dir=str(tmp_path))
        assert isinstance(n, FileNotifier)

    def test_ntfy_returns_ntfy_notifier(self, tmp_path):
        from utils.hitl.notify import NtfyNotifier, get_notifier

        n = get_notifier(
            "ntfy", notify_url="https://ntfy.sh/topic", notify_watch_dir=str(tmp_path)
        )
        assert isinstance(n, NtfyNotifier)

    def test_ntfy_wait_for_approval_delegates_to_file(self, tmp_path):
        from utils.hitl.notify import NtfyNotifier

        n = NtfyNotifier(url="https://ntfy.sh/topic", watch_dir=str(tmp_path))
        nid = "test-ntfy-approval"
        (tmp_path / f"{nid}.approved").write_text("")
        assert asyncio.run(n.wait_for_approval(nid)) is True

    def test_ntfy_wait_for_rejection_delegates_to_file(self, tmp_path):
        from utils.hitl.notify import NtfyNotifier

        n = NtfyNotifier(url="https://ntfy.sh/topic", watch_dir=str(tmp_path))
        nid = "test-ntfy-rejection"
        (tmp_path / f"{nid}.rejected").write_text("")
        assert asyncio.run(n.wait_for_approval(nid)) is False

    def test_webhook_returns_webhook_notifier(self):
        from utils.hitl.notify import WebhookNotifier, get_notifier

        n = get_notifier("webhook", notify_url="http://example.com/hook")
        assert isinstance(n, WebhookNotifier)

    def test_unknown_type_defaults_to_file(self, tmp_path):
        from utils.hitl.notify import FileNotifier, get_notifier

        n = get_notifier("unknown_type", notify_watch_dir=str(tmp_path))
        assert isinstance(n, FileNotifier)


# ── HITL config keys ─────────────────────────────────────────────────────────────


class TestHitlConfigKeys:
    def test_notifier_default(self, isolated_config):
        importlib.reload(sys.modules["config"])
        import config

        assert config.NOTIFIER == "file"

    def test_notify_url_default(self, isolated_config):
        importlib.reload(sys.modules["config"])
        import config

        assert config.NOTIFY_URL == ""

    def test_notify_watch_dir_default(self, isolated_config):
        importlib.reload(sys.modules["config"])
        import config

        assert Path(config.NOTIFY_WATCH_DIR).is_absolute()
        assert Path(config.NOTIFY_WATCH_DIR).name == "hitl"

    def test_notifier_from_yaml(self, isolated_config):
        isolated_config.write_text(yaml.dump({"agent": {"notifier": "ntfy"}}))
        importlib.reload(sys.modules["config"])
        import config

        assert config.NOTIFIER == "ntfy"

    def test_notify_url_from_yaml(self, isolated_config):
        isolated_config.write_text(
            yaml.dump({"agent": {"notify_url": "http://ntfy.sh/pueo"}})
        )
        importlib.reload(sys.modules["config"])
        import config

        assert config.NOTIFY_URL == "http://ntfy.sh/pueo"

    def test_notify_watch_dir_from_yaml(self, isolated_config):
        isolated_config.write_text(
            yaml.dump({"agent": {"notify_watch_dir": "/var/pueo/hitl/"}})
        )
        importlib.reload(sys.modules["config"])
        import config

        assert config.NOTIFY_WATCH_DIR == "/var/pueo/hitl/"


# ── HITL pipeline gate ────────────────────────────────────────────────────────────


class TestHitlPipelineGate:
    @pytest.fixture
    def ssh_ok(self):
        from utils.ha.ssh_client import FakeSSHClient

        return FakeSSHClient(
            file_contents={"/config/configuration.yaml": _ORIGINAL_CONFIG},
            command_results={
                "ha backup new": (0, "Slug: hitl-slug-1\n", ""),
                "ha core check": (0, "", ""),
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

        path = str(tmp_path / "hitl_test.db")
        monkeypatch.setattr(ha_agent_sandbox_engine, "DB_PATH", path)
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(
            ha_agent_advanced, "BACKUP_LOCAL_DIR", str(tmp_path / "backups")
        )
        return path

    @pytest.fixture
    def llm_critical(self):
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
                                    "description": "Fix CRITICAL YAML error in configuration",
                                },
                            }
                        }
                    ]
                }
            ]
        )

    @pytest.fixture
    def llm_low_fix(self):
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
                                    "description": "Fix deprecated config key",
                                },
                            }
                        }
                    ]
                }
            ]
        )

    def test_critical_issue_sends_notification(self, ssh_ok, llm_critical, db_path):
        from utils.hitl.notify import FakeNotifier
        from utils.agent.autonomy import FakeAutonomyGate

        notifier = FakeNotifier(approve=True)
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok, llm_client=llm_critical, notifier=notifier, gate=gate
            )
        )
        assert len(notifier.sent) == 1

    def test_critical_issue_notification_contains_severity(
        self, ssh_ok, llm_critical, db_path
    ):
        from utils.hitl.notify import FakeNotifier
        from utils.agent.autonomy import FakeAutonomyGate

        notifier = FakeNotifier(approve=True)
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok, llm_client=llm_critical, notifier=notifier, gate=gate
            )
        )
        assert "apply_fix" in notifier.sent[0]["subject"]
        assert "CRITICAL" in notifier.sent[0]["subject"]

    def test_approval_queues_fix_with_payload(self, ssh_ok, llm_critical, db_path):
        """When HITL is needed, apply_fix queues the notification with the YAML payload
        and the agent loop exits immediately — backup runs in the dashboard on approval.
        """
        from utils.hitl.notify import FakeNotifier
        from utils.agent.autonomy import FakeAutonomyGate

        notifier = FakeNotifier(approve=True)
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=True)
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok, llm_client=llm_critical, notifier=notifier, gate=gate
            )
        )
        # HITL notification should have been sent with fix embedded — no backup yet
        assert len(notifier.sent) == 1
        assert "pending_fix_yaml" in notifier.sent[0]["payload"]
        assert not any("ha backup new" in cmd for cmd in ssh_ok.commands_run)

    def test_rejection_aborts_backup(self, ssh_ok, llm_critical, db_path):
        from utils.hitl.notify import FakeNotifier
        from utils.agent.autonomy import FakeAutonomyGate

        notifier = FakeNotifier(approve=False)
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=False)
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok, llm_client=llm_critical, notifier=notifier, gate=gate
            )
        )
        assert not any("ha backup new" in cmd for cmd in ssh_ok.commands_run)

    def test_rejection_records_state(self, ssh_ok, llm_critical, db_path):
        from utils.hitl.notify import FakeNotifier
        from utils.agent.autonomy import FakeAutonomyGate
        import sqlite3 as sqlite3_mod

        notifier = FakeNotifier(approve=False)
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=False)
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok, llm_client=llm_critical, notifier=notifier, gate=gate
            )
        )
        with sqlite3_mod.connect(db_path) as conn:
            action = conn.execute("SELECT action_taken FROM state_history").fetchone()
        assert action is not None
        # Loop exits with awaiting_approval when HITL is needed — fix runs in dashboard
        assert action[0] == "awaiting_approval"

    def test_low_severity_no_notification_sent(self, ssh_ok, llm_low_fix, db_path):
        from utils.hitl.notify import FakeNotifier
        from utils.agent.autonomy import FakeAutonomyGate

        notifier = FakeNotifier(approve=True)
        gate = FakeAutonomyGate(auto_execute_result=True)
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok, llm_client=llm_low_fix, notifier=notifier, gate=gate
            )
        )
        assert len(notifier.sent) == 0

    def test_low_severity_proceeds_directly_to_backup(
        self, ssh_ok, llm_low_fix, db_path
    ):
        from utils.hitl.notify import FakeNotifier
        from utils.agent.autonomy import FakeAutonomyGate

        notifier = FakeNotifier(approve=True)
        gate = FakeAutonomyGate(auto_execute_result=True)
        from agents import ha_agent_sandbox_engine

        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh_ok, llm_client=llm_low_fix, notifier=notifier, gate=gate
            )
        )
        assert any("ha backup new" in cmd for cmd in ssh_ok.commands_run)


# ── AutonomyGate config keys ──────────────────────────────────────────────────────


class TestAutonomyConfigKeys:
    def test_autonomy_level_default(self, isolated_config):
        importlib.reload(sys.modules["config"])
        import config

        assert config.AUTONOMY_LEVEL == 1

    def test_autonomy_level_from_yaml(self, isolated_config):
        isolated_config.write_text(yaml.dump({"agent": {"autonomy_level": 4}}))
        importlib.reload(sys.modules["config"])
        import config

        assert config.AUTONOMY_LEVEL == 4

    def test_netalertx_mode_diagnose_maps_to_level0(self, isolated_config):
        isolated_config.write_text(yaml.dump({"netalertx": {"mode": "diagnose"}}))
        importlib.reload(sys.modules["config"])
        import config

        assert config.AUTONOMY_LEVEL == 0

    def test_netalertx_mode_auto_fix_maps_to_level2(self, isolated_config):
        isolated_config.write_text(yaml.dump({"netalertx": {"mode": "auto_fix"}}))
        importlib.reload(sys.modules["config"])
        import config

        assert config.AUTONOMY_LEVEL == 2

    def test_netalertx_mode_autonomous_maps_to_level3(self, isolated_config):
        isolated_config.write_text(yaml.dump({"netalertx": {"mode": "autonomous"}}))
        importlib.reload(sys.modules["config"])
        import config

        assert config.AUTONOMY_LEVEL == 3

    def test_agent_autonomy_level_takes_precedence_over_netalertx_mode(
        self, isolated_config
    ):
        isolated_config.write_text(
            yaml.dump(
                {"agent": {"autonomy_level": 3}, "netalertx": {"mode": "diagnose"}}
            )
        )
        importlib.reload(sys.modules["config"])
        import config

        assert config.AUTONOMY_LEVEL == 3


# ── Dashboard config ──────────────────────────────────────────────────────────────


class TestDashboardConfig:
    def test_dashboard_port_default(self, isolated_config):
        importlib.reload(sys.modules["config"])
        import config

        assert config.DASHBOARD_PORT == 8080

    def test_dashboard_port_from_yaml(self, isolated_config):
        isolated_config.write_text(yaml.dump({"agent": {"dashboard_port": 9090}}))
        importlib.reload(sys.modules["config"])
        import config

        assert config.DASHBOARD_PORT == 9090


# ── AutonomyGate ──────────────────────────────────────────────────────────────────


class TestAutonomyGate:
    # ── should_auto_execute: 5 levels × 4 risks ──────────────────────────────────

    def test_level0_never_auto_executes(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel

        gate = AutonomyGate(level=0)
        for risk in RiskLevel:
            assert gate.should_auto_execute(risk) is False

    def test_level1_never_auto_executes(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel

        gate = AutonomyGate(level=1)
        for risk in RiskLevel:
            assert gate.should_auto_execute(risk) is False

    def test_level2_auto_executes_low_only(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel

        gate = AutonomyGate(level=2)
        assert gate.should_auto_execute(RiskLevel.LOW) is True
        assert gate.should_auto_execute(RiskLevel.MEDIUM) is False
        assert gate.should_auto_execute(RiskLevel.HIGH) is False
        assert gate.should_auto_execute(RiskLevel.CRITICAL) is False

    def test_level3_auto_executes_except_critical(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel

        gate = AutonomyGate(level=3)
        assert gate.should_auto_execute(RiskLevel.LOW) is True
        assert gate.should_auto_execute(RiskLevel.MEDIUM) is True
        assert gate.should_auto_execute(RiskLevel.HIGH) is True
        assert gate.should_auto_execute(RiskLevel.CRITICAL) is False

    def test_level4_auto_executes_all_risks(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel

        gate = AutonomyGate(level=4)
        for risk in RiskLevel:
            assert gate.should_auto_execute(risk) is True

    def test_invalid_level_raises(self):
        from utils.agent.autonomy import AutonomyGate

        for bad in (-1, 5, "3"):
            with pytest.raises(ValueError):
                AutonomyGate(level=bad)

    # ── should_ask_preference ────────────────────────────────────────────────────

    def test_levels_0_1_2_ask_preference(self):
        from utils.agent.autonomy import AutonomyGate

        for level in [0, 1, 2]:
            assert AutonomyGate(level=level).should_ask_preference("context") is True

    def test_level3_does_not_ask_preference(self):
        from utils.agent.autonomy import AutonomyGate

        assert AutonomyGate(level=3).should_ask_preference("context") is False

    def test_level4_does_not_ask_preference(self):
        from utils.agent.autonomy import AutonomyGate

        assert AutonomyGate(level=4).should_ask_preference("context") is False

    # ── require_approval short-circuits ─────────────────────────────────────────

    def test_level0_rejects_without_notifying_for_all_risks(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=0)
        for risk in RiskLevel:
            notifier = FakeNotifier(approve=True)
            result = asyncio.run(
                gate.require_approval(
                    "s", "b", {"notification_id": "x"}, notifier, risk
                )
            )
            assert result is False
            assert len(notifier.sent) == 0

    def test_level3_approves_low_without_notifying(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=3)
        notifier = FakeNotifier(approve=False)
        result = asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "x"}, notifier, RiskLevel.LOW
            )
        )
        assert result is True
        assert len(notifier.sent) == 0

    def test_level3_approves_medium_without_notifying(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=3)
        notifier = FakeNotifier(approve=False)
        result = asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "x"}, notifier, RiskLevel.MEDIUM
            )
        )
        assert result is True
        assert len(notifier.sent) == 0

    def test_level3_approves_high_without_notifying(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=3)
        notifier = FakeNotifier(approve=False)
        result = asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "x"}, notifier, RiskLevel.HIGH
            )
        )
        assert result is True
        assert len(notifier.sent) == 0

    def test_level3_notifies_for_critical_and_approves(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=3)
        notifier = FakeNotifier(approve=True)
        result = asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "test-id"}, notifier, RiskLevel.CRITICAL
            )
        )
        assert result is True
        assert len(notifier.sent) == 1

    def test_level3_notifies_for_critical_and_rejects(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=3)
        notifier = FakeNotifier(approve=False)
        result = asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "test-id"}, notifier, RiskLevel.CRITICAL
            )
        )
        assert result is False
        assert len(notifier.sent) == 1

    def test_level2_approves_low_without_notifying(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=2)
        notifier = FakeNotifier(approve=False)
        result = asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "x"}, notifier, RiskLevel.LOW
            )
        )
        assert result is True
        assert len(notifier.sent) == 0

    def test_level2_notifies_for_medium(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=2)
        notifier = FakeNotifier(approve=True)
        asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "x"}, notifier, RiskLevel.MEDIUM
            )
        )
        assert len(notifier.sent) == 1

    def test_level2_notifies_for_high(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=2)
        notifier = FakeNotifier(approve=True)
        asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "x"}, notifier, RiskLevel.HIGH
            )
        )
        assert len(notifier.sent) == 1

    def test_level2_notifies_for_critical(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=2)
        notifier = FakeNotifier(approve=True)
        asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "x"}, notifier, RiskLevel.CRITICAL
            )
        )
        assert len(notifier.sent) == 1

    def test_level1_notifies_for_all_risks(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=1)
        for risk in RiskLevel:
            notifier = FakeNotifier(approve=True)
            asyncio.run(
                gate.require_approval(
                    "s", "b", {"notification_id": "x"}, notifier, risk
                )
            )
            assert len(notifier.sent) == 1, f"level 1 should notify for {risk.name}"

    def test_require_approval_waits_until_approved(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=1)
        notifier = FakeNotifier(approve=True)
        result = asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "x"}, notifier, RiskLevel.HIGH
            )
        )
        assert result is True
        assert len(notifier.sent) == 1

    def test_require_approval_waits_until_rejected(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=1)
        notifier = FakeNotifier(approve=False)
        result = asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "x"}, notifier, RiskLevel.HIGH
            )
        )
        assert result is False
        assert len(notifier.sent) == 1

    def test_require_approval_logs_hitl_wait_and_result(self, caplog):
        import logging
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=1)
        notifier = FakeNotifier(approve=True)
        with caplog.at_level(logging.INFO):
            result = asyncio.run(
                gate.require_approval(
                    subject="test action",
                    body="test body",
                    payload={"notification_id": "test_nid"},
                    notifier=notifier,
                    risk=RiskLevel.HIGH,
                )
            )
        assert result is True
        messages = [r.message for r in caplog.records]
        assert any("hitl_waiting_for_approval" in m for m in messages)
        assert any("hitl_approval_received" in m for m in messages)

    # ── done criteria — level 1: no SSH writes ───────────────────────────────────

    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        from agents import ha_agent_sandbox_engine
        from agents import ha_agent_advanced

        path = str(tmp_path / "autonomy_gate_test.db")
        monkeypatch.setattr(ha_agent_sandbox_engine, "DB_PATH", path)
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(
            ha_agent_advanced, "BACKUP_LOCAL_DIR", str(tmp_path / "backups")
        )
        return path

    def test_level1_sandbox_pipeline_produces_no_ssh_writes(self, db_path):
        from utils.agent.autonomy import AutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from agents import ha_agent_sandbox_engine

        ssh = FakeSSHClient(
            file_contents={"/config/configuration.yaml": _ORIGINAL_CONFIG},
            command_results={
                "ha backup new": (0, "Slug: s1\n", ""),
                "ha core check": (0, "", ""),
                "ha core restart": (0, "", ""),
                "mkdir": (0, "", ""),
                "mv": (0, "", ""),
                "cp": (0, "", ""),
            },
        )
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "apply_fix",
                                "arguments": {
                                    "yaml_content": _FIXED_CONFIG,
                                    "description": "Fix deprecated key",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        gate = AutonomyGate(level=0)
        notifier = FakeNotifier(approve=True)
        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh, llm_client=llm, gate=gate, notifier=notifier
            )
        )
        assert ssh.written_files == {}

    # ── done criteria — level 4: full pipeline for apply_fix ─────────────────────

    def test_level4_warning_severity_runs_without_hitl(self, db_path):
        from utils.agent.autonomy import AutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from agents import ha_agent_sandbox_engine

        ssh = FakeSSHClient(
            file_contents={"/config/configuration.yaml": _ORIGINAL_CONFIG},
            command_results={
                "ha backup new": (0, "Slug: s1\n", ""),
                "ha core check": (0, "", ""),
                "ha core restart": (0, "", ""),
                "mkdir": (0, "", ""),
                "mv": (0, "", ""),
                "cp": (0, "", ""),
            },
        )
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "apply_fix",
                                "arguments": {
                                    "yaml_content": _FIXED_CONFIG,
                                    "description": "Fix deprecated key",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        gate = AutonomyGate(level=3)
        notifier = FakeNotifier(approve=True)
        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh, llm_client=llm, gate=gate, notifier=notifier
            )
        )
        assert len(notifier.sent) == 0
        assert any("ha backup new" in cmd for cmd in ssh.commands_run)

    def test_level4_apply_fix_commits_config_without_hitl(self, db_path):
        from utils.agent.autonomy import AutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from config import CONFIG_REMOTE_PATH
        from agents import ha_agent_sandbox_engine

        ssh = FakeSSHClient(
            file_contents={"/config/configuration.yaml": _ORIGINAL_CONFIG},
            command_results={
                "ha backup new": (0, "Slug: s1\n", ""),
                "ha core check": (0, "", ""),
                "ha core restart": (0, "", ""),
                "mkdir": (0, "", ""),
                "mv": (0, "", ""),
                "cp": (0, "", ""),
            },
        )
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "apply_fix",
                                "arguments": {
                                    "yaml_content": _FIXED_CONFIG,
                                    "description": "Fix config error",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        gate = AutonomyGate(level=3)
        notifier = FakeNotifier(approve=True)
        ha_agent_sandbox_engine.init_local_database()
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh, llm_client=llm, gate=gate, notifier=notifier
            )
        )
        assert len(notifier.sent) == 0
        assert CONFIG_REMOTE_PATH in ssh.written_files

    # ── queue_for_approval ───────────────────────────────────────────────────────

    def test_queue_for_approval_level1_returns_false_without_notifying(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=0)
        notifier = FakeNotifier()
        result = asyncio.run(
            gate.queue_for_approval("s", "b", {}, notifier, RiskLevel.HIGH)
        )
        assert result is False
        assert len(notifier.sent) == 0

    def test_queue_for_approval_level4_returns_true_without_notifying_for_high(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=3)
        notifier = FakeNotifier()
        result = asyncio.run(
            gate.queue_for_approval("s", "b", {}, notifier, RiskLevel.HIGH)
        )
        assert result is True
        assert len(notifier.sent) == 0

    def test_queue_for_approval_level3_returns_true_for_low_without_notifying(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=2)
        notifier = FakeNotifier()
        result = asyncio.run(
            gate.queue_for_approval("s", "b", {}, notifier, RiskLevel.LOW)
        )
        assert result is True
        assert len(notifier.sent) == 0

    def test_queue_for_approval_level2_sends_notification_and_returns_false(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=1)
        notifier = FakeNotifier()
        result = asyncio.run(
            gate.queue_for_approval(
                "subject",
                "body",
                {"notification_id": "abc"},
                notifier,
                RiskLevel.HIGH,
            )
        )
        assert result is False
        assert len(notifier.sent) == 1

    def test_queue_for_approval_level3_sends_notification_for_high(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=2)
        notifier = FakeNotifier()
        result = asyncio.run(
            gate.queue_for_approval(
                "subject",
                "body",
                {"notification_id": "xyz"},
                notifier,
                RiskLevel.HIGH,
            )
        )
        assert result is False
        assert len(notifier.sent) == 1

    def test_fake_gate_should_ask_preference_reflects_auto_execute(self):
        from utils.agent.autonomy import FakeAutonomyGate

        assert (
            FakeAutonomyGate(auto_execute_result=True).should_ask_preference("ctx")
            is False
        )
        assert (
            FakeAutonomyGate(auto_execute_result=False).should_ask_preference("ctx")
            is True
        )


class TestAutonomyGateLevel4:
    """Level 4 FULL_AUTONOMOUS: auto-executes all risks including CRITICAL."""

    def test_level4_auto_executes_all_risks(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel

        gate = AutonomyGate(level=4)
        for risk in RiskLevel:
            assert gate.should_auto_execute(risk) is True, f"should auto-execute {risk}"

    def test_level4_require_approval_approves_critical_without_notifying(self):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=4)
        notifier = FakeNotifier(approve=False)
        result = asyncio.run(
            gate.require_approval(
                "s", "b", {"notification_id": "x"}, notifier, RiskLevel.CRITICAL
            )
        )
        assert result is True
        assert len(notifier.sent) == 0

    def test_level4_queue_for_approval_returns_true_for_critical_without_notifying(
        self,
    ):
        from utils.agent.autonomy import AutonomyGate, RiskLevel
        from utils.hitl.notify import FakeNotifier

        gate = AutonomyGate(level=4)
        notifier = FakeNotifier()
        result = asyncio.run(
            gate.queue_for_approval("s", "b", {}, notifier, RiskLevel.CRITICAL)
        )
        assert result is True
        assert len(notifier.sent) == 0

    def test_level4_level_property_returns_full_autonomous(self):
        from utils.agent.autonomy import AutonomyGate, AutonomyLevel

        gate = AutonomyGate(level=4)
        assert gate.level == AutonomyLevel.FULL_AUTONOMOUS


class TestAutonomyGateLevelProperty:
    """AutonomyGate.level property exposes the current level."""

    def test_level_property_matches_constructor_arg(self):
        from utils.agent.autonomy import AutonomyGate, AutonomyLevel

        assert AutonomyGate(level=0).level == AutonomyLevel.REPORT_ONLY
        assert AutonomyGate(level=1).level == AutonomyLevel.SUGGEST
        assert AutonomyGate(level=2).level == AutonomyLevel.GUIDED
        assert AutonomyGate(level=3).level == AutonomyLevel.AUTONOMOUS
        assert AutonomyGate(level=4).level == AutonomyLevel.FULL_AUTONOMOUS


class TestMarkCardSentDescription:
    """mark_card_sent ON CONFLICT updates the description so the row stays current."""

    def _make_db(self, tmp_path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(str(tmp_path / "test.db"))
        conn.execute(
            """
            CREATE TABLE hitl_suppression (
                card_key         TEXT PRIMARY KEY,
                card_type        TEXT NOT NULL DEFAULT '',
                description      TEXT NOT NULL DEFAULT '',
                first_sent_at    REAL NOT NULL DEFAULT 0,
                last_sent_at     REAL NOT NULL DEFAULT 0,
                send_count       INTEGER NOT NULL DEFAULT 1,
                last_action      TEXT,
                last_action_at   REAL,
                rejection_count  INTEGER NOT NULL DEFAULT 0,
                next_allowed_at  REAL,
                known_issue      INTEGER NOT NULL DEFAULT 0,
                known_issue_note TEXT,
                resolved_at      REAL
            )
            """
        )
        conn.commit()
        return conn

    def test_description_updated_on_conflict(self, tmp_path):
        """Second mark_card_sent call with a newer description overwrites the old one."""
        from utils.hitl.hitl_tracker import mark_card_sent

        conn = self._make_db(tmp_path)
        mark_card_sent(conn, "update:update.foo", "update", "foo 0.1.0 → 0.2.0")
        mark_card_sent(conn, "update:update.foo", "update", "foo 0.2.0 → 0.3.0")

        row = conn.execute(
            "SELECT description, send_count FROM hitl_suppression WHERE card_key = ?",
            ("update:update.foo",),
        ).fetchone()
        assert row[0] == "foo 0.2.0 → 0.3.0", "description should be updated to latest"
        assert row[1] == 2, "send_count should increment"


# ── netalertx.* config keys ─────────────────────────────────────────────────────


class TestEntityHasPendingCard:
    """Unit tests for entity_has_pending_card helper."""

    def _make_db(self, tmp_path):
        import sqlite3

        conn = sqlite3.connect(str(tmp_path / "hitl.db"))
        conn.execute(
            """
            CREATE TABLE hitl_suppression (
                card_key TEXT PRIMARY KEY,
                card_type TEXT DEFAULT '',
                description TEXT DEFAULT '',
                first_sent_at REAL,
                last_sent_at REAL,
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
        )
        conn.commit()
        return conn

    def test_no_rows_returns_false(self, tmp_path):
        from utils.hitl.hitl_tracker import entity_has_pending_card

        conn = self._make_db(tmp_path)
        assert not entity_has_pending_card(conn, "sensor.foo", ("ha_config_issue:",))

    def test_exact_single_entity_key(self, tmp_path):
        from utils.hitl.hitl_tracker import entity_has_pending_card, mark_card_sent

        conn = self._make_db(tmp_path)
        mark_card_sent(conn, "dashboard_entity:sensor.foo", "dashboard_entity", "x")
        assert entity_has_pending_card(conn, "sensor.foo", ("dashboard_entity:",))

    def test_multi_entity_key_member(self, tmp_path):
        """Entity is one of several ids in a ha_config_issue: key."""
        from utils.hitl.hitl_tracker import entity_has_pending_card, mark_card_sent

        conn = self._make_db(tmp_path)
        mark_card_sent(conn, "ha_config_issue:fan.a:sensor.b", "ha_config_issue", "x")
        assert entity_has_pending_card(conn, "fan.a", ("ha_config_issue:",))
        assert entity_has_pending_card(conn, "sensor.b", ("ha_config_issue:",))
        assert not entity_has_pending_card(conn, "sensor.c", ("ha_config_issue:",))

    def test_resolved_card_does_not_block(self, tmp_path):
        """A resolved card does not suppress re-investigation."""
        import time
        from utils.hitl.hitl_tracker import (
            entity_has_pending_card,
            mark_card_sent,
            mark_card_resolved,
        )

        conn = self._make_db(tmp_path)
        mark_card_sent(conn, "ha_config_issue:sensor.foo", "ha_config_issue", "x")
        mark_card_resolved(conn, "ha_config_issue:sensor.foo")
        assert not entity_has_pending_card(conn, "sensor.foo", ("ha_config_issue:",))

    def test_multiple_prefixes(self, tmp_path):
        """Checks both ha_config_issue: and dashboard_entity: prefixes."""
        from utils.hitl.hitl_tracker import entity_has_pending_card, mark_card_sent

        conn = self._make_db(tmp_path)
        mark_card_sent(conn, "dashboard_entity:switch.bar", "dashboard_entity", "x")
        assert entity_has_pending_card(
            conn, "switch.bar", ("ha_config_issue:", "dashboard_entity:")
        )
        assert not entity_has_pending_card(
            conn, "switch.baz", ("ha_config_issue:", "dashboard_entity:")
        )
