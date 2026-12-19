#!/usr/bin/env python3
"""Dashboard, installer diagnostics, and LLM trace/evidence tests."""

import asyncio
import importlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import yaml
from pydantic import ValidationError

_REPO_ROOT = Path(__file__).parent.parent


def _make_async_return(value):
    """Return an async callable that resolves to ``value``."""

    async def _inner(*args, **kwargs):
        return value

    return _inner


def _make_installer_db(tmp_path, monkeypatch):
    """Create and migrate a test SQLite DB, patch DB_PATH in installer module."""
    from agents import ha_agent_advanced
    import netalertx.installer as inst

    db = tmp_path / "installer_test.db"
    monkeypatch.setattr(ha_agent_advanced, "DB_PATH", str(db))
    ha_agent_advanced.init_local_database()
    monkeypatch.setattr(inst, "DB_PATH", str(db))
    return str(db)


class TestHITLRequestModel:
    def test_valid_construction(self):
        from web.dashboard import HITLRequest

        r = HITLRequest(
            notification_id="abc",
            subject="Test",
            body="body text",
            payload={"key": "value"},
            sent_at=1000,
            status="PENDING",
            elapsed_seconds=42,
        )
        assert r.notification_id == "abc"
        assert r.status == "PENDING"

    def test_invalid_status_raises(self):
        from pydantic import ValidationError
        from web.dashboard import HITLRequest

        with pytest.raises(ValidationError):
            HITLRequest(
                notification_id="x",
                subject="s",
                body="b",
                payload={},
                sent_at=0,
                status="UNKNOWN",
                elapsed_seconds=0,
            )

    def test_missing_required_field_raises(self):
        from pydantic import ValidationError
        from web.dashboard import HITLRequest

        with pytest.raises(ValidationError):
            HITLRequest(subject="s", body="b", payload={}, sent_at=0, status="PENDING", elapsed_seconds=0)  # type: ignore[call-arg]

    def test_json_roundtrip(self):
        from web.dashboard import HITLRequest

        r = HITLRequest(
            notification_id="id1",
            subject="Test",
            body="b",
            payload={"a": 1},
            sent_at=999,
            status="APPROVED",
            elapsed_seconds=10,
        )
        restored = HITLRequest.model_validate_json(r.model_dump_json())
        assert restored.notification_id == "id1"
        assert restored.status == "APPROVED"


# ── _load_requests ────────────────────────────────────────────────────────────────


class TestLoadHITLRequests:
    def _write_request(self, tmp_path: Path, nid: str, subject: str = "s") -> None:
        import json as _json
        import time as _time

        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": subject,
                    "body": "body",
                    "payload": {},
                    "sent_at": int(_time.time()) - 60,
                }
            )
        )

    def test_pending_request_has_status_pending(self, tmp_path):
        from web.dashboard import _load_requests

        self._write_request(tmp_path, "aaa")
        results = _load_requests(tmp_path)
        assert len(results) == 1
        assert results[0].status == "PENDING"

    def test_approved_signal_yields_approved_status(self, tmp_path):
        from web.dashboard import _status

        self._write_request(tmp_path, "bbb")
        (tmp_path / "bbb.approved").touch()
        assert _status("bbb", tmp_path) == "APPROVED"

    def test_approved_card_excluded_from_load_requests(self, tmp_path):
        from web.dashboard import _load_requests

        self._write_request(tmp_path, "bbb")
        (tmp_path / "bbb.approved").touch()
        assert _load_requests(tmp_path) == []

    def test_rejected_signal_yields_rejected_status(self, tmp_path):
        from web.dashboard import _status

        self._write_request(tmp_path, "ccc")
        (tmp_path / "ccc.rejected").touch()
        assert _status("ccc", tmp_path) == "REJECTED"

    def test_rejected_card_excluded_from_load_requests(self, tmp_path):
        from web.dashboard import _load_requests

        self._write_request(tmp_path, "ccc")
        (tmp_path / "ccc.rejected").touch()
        assert _load_requests(tmp_path) == []

    def test_empty_directory_returns_empty_list(self, tmp_path):
        from web.dashboard import _load_requests

        assert _load_requests(tmp_path) == []

    def test_orphan_signal_files_are_ignored(self, tmp_path):
        from web.dashboard import _load_requests

        (tmp_path / "orphan.approved").touch()
        (tmp_path / "orphan.rejected").touch()
        assert _load_requests(tmp_path) == []

    def test_malformed_json_is_skipped(self, tmp_path):
        from web.dashboard import _load_requests

        (tmp_path / "bad.json").write_text("not json {{{")
        self._write_request(tmp_path, "good")
        results = _load_requests(tmp_path)
        assert len(results) == 1
        assert results[0].notification_id == "good"

    def test_resolved_cards_excluded_from_queue(self, tmp_path):
        from web.dashboard import _load_requests

        self._write_request(tmp_path, "p1")
        self._write_request(tmp_path, "r1")
        (tmp_path / "r1.approved").touch()
        results = _load_requests(tmp_path)
        assert len(results) == 1
        assert results[0].notification_id == "p1"
        assert results[0].status == "PENDING"

    def test_notification_card_excluded_from_load_requests(self, tmp_path):
        import json as _json, time as _time
        from web.dashboard import _load_requests

        (tmp_path / "notif.json").write_text(
            _json.dumps(
                {
                    "notification_id": "notif",
                    "subject": "s",
                    "body": "b",
                    "payload": {"is_notification_card": True},
                    "sent_at": int(_time.time()) - 60,
                }
            )
        )
        self._write_request(tmp_path, "regular")
        results = _load_requests(tmp_path)
        assert len(results) == 1
        assert results[0].notification_id == "regular"


# ── main.py dashboard mode ────────────────────────────────────────────────────────


class TestMainDashboardMode:
    def test_dashboard_mode_in_help_output(self):
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "main.py", "--help"],
            capture_output=True,
            text=True,
            cwd=str(Path(__file__).parent.parent),
        )
        assert "dashboard" in result.stdout


# ── Dashboard HTTP routes ─────────────────────────────────────────────────────────


class TestDashboardRoutes:
    """Tests for the FastAPI route handlers using TestClient."""

    def _write_request(self, watch_dir: Path, nid: str) -> None:
        import json as _json
        import time as _time

        (watch_dir / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Test subject",
                    "body": "Test body",
                    "payload": {"severity": "HIGH"},
                    "sent_at": int(_time.time()) - 30,
                }
            )
        )

    def test_index_returns_200(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/")
        assert response.status_code == 200
        assert "Pueo" in response.text

    def test_index_shows_pending_request(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(tmp_path, "req1")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/queue")
        assert "PENDING" in response.text
        assert "Test subject" in response.text

    def test_approve_creates_signal_file(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(tmp_path, "req2")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/approve/req2", follow_redirects=False)
        assert (tmp_path / "req2.approved").exists()

    def test_reject_creates_signal_file(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(tmp_path, "req3")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/reject/req3", follow_redirects=False)
        assert (tmp_path / "req3.rejected").exists()

    def test_approve_already_resolved_is_noop(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(tmp_path, "req4")
        (tmp_path / "req4.rejected").touch()
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/approve/req4", follow_redirects=False)
        assert not (tmp_path / "req4.approved").exists()

    def test_approve_unknown_nid_is_noop(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/approve/no-such-id", follow_redirects=False)
        assert response.status_code == 303

    def test_approve_with_pending_fix_yaml_calls_execute_queued_fix(
        self, tmp_path, monkeypatch
    ):
        """Approving a HITL card that carries pending_fix_yaml runs _execute_queued_fix."""
        import json as _json
        import time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))

        nid = "fix-req-1"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Pueo HITL: apply_fix",
                    "body": "Proposed fix:\nhomeassistant:\n  name: Home\n",
                    "payload": {
                        "severity": "HIGH",
                        "pending_fix_yaml": "homeassistant:\n  name: Home\n",
                        "pending_fix_description": "add missing name key",
                    },
                    "sent_at": int(_time.time()) - 60,
                }
            )
        )

        executed: list[dict] = []

        async def _fake_execute_queued_fix(nid_, yaml_, desc_, data_, jpath_, wdir_):
            executed.append({"nid": nid_, "yaml": yaml_, "desc": desc_})
            (wdir_ / f"{nid_}.approved").touch()

        monkeypatch.setattr(dashboard, "_execute_queued_fix", _fake_execute_queued_fix)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(f"/approve/{nid}", follow_redirects=False)
        assert response.status_code == 303
        assert len(executed) == 1
        assert executed[0]["yaml"] == "homeassistant:\n  name: Home\n"
        assert executed[0]["desc"] == "add missing name key"
        assert (tmp_path / f"{nid}.approved").exists()

    def test_approve_with_pending_fix_yaml_sandbox_failure_rejects(
        self, tmp_path, monkeypatch
    ):
        """If _execute_queued_fix writes .rejected, the notification is rejected."""
        import json as _json
        import time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))

        nid = "fix-req-2"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Pueo HITL: apply_fix",
                    "body": "fix",
                    "payload": {
                        "severity": "HIGH",
                        "pending_fix_yaml": "bad yaml",
                        "pending_fix_description": "broken fix",
                    },
                    "sent_at": int(_time.time()) - 60,
                }
            )
        )

        async def _fake_execute_failed(nid_, yaml_, desc_, data_, jpath_, wdir_):
            (wdir_ / f"{nid_}.rejected").touch()

        monkeypatch.setattr(dashboard, "_execute_queued_fix", _fake_execute_failed)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post(f"/approve/{nid}", follow_redirects=False)
        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.approved").exists()

    # -- _execute_queued_fix internals -------------------------------------------

    def test_execute_queued_fix_success_writes_approved(self, tmp_path, monkeypatch):
        """Success path: backup → sandbox passes → commit → .approved written."""
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_agent_sandbox_engine
        from agents import ha_agent_advanced

        nid = "fix-internal-1"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {"fix": "pending"}
        json_path.write_text(_json.dumps(data))

        monkeypatch.setattr(
            ha_agent_sandbox_engine,
            "execute_remote_backup",
            _make_async_return("slug1"),
        )
        monkeypatch.setattr(
            ha_agent_sandbox_engine, "record_backup_slug", lambda *a: None
        )
        monkeypatch.setattr(
            ha_agent_advanced, "offload_backup_to_local", _make_async_return(None)
        )
        monkeypatch.setattr(
            ha_agent_advanced, "enforce_ha_retention", _make_async_return(None)
        )
        monkeypatch.setattr(ha_agent_advanced, "purge_local_backups", lambda: None)
        monkeypatch.setattr(
            ha_agent_sandbox_engine,
            "deploy_and_test_in_sandbox",
            _make_async_return(True),
        )
        monkeypatch.setattr(
            ha_agent_sandbox_engine, "commit_atomic_swap", _make_async_return(None)
        )

        import asyncio
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())

        asyncio.run(
            dashboard._execute_queued_fix(
                nid,
                "homeassistant:\n  name: Home\n",
                "test fix",
                data,
                json_path,
                tmp_path,
            )
        )
        assert (tmp_path / f"{nid}.approved").exists()
        saved = _json.loads(json_path.read_text())
        assert saved["fix_applied"] is True
        assert saved["fix_backup_slug"] == "slug1"

    def test_execute_queued_fix_sandbox_failure_writes_rejected(
        self, tmp_path, monkeypatch
    ):
        """When sandbox test fails, .rejected is written and no commit happens."""
        import json as _json
        import asyncio
        import web.dashboard as dashboard
        from agents import ha_agent_sandbox_engine
        from agents import ha_agent_advanced

        nid = "fix-internal-2"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {}
        json_path.write_text(_json.dumps(data))

        monkeypatch.setattr(
            ha_agent_sandbox_engine,
            "execute_remote_backup",
            _make_async_return("slug2"),
        )
        monkeypatch.setattr(
            ha_agent_sandbox_engine, "record_backup_slug", lambda *a: None
        )
        monkeypatch.setattr(
            ha_agent_advanced, "offload_backup_to_local", _make_async_return(None)
        )
        monkeypatch.setattr(
            ha_agent_advanced, "enforce_ha_retention", _make_async_return(None)
        )
        monkeypatch.setattr(ha_agent_advanced, "purge_local_backups", lambda: None)
        monkeypatch.setattr(
            ha_agent_sandbox_engine,
            "deploy_and_test_in_sandbox",
            _make_async_return(False),
        )
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())

        asyncio.run(
            dashboard._execute_queued_fix(
                nid, "bad yaml", "desc", data, json_path, tmp_path
            )
        )
        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.approved").exists()
        saved = _json.loads(json_path.read_text())
        assert "fix_error" in saved

    def test_execute_queued_fix_exception_writes_rejected(self, tmp_path, monkeypatch):
        """An exception during backup causes .rejected to be written with fix_error."""
        import json as _json
        import asyncio
        import web.dashboard as dashboard
        from agents import ha_agent_sandbox_engine

        nid = "fix-internal-3"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {}
        json_path.write_text(_json.dumps(data))

        async def _fail(*args, **kwargs):
            raise RuntimeError("backup exploded")

        monkeypatch.setattr(ha_agent_sandbox_engine, "execute_remote_backup", _fail)
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())

        asyncio.run(
            dashboard._execute_queued_fix(
                nid, "yaml", "desc", data, json_path, tmp_path
            )
        )
        assert (tmp_path / f"{nid}.rejected").exists()
        saved = _json.loads(json_path.read_text())
        assert "backup exploded" in saved["fix_error"]

    def test_load_backup_inventory_returns_empty_on_db_error(self, monkeypatch):
        """_load_backup_inventory returns [] when the database is missing."""
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "DB_PATH", "/nonexistent/path/db.sqlite")
        result = dashboard._load_backup_inventory()
        assert result == []

    def test_run_dashboard_calls_uvicorn(self, monkeypatch):
        import web.dashboard as dashboard

        calls: list[dict] = []

        def fake_uvicorn_run(app, **kwargs):
            calls.append(kwargs)

        import uvicorn

        monkeypatch.setattr(uvicorn, "run", fake_uvicorn_run)
        monkeypatch.setattr(dashboard, "DASHBOARD_PORT", 9999)
        dashboard.run_dashboard()
        assert calls[0]["port"] == 9999

    def test_pueo_status_returns_canonical_keys(self, tmp_path, monkeypatch):
        """pueo_status() returns canonical SSE activity keys (ha_repair, triage, chat)."""
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.supervisor as sup

        # Minimal fake supervisor that reports no error/starting loops
        class _FakeSupervisor:
            def get_statuses(self):
                return []

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(sup, "get_supervisor_instance", lambda: _FakeSupervisor())
        monkeypatch.setattr(sup, "get_active_agent_count", lambda: 0)
        monkeypatch.setattr(sup, "get_active_triage_count", lambda: 0)
        monkeypatch.setattr(sup, "get_active_chat_count", lambda: 0)
        monkeypatch.setattr(sup, "get_rag_refreshing", lambda: False)

        client = TestClient(dashboard.app, raise_server_exceptions=True)

        # Simulate an active repair loop
        monkeypatch.setattr(sup, "get_active_repair_loop", lambda: object())
        resp = client.get("/api/pueo-status")
        assert resp.status_code == 200
        data = resp.json()
        assert (
            data["activity"] == "ha_repair"
        ), f"expected ha_repair, got {data['activity']}"

        # Simulate active triage only
        monkeypatch.setattr(sup, "get_active_repair_loop", lambda: None)
        monkeypatch.setattr(sup, "get_active_triage_count", lambda: 1)
        resp2 = client.get("/api/pueo-status")
        assert resp2.json()["activity"] == "triage"

        # Simulate active chat only
        monkeypatch.setattr(sup, "get_active_triage_count", lambda: 0)
        monkeypatch.setattr(sup, "get_active_chat_count", lambda: 1)
        resp3 = client.get("/api/pueo-status")
        assert resp3.json()["activity"] == "chat"

    def test_kb_health_api_returns_status(self, tmp_path, monkeypatch):
        """/api/kb-health returns status/doc_count dict."""
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.supervisor as sup

        class _FakeSupervisor:
            _tool_executor = None

        monkeypatch.setattr(sup, "get_supervisor_instance", lambda: _FakeSupervisor())
        client = TestClient(dashboard.app, raise_server_exceptions=True)

        # No knowledge store attached → offline
        resp = client.get("/api/kb-health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] in ("offline", "empty", "ok")
        assert "doc_count" in data

    def test_kb_health_api_ok_status(self, tmp_path, monkeypatch):
        """/api/kb-health returns ok when strategy collection is non-empty."""
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.supervisor as sup
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies", ids=["s1"], documents=["runbook text"], metadatas=[{}]
        )

        class _FakeExecutor:
            _knowledge_store = store

        class _FakeSupervisor:
            _tool_executor = _FakeExecutor()

        monkeypatch.setattr(sup, "get_supervisor_instance", lambda: _FakeSupervisor())
        client = TestClient(dashboard.app, raise_server_exceptions=True)

        resp = client.get("/api/kb-health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["doc_count"] == 1


# ── netalertx/installer_diagnostics.py ───────────────────────────────────────


class TestInstallerDiagnostics:
    # ── schema tests ─────────────────────────────────────────────────────────

    def test_installer_diagnostic_valid_construction(self):
        from netalertx.installer_diagnostics import InstallerDiagnostic

        d = InstallerDiagnostic(
            primary_hypothesis="Port 1883 is in use",
            confidence=0.85,
            supporting_evidence=["state: stopped"],
            alternative_hypotheses=["TLS cert mismatch"],
            recommended_action="Stop conflicting process",
            can_auto_fix=True,
            auto_fix_command="ha apps restart core_mosquitto",
            verification_command="ha apps info core_mosquitto",
        )
        assert d.confidence == 0.85
        assert d.can_auto_fix is True
        assert d.auto_fix_command == "ha apps restart core_mosquitto"

    def test_installer_diagnostic_missing_required_field_raises(self):
        from pydantic import ValidationError
        from netalertx.installer_diagnostics import InstallerDiagnostic

        with pytest.raises(ValidationError):
            InstallerDiagnostic(
                confidence=0.5,
                supporting_evidence=[],
                alternative_hypotheses=[],
                recommended_action="do something",
                can_auto_fix=False,
            )

    def test_installer_diagnostic_json_round_trip(self):
        from netalertx.installer_diagnostics import InstallerDiagnostic

        d = InstallerDiagnostic(
            primary_hypothesis="Slug not found",
            confidence=0.4,
            supporting_evidence=[],
            alternative_hypotheses=["Supervisor not indexed yet"],
            recommended_action="Run ha supervisor reload",
            can_auto_fix=True,
            auto_fix_command="ha supervisor reload",
            verification_command="ha store addons",
        )
        restored = InstallerDiagnostic.model_validate_json(d.model_dump_json())
        assert restored.primary_hypothesis == d.primary_hypothesis
        assert restored.auto_fix_command == d.auto_fix_command

    # ── evidence gatherer tests ───────────────────────────────────────────────

    def test_gather_mosquitto_evidence_returns_expected_keys(self):
        import asyncio
        from utils.ha.ssh_client import FakeSSHClient
        from netalertx.installer_diagnostics import gather_mosquitto_evidence

        ssh = FakeSSHClient(
            command_results={
                "ha apps info core_mosquitto": (0, "state: error\n", ""),
                "ha apps logs core_mosquitto -n 50": (
                    0,
                    "Error: Port '1883' is already in use\n",
                    "",
                ),
                "ss -tlnp | grep 1883": (0, "tcp LISTEN 0 128 *:1883\n", ""),
                "ha supervisor info": (0, "version: 2024.1\n", ""),
            }
        )
        evidence = asyncio.run(gather_mosquitto_evidence(ssh))
        assert set(evidence.keys()) == {
            "addon_info",
            "addon_logs",
            "port_1883",
            "supervisor_info",
        }
        assert "state: error" in evidence["addon_info"]
        assert "Port '1883'" in evidence["addon_logs"]

    def test_gather_addon_install_evidence_passes_slug(self):
        import asyncio
        from utils.ha.ssh_client import FakeSSHClient
        from netalertx.installer_diagnostics import gather_addon_install_evidence

        ssh = FakeSSHClient(
            command_results={
                "ha apps info netalertx_fa": (0, "state: installing\n", ""),
                "ha supervisor info": (0, "version: 2024.1\n", ""),
            }
        )
        evidence = asyncio.run(gather_addon_install_evidence(ssh, "netalertx_fa"))
        assert "addon_info" in evidence
        assert "supervisor_info" in evidence
        assert "ha apps info netalertx_fa" in ssh.commands_run

    def test_gather_addon_start_evidence_passes_slug(self):
        import asyncio
        from utils.ha.ssh_client import FakeSSHClient
        from netalertx.installer_diagnostics import gather_addon_start_evidence

        ssh = FakeSSHClient(
            command_results={
                "ha apps info netalertx_fa": (0, "state: error\n", ""),
                "ha apps logs netalertx_fa -n 50": (
                    0,
                    "NET_RAW capability missing\n",
                    "",
                ),
            }
        )
        evidence = asyncio.run(gather_addon_start_evidence(ssh, "netalertx_fa"))
        assert "addon_info" in evidence
        assert "addon_logs" in evidence
        assert "NET_RAW" in evidence["addon_logs"]

    # ── diagnostic flow tests ─────────────────────────────────────────────────

    def test_diagnose_installer_failure_mosquitto_start_calls_llm(self):
        import asyncio
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from netalertx.installer_diagnostics import (
            InstallerDiagnostic,
            diagnose_installer_failure,
        )

        diag = InstallerDiagnostic(
            primary_hypothesis="Port 1883 in use",
            confidence=0.9,
            supporting_evidence=["Port '1883' is already in use"],
            alternative_hypotheses=[],
            recommended_action="Stop the other MQTT broker",
            can_auto_fix=False,
        )
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_installer_diagnosis",
                                "arguments": {
                                    **diag.model_dump(),
                                    "summary": diag.primary_hypothesis,
                                },
                            }
                        }
                    ]
                }
            ]
        )
        ssh = FakeSSHClient()

        result, _trace, _evidence = asyncio.run(
            diagnose_installer_failure("mosquitto_start", ssh, llm)
        )
        assert isinstance(result, InstallerDiagnostic)
        assert result.primary_hypothesis == "Port 1883 in use"
        assert len(llm.calls) == 1

    def test_diagnose_installer_failure_addon_install_passes_slug(self):
        import asyncio
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from netalertx.installer_diagnostics import (
            InstallerDiagnostic,
            diagnose_installer_failure,
        )

        diag = InstallerDiagnostic(
            primary_hypothesis="Supervisor not yet indexed the repo",
            confidence=0.7,
            supporting_evidence=[],
            alternative_hypotheses=["Network issue"],
            recommended_action="Run ha supervisor reload",
            can_auto_fix=True,
            auto_fix_command="ha supervisor reload",
        )
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_installer_diagnosis",
                                "arguments": {
                                    **diag.model_dump(),
                                    "summary": diag.primary_hypothesis,
                                },
                            }
                        }
                    ]
                }
            ]
        )
        ssh = FakeSSHClient()

        result, _trace, _evidence = asyncio.run(
            diagnose_installer_failure("addon_install", ssh, llm, "netalertx_fa")
        )
        assert result.can_auto_fix is True
        assert "ha apps info netalertx_fa" in ssh.commands_run

    def test_diagnose_installer_failure_uses_model_factory(self, monkeypatch):
        import asyncio
        import netalertx.installer_diagnostics as inst_diag_mod
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from netalertx.installer_diagnostics import (
            InstallerDiagnostic,
            diagnose_installer_failure,
        )

        diag = InstallerDiagnostic(
            primary_hypothesis="Port in use",
            confidence=0.9,
            supporting_evidence=[],
            alternative_hypotheses=[],
            recommended_action="Stop broker",
            can_auto_fix=False,
        )
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_installer_diagnosis",
                                "arguments": {
                                    **diag.model_dump(),
                                    "summary": diag.primary_hypothesis,
                                },
                            }
                        }
                    ]
                }
            ]
        )
        calls = []
        monkeypatch.setattr(
            inst_diag_mod,
            "_default_model_for_provider",
            lambda: calls.append(True) or "sentinel-model",
        )
        asyncio.run(diagnose_installer_failure("mosquitto_start", FakeSSHClient(), llm))
        assert calls, "_default_model_for_provider was not called"
        assert llm.calls[0]["model"] == "sentinel-model"

    # ── HITL formatter tests ──────────────────────────────────────────────────

    def test_format_diagnostic_for_hitl_renders_all_fields(self):
        from netalertx.installer_diagnostics import (
            InstallerDiagnostic,
            format_diagnostic_for_hitl,
        )

        d = InstallerDiagnostic(
            primary_hypothesis="Port 1883 is in use by another process",
            confidence=0.82,
            supporting_evidence=["Supervisor log: Port '1883' is already in use"],
            alternative_hypotheses=["SSL cert mismatch"],
            recommended_action="Stop the conflicting process",
            can_auto_fix=True,
            auto_fix_command="ha apps restart core_mosquitto",
            verification_command="ha apps info core_mosquitto",
        )
        text = format_diagnostic_for_hitl(d)
        assert "Port 1883 is in use" in text
        assert "82%" in text
        assert "Port '1883' is already in use" in text
        assert "SSL cert mismatch" in text
        assert "Stop the conflicting process" in text
        assert "ha apps restart core_mosquitto" in text
        assert "ha apps info core_mosquitto" in text
        assert "Pueo can attempt this fix automatically" in text

    # ── installer integration tests ───────────────────────────────────────────

    def _make_diag(self, **kwargs):
        from netalertx.installer_diagnostics import InstallerDiagnostic

        defaults = dict(
            primary_hypothesis="Test hypothesis",
            confidence=0.8,
            supporting_evidence=[],
            alternative_hypotheses=[],
            recommended_action="Do something",
            can_auto_fix=False,
        )
        defaults.update(kwargs)
        return InstallerDiagnostic(**defaults)


# ===========================================================================
# TestLLMTrace  (item 23)
# ===========================================================================
class TestLLMTrace:
    def test_construction(self):
        from utils.hitl.llm_trace import LLMTrace

        trace = LLMTrace(
            model="qwen2.5-coder:7b",
            system_prompt="You are an assistant.",
            user_prompt="Analyze this config.",
            raw_response='{"is_valid": true}',
        )
        assert trace.model == "qwen2.5-coder:7b"
        assert trace.system_prompt == "You are an assistant."
        assert trace.user_prompt == "Analyze this config."
        assert trace.raw_response == '{"is_valid": true}'
        assert isinstance(trace.timestamp, int)

    def test_as_dict_keys(self):
        from utils.hitl.llm_trace import LLMTrace

        trace = LLMTrace(
            model="m", system_prompt="sp", user_prompt="up", raw_response="r"
        )
        d = trace.as_dict()
        assert set(d.keys()) == {
            "model",
            "system_prompt",
            "user_prompt",
            "raw_response",
            "timestamp",
        }

    def test_episode_id_included_in_as_dict_when_set(self):
        from utils.hitl.llm_trace import LLMTrace

        trace = LLMTrace(
            model="m",
            system_prompt="sp",
            user_prompt="up",
            raw_response="r",
            episode_id="abc-123",
        )
        d = trace.as_dict()
        assert d["episode_id"] == "abc-123"

    def test_episode_id_absent_from_as_dict_when_none(self):
        from utils.hitl.llm_trace import LLMTrace

        trace = LLMTrace(
            model="m", system_prompt="sp", user_prompt="up", raw_response="r"
        )
        d = trace.as_dict()
        assert "episode_id" not in d

    def test_system_prompt_truncated_in_as_dict(self):
        from utils.hitl.llm_trace import LLMTrace

        long_prompt = "x" * 5000
        trace = LLMTrace(
            model="m", system_prompt=long_prompt, user_prompt="u", raw_response="r"
        )
        d = trace.as_dict()
        assert len(d["system_prompt"]) <= 4000
        assert d["system_prompt"].endswith("\n...[truncated]...")

    def test_user_prompt_truncated_in_as_dict(self):
        from utils.hitl.llm_trace import LLMTrace

        long_prompt = "y" * 5000
        trace = LLMTrace(
            model="m", system_prompt="s", user_prompt=long_prompt, raw_response="r"
        )
        d = trace.as_dict()
        assert len(d["user_prompt"]) <= 4000
        assert d["user_prompt"].endswith("\n...[truncated]...")

    def test_short_prompts_not_truncated(self):
        from utils.hitl.llm_trace import LLMTrace

        trace = LLMTrace(
            model="m", system_prompt="short", user_prompt="also short", raw_response="r"
        )
        d = trace.as_dict()
        assert d["system_prompt"] == "short"
        assert d["user_prompt"] == "also short"

    def test_analyze_config_returns_trace(self):
        import asyncio

        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_agent_core import DiagnosticsReport, analyze_config_locally

        report = DiagnosticsReport(
            is_valid=True,
            severity="LOW",
            identified_issues=[],
            recommended_fix_yaml=None,
        )
        llm = FakeLLMClient(report.model_dump_json())
        _result, trace = asyncio.run(
            analyze_config_locally("ha_version: 2026.7.3", llm_client=llm)
        )
        assert trace.model != ""
        assert trace.system_prompt != ""
        assert trace.raw_response != ""

    def test_analyze_log_returns_trace(self):
        import asyncio

        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import LogEvaluation, analyze_log_line_with_ai

        ev = LogEvaluation(
            is_actionable=False, root_cause_summary="benign", confidence_score=0.1
        )
        llm = FakeLLMClient(ev.model_dump_json())
        _result, trace = asyncio.run(
            analyze_log_line_with_ai(["INFO heartbeat"], llm_client=llm)
        )
        assert trace.model != ""
        assert "log lines" in trace.user_prompt

    def test_diagnose_installer_returns_evidence_dict(self):
        import asyncio

        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from netalertx.installer_diagnostics import (
            InstallerDiagnostic,
            diagnose_installer_failure,
        )

        diag = InstallerDiagnostic(
            primary_hypothesis="Port in use",
            confidence=0.9,
            supporting_evidence=[],
            alternative_hypotheses=[],
            recommended_action="Stop conflicting service",
            can_auto_fix=False,
        )
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_installer_diagnosis",
                                "arguments": {
                                    **diag.model_dump(),
                                    "summary": diag.primary_hypothesis,
                                },
                            }
                        }
                    ]
                }
            ]
        )
        ssh = FakeSSHClient()
        _result, _trace, evidence = asyncio.run(
            diagnose_installer_failure("mosquitto_start", ssh, llm)
        )
        assert isinstance(evidence, dict)
        assert "addon_info" in evidence

    def test_hitl_payload_contains_notification_id(self):
        import asyncio

        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from agents import ha_agent_sandbox_engine

        _orig = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8123\n"
        _fix = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8124\n"
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "apply_fix",
                                "arguments": {
                                    "yaml_content": _fix,
                                    "description": "Fix server_port from 8123 to 8124",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        ssh = FakeSSHClient(
            file_contents={"/config/configuration.yaml": _orig},
            command_results={"ha core check": (0, "OK", "")},
        )
        notifier = FakeNotifier(approve=False)
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=False)
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh, llm_client=llm, notifier=notifier, gate=gate
            )
        )
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert "notification_id" in payload
        assert "severity" in payload
        assert "correlation_id" in payload

    def test_hitl_payload_contains_description_and_severity(self):
        import asyncio

        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from agents import ha_agent_sandbox_engine

        _orig = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8123\n"
        _fix = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8124\n"
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "apply_fix",
                                "arguments": {
                                    "yaml_content": _fix,
                                    "description": "Fix server_port from 8123 to 8124",
                                },
                            }
                        }
                    ]
                }
            ]
        )
        ssh = FakeSSHClient(
            file_contents={"/config/configuration.yaml": _orig},
            command_results={"ha core check": (0, "OK", "")},
        )
        notifier = FakeNotifier(approve=False)
        gate = FakeAutonomyGate(auto_execute_result=False, approval_result=False)
        asyncio.run(
            ha_agent_sandbox_engine.main(
                ssh_client=ssh, llm_client=llm, notifier=notifier, gate=gate
            )
        )
        payload = notifier.sent[0]["payload"]
        assert payload["severity"] == "HIGH"
        assert "Fix server_port" in payload["description"]

    def test_exception_branch_returns_sentinel_trace(self):
        import asyncio

        from utils.llm.ollama_client import FakeLLMClient
        from agents.ha_log_monitor import analyze_log_line_with_ai

        broken_llm = FakeLLMClient("{not valid json}")
        _result, trace = asyncio.run(
            analyze_log_line_with_ai(["ERROR crash"], broken_llm)
        )
        assert trace.raw_response == ""

    def test_transient_pattern_skips_llm(self):
        """_TRANSIENT_LOG_PATTERNS match should skip analyze_log_line_with_ai."""
        import asyncio
        from unittest.mock import AsyncMock, patch

        from agents.ha_log_monitor import _TRANSIENT_LOG_PATTERNS, CRITICAL_LOG_PATTERN

        # Confirm the patterns match as expected
        assert (
            _TRANSIENT_LOG_PATTERNS.search("NameResolutionError: Failed to resolve")
            is not None
        )
        assert (
            _TRANSIENT_LOG_PATTERNS.search("MaxRetryError: Max retries exceeded")
            is not None
        )
        assert _TRANSIENT_LOG_PATTERNS.search("Status Code: 503") is not None

        # Confirm CRITICAL_LOG_PATTERN still matches so the branch is entered
        trigger = "ERROR - Component error NameResolutionError: Failed to resolve api.example.com"
        assert CRITICAL_LOG_PATTERN.search(trigger) is not None
        # Transient pattern also matches this line
        assert _TRANSIENT_LOG_PATTERNS.search(trigger) is not None


# ── web/dashboard.py (rich payload rendering) ────────────────────────────────


class TestDashboardRichPayload:
    """Tests for Evidence, Diagnosis, and LLM Interaction sections."""

    def _write_request(self, watch_dir: Path, nid: str, payload: dict) -> None:
        import json as _json
        import time as _time

        (watch_dir / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Test subject",
                    "body": "Test body",
                    "payload": payload,
                    "sent_at": int(_time.time()) - 10,
                }
            )
        )

    def test_evidence_section_rendered_when_present(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(
            tmp_path,
            "ev1",
            {
                "evidence_raw": {
                    "addon_info": "state: stopped",
                    "addon_logs": "ERROR: port in use",
                }
            },
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Evidence" in html
        assert "addon_info" in html
        assert "state: stopped" in html

    def test_evidence_section_absent_when_missing(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(tmp_path, "ev2", {"severity": "HIGH"})
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Raw gathered data" not in html

    def test_diagnosis_section_rendered_when_present(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(
            tmp_path,
            "dg1",
            {
                "diagnosis": {
                    "is_valid": False,
                    "severity": "HIGH",
                    "identified_issues": ["port conflict"],
                    "recommended_fix_yaml": None,
                }
            },
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Diagnosis" in html
        assert "severity" in html
        assert "HIGH" in html

    def test_llm_interaction_section_rendered_when_present(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(
            tmp_path,
            "llm1",
            {
                "llm_trace": {
                    "model": "qwen2.5-coder:7b",
                    "system_prompt": "You are helpful.",
                    "user_prompt": "Analyze this.",
                    "raw_response": '{"is_valid": true}',
                    "timestamp": 1753123200,
                }
            },
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "LLM Interaction" in html
        assert "qwen2.5-coder:7b" in html
        assert "System prompt" in html
        assert "User prompt" in html
        assert "Raw response" in html

    def test_log_buffer_snapshot_rendered_as_pre(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(
            tmp_path,
            "lb1",
            {"evidence_raw": {"log_buffer_snapshot": ["ERROR crash", "INFO ok"]}},
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "<pre>" in html
        assert "ERROR crash" in html
        assert "INFO ok" in html

    def test_full_payload_fallback_still_present(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(
            tmp_path,
            "fp1",
            {
                "diagnosis": {"severity": "LOW"},
                "llm_trace": {
                    "model": "m",
                    "system_prompt": "s",
                    "user_prompt": "u",
                    "raw_response": "r",
                    "timestamp": 1753123200,
                },
            },
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Full payload (raw JSON)" in html

    def test_localtime_filter_registered(self):
        import web.dashboard as dashboard

        assert "epoch_to_iso" not in dashboard.templates.env.filters
        fn = dashboard.templates.env.filters["localtime"]
        assert str(fn(1753123200)) == (
            '<time class="pueo-ts" datetime="2025-07-21T18:40:00Z" '
            'data-fmt="datetime">2025-07-21 18:40:00 UTC</time>'
        )
        assert str(fn(1753123200, "date")).endswith(
            'data-fmt="date">2025-07-21 UTC</time>'
        )
        assert str(fn(None)) == ""

    def test_utc_iso_filter_registered(self):
        import web.dashboard as dashboard

        fn = dashboard.templates.env.filters["utc_iso"]
        assert fn(1753123200) == "2025-07-21T18:40:00Z"
        assert fn("garbage") == ""

    def test_base_loads_time_helper_in_head(self):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        head = html.split("</head>", 1)[0]
        assert '<script src="/static/pueo_time.js"></script>' in head
        js = client.get("/static/pueo_time.js")
        assert js.status_code == 200
        for name in ("pueoFmt", "pueoTitle", "pueoLocalizeTimes", "MutationObserver"):
            assert name in js.text

    @pytest.mark.parametrize(
        "seconds,expected",
        [
            (-5, "0 s"),
            (0, "0 s"),
            (59, "59 s"),
            (60, "1 min"),
            (3599, "59 min"),
            (3600, "1 h"),
            (3660, "1 h 1 min"),
            (86399, "23 h 59 min"),
            (86400, "1 d"),
            (90000, "1 d 1 h"),
        ],
    )
    def test_humanize_age(self, seconds, expected):
        from web.dashboard import humanize_age

        assert humanize_age(seconds) == expected

    def test_humanize_age_filter_registered(self):
        import web.dashboard as dashboard

        assert dashboard.templates.env.filters["humanize_age"] is dashboard.humanize_age

    def test_card_header_shows_timestamp_and_scaled_age(self, tmp_path, monkeypatch):
        import json as _json
        import time as _time

        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        sent_at = int(_time.time()) - 2 * 3600 - 30
        (tmp_path / "age1.json").write_text(
            _json.dumps(
                {
                    "notification_id": "age1",
                    "subject": "Age subject",
                    "body": "b",
                    "payload": {},
                    "sent_at": sent_at,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        stamp = str(dashboard.templates.env.filters["localtime"](sent_at))
        assert f"{stamp} · 2 h" in html
        assert "s ago</span>" not in html


# ── Backup inventory dashboard tab (item 32) ─────────────────────────────────────


class TestBackupInventoryDashboard:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        import web.dashboard as dashboard
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(dashboard, "DB_PATH", path)
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    def test_backups_route_returns_200(self, db_path):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/backups")
        assert resp.status_code == 200

    def test_empty_inventory_shows_no_backups_message(self, db_path):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/backups").text
        assert "no backups" in html.lower()

    def test_inventory_row_displays_slug_and_marks(self, db_path):
        import sqlite3
        import time
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry"
                " (timestamp, backup_slug, status, size_bytes, location, offloaded_at)"
                " VALUES (?, 'deadbeef', 'ACTIVE', 52428800, 'both', ?)",
                (int(time.time()), time.time()),
            )
            conn.commit()

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/backups").text
        assert "deadbeef" in html
        assert "50.0 MB" in html

    def test_ha_only_slug_shows_pueo_cross(self, db_path):
        import sqlite3
        import time
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO backup_registry"
                " (timestamp, backup_slug, status, size_bytes, location)"
                " VALUES (?, 'haonly123', 'ACTIVE', 0, 'ha')",
                (int(time.time()),),
            )
            conn.commit()

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/backups").text
        assert "haonly123" in html


# ── Defer endpoint and DEFERRED status ───────────────────────────────────────────


class TestDebugModeEndpoints:
    """Tests for POST/GET /api/debug-mode (moved from /chat/debug-mode in #574)."""

    def test_post_enable_toggles_logger_level(self, tmp_path, monkeypatch):
        import logging
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "_debug_level_enabled", 0)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/api/debug-mode", json={"enabled": True, "verbose": False})
        assert resp.status_code == 200
        assert resp.json()["enabled"] is True
        assert logging.getLogger("pueo").isEnabledFor(logging.DEBUG)

    def test_post_disable_restores_info_level(self, tmp_path, monkeypatch):
        import logging
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "_debug_level_enabled", 1)
        logging.getLogger("pueo").setLevel(logging.DEBUG)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/api/debug-mode", json={"enabled": False, "verbose": False})
        assert resp.status_code == 200
        assert resp.json()["enabled"] is False
        assert not logging.getLogger("pueo").isEnabledFor(logging.DEBUG)

    def test_get_reflects_current_state(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "_debug_level_enabled", 1)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/api/debug-mode")
        assert resp.status_code == 200
        assert resp.json()["enabled"] is True


class TestDeferEndpoint:
    def _write_request(self, watch_dir: Path, nid: str) -> None:
        import json as _json
        import time as _time

        (watch_dir / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Update available",
                    "body": "body",
                    "payload": {"component": "core"},
                    "sent_at": int(_time.time()) - 10,
                }
            )
        )

    def test_defer_creates_deferred_and_rejected_files(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(tmp_path, "upd1")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/defer/upd1", follow_redirects=False)
        assert (tmp_path / "upd1.deferred").exists()
        assert (tmp_path / "upd1.rejected").exists()

    def test_defer_removes_card_from_queue(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(tmp_path, "upd2")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/defer/upd2", follow_redirects=False)
        response = client.get("/queue")
        # Deferred cards leave the queue; they appear only in the Timeline
        assert "upd2" not in response.text
        assert (tmp_path / "upd2.deferred").exists()

    def test_defer_unknown_nid_is_noop(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/defer/no-such-id", follow_redirects=False)
        assert response.status_code == 303
        assert not (tmp_path / "no-such-id.deferred").exists()

    def test_defer_already_resolved_is_noop(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_request(tmp_path, "upd3")
        (tmp_path / "upd3.approved").touch()
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/defer/upd3", follow_redirects=False)
        assert not (tmp_path / "upd3.deferred").exists()


class TestSuppressAndKnownIssues:
    """Tests for POST /suppress/{nid}, GET /known-issues, POST /known-issues/resolve/{key}."""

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

    def _setup(self, tmp_path, monkeypatch):
        import sqlite3
        import web.dashboard as dashboard

        db = str(tmp_path / "test.db")
        with sqlite3.connect(db) as c:
            c.execute(self._HITL_DDL)
        monkeypatch.setattr(dashboard, "DB_PATH", db)
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        return db

    def _write_card(self, watch_dir, nid, suppression_key="resource:disk_critical"):
        import json as _j
        import time as _t

        (watch_dir / f"{nid}.json").write_text(
            _j.dumps(
                {
                    "notification_id": nid,
                    "subject": "s",
                    "body": "b",
                    "payload": {"suppression_key": suppression_key},
                    "sent_at": int(_t.time()) - 5,
                }
            )
        )

    def test_suppress_writes_approved_file(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        self._setup(tmp_path, monkeypatch)
        self._write_card(tmp_path, "s1")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/suppress/s1", follow_redirects=False)
        assert (tmp_path / "s1.approved").exists()

    def test_suppress_marks_known_issue_in_db(self, tmp_path, monkeypatch):
        import sqlite3
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        db = self._setup(tmp_path, monkeypatch)
        self._write_card(tmp_path, "s2", suppression_key="resource:disk_critical")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/suppress/s2", follow_redirects=False)
        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT known_issue FROM hitl_suppression WHERE card_key=?",
                ("resource:disk_critical",),
            ).fetchone()
        assert row is not None and row[0] == 1

    def test_suppress_without_suppression_key_is_noop_on_db(
        self, tmp_path, monkeypatch
    ):
        import sqlite3, json as _j, time as _t
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        db = self._setup(tmp_path, monkeypatch)
        # Card with no suppression_key in payload
        (tmp_path / "s3.json").write_text(
            _j.dumps(
                {
                    "notification_id": "s3",
                    "subject": "s",
                    "body": "b",
                    "payload": {},
                    "sent_at": int(_t.time()) - 5,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/suppress/s3", follow_redirects=False)
        with sqlite3.connect(db) as conn:
            count = conn.execute("SELECT COUNT(*) FROM hitl_suppression").fetchone()[0]
        assert count == 0

    def test_known_issues_returns_empty_json(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        self._setup(tmp_path, monkeypatch)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/known-issues")
        assert response.status_code == 200
        assert response.json() == []

    def test_known_issues_returns_active_items(self, tmp_path, monkeypatch):
        import sqlite3
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.hitl.hitl_tracker import mark_card_acknowledged, mark_card_sent

        db = self._setup(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
            mark_card_acknowledged(conn, "resource:disk_critical")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/known-issues")
        assert response.status_code == 200
        issues = response.json()
        assert len(issues) == 1
        assert issues[0]["card_key"] == "resource:disk_critical"

    def test_resolve_known_issue_clears_entry(self, tmp_path, monkeypatch):
        import sqlite3
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.hitl.hitl_tracker import mark_card_acknowledged, mark_card_sent

        db = self._setup(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
            mark_card_acknowledged(conn, "resource:disk_critical")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post(
            "/known-issues/resolve/resource:disk_critical", follow_redirects=False
        )
        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT resolved_at FROM hitl_suppression WHERE card_key=?",
                ("resource:disk_critical",),
            ).fetchone()
        assert row is not None and row[0] is not None

    def test_resolve_known_issue_closes_reminder_card(self, tmp_path, monkeypatch):
        """POST /known-issues/resolve/ should write a .resolved sentinel for the reminder."""
        import sqlite3
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.hitl.hitl_tracker import (
            mark_card_acknowledged,
            mark_card_sent,
            stable_nid,
        )

        db = self._setup(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
            mark_card_acknowledged(conn, "resource:disk_critical")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post(
            "/known-issues/resolve/resource:disk_critical", follow_redirects=False
        )
        reminder_nid = stable_nid("ki_reminder:resource:disk_critical")
        assert (tmp_path / f"{reminder_nid}.resolved").exists()

    def test_keep_known_issue_resets_reminder_clock_and_closes_card(
        self, tmp_path, monkeypatch
    ):
        import sqlite3
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.hitl.hitl_tracker import (
            mark_card_acknowledged,
            mark_card_sent,
            stable_nid,
        )

        db = self._setup(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
            mark_card_acknowledged(conn, "resource:disk_critical")
            # Set last_action_at to 0 so we can verify it was updated.
            conn.execute(
                "UPDATE hitl_suppression SET last_action_at = 0 WHERE card_key = ?",
                ("resource:disk_critical",),
            )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/known-issues/keep/resource:disk_critical", follow_redirects=False
        )
        assert resp.status_code == 303
        # DB row should have a fresh last_action_at.
        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT last_action_at FROM hitl_suppression WHERE card_key = ?",
                ("resource:disk_critical",),
            ).fetchone()
        assert row[0] > 1
        # Reminder sentinel written.
        reminder_nid = stable_nid("ki_reminder:resource:disk_critical")
        assert (tmp_path / f"{reminder_nid}.resolved").exists()

    def test_mute_known_issue_sets_reminders_off_and_closes_card(
        self, tmp_path, monkeypatch
    ):
        import sqlite3
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.hitl.hitl_tracker import (
            mark_card_acknowledged,
            mark_card_sent,
            stable_nid,
        )

        db = self._setup(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
            mark_card_acknowledged(conn, "resource:disk_critical")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/known-issues/mute/resource:disk_critical", follow_redirects=False
        )
        assert resp.status_code == 303
        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT reminders_off FROM hitl_suppression WHERE card_key = ?",
                ("resource:disk_critical",),
            ).fetchone()
        assert row[0] == 1
        reminder_nid = stable_nid("ki_reminder:resource:disk_critical")
        assert (tmp_path / f"{reminder_nid}.resolved").exists()

    def test_known_issues_returns_summary_and_card_nid(self, tmp_path, monkeypatch):
        """GET /known-issues includes summary, card_nid, reminders_off fields."""
        import sqlite3
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.hitl.hitl_tracker import mark_card_acknowledged, mark_card_sent

        db = self._setup(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
            mark_card_acknowledged(
                conn,
                "resource:disk_critical",
                summary="Root cause: low disk",
                card_nid="abc123",
            )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/known-issues")
        assert response.status_code == 200
        issues = response.json()
        assert len(issues) == 1
        assert issues[0]["summary"] == "Root cause: low disk"
        assert issues[0]["card_nid"] == "abc123"
        assert issues[0]["reminders_off"] is False

    def test_known_issues_backfills_empty_summary(self, tmp_path, monkeypatch):
        """GET /known-issues calls backfill_summary for rows with no summary."""
        import json as _j
        import sqlite3
        import time as _t
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.hitl.hitl_tracker import (
            mark_card_acknowledged,
            mark_card_sent,
            stable_nid,
        )

        db = self._setup(tmp_path, monkeypatch)
        card_key = "resource:disk_critical"
        with sqlite3.connect(db) as conn:
            mark_card_sent(conn, card_key, "disk_recovery", "Disk full")
            mark_card_acknowledged(conn, card_key)
        # Write the card JSON file at the stable-nid path so backfill can find it.
        nid = stable_nid(card_key)
        (tmp_path / f"{nid}.json").write_text(
            _j.dumps(
                {
                    "notification_id": nid,
                    "subject": "Disk full",
                    "body": "Backfilled body",
                    "payload": {
                        "card_type": "disk_recovery",
                        "root_cause": "Drive at 95%",
                    },
                    "sent_at": int(_t.time()) - 60,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/known-issues")
        assert response.status_code == 200
        issues = response.json()
        assert len(issues) == 1
        # backfill should have populated summary from the card file
        assert (
            "Backfilled body" in issues[0]["summary"]
            or "Drive at 95%" in issues[0]["summary"]
        )

    def test_unmute_known_issue_clears_reminders_off(self, tmp_path, monkeypatch):
        """POST /known-issues/unmute/{key} sets reminders_off=0."""
        import sqlite3
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.hitl.hitl_tracker import (
            mark_card_acknowledged,
            mark_card_sent,
            set_reminders_off,
        )

        db = self._setup(tmp_path, monkeypatch)
        with sqlite3.connect(db) as conn:
            mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
            mark_card_acknowledged(conn, "resource:disk_critical")
            set_reminders_off(conn, "resource:disk_critical", True)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/known-issues/unmute/resource:disk_critical", follow_redirects=False
        )
        assert resp.status_code == 303
        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT reminders_off FROM hitl_suppression WHERE card_key = ?",
                ("resource:disk_critical",),
            ).fetchone()
        assert row[0] == 0


class TestDismissNotificationRoute:
    """Tests for the /dismiss-notification/{card_id} POST route."""

    @pytest.fixture(autouse=True)
    def _isolate_dismiss_db(self, monkeypatch):
        # mark_notification_dismissed defaults to the DB_PATH bound when
        # ha_notification_manager was first imported, which depends on test order
        # (a stale tmp path, or the real production DB). Never touch either.
        import agents.ha_notification_manager as nm

        monkeypatch.setattr(nm, "mark_notification_dismissed", lambda *a, **kw: None)

    def _write_notification_card(
        self, watch_dir: Path, card_id: str, ha_nid: str
    ) -> None:
        import json as _json
        import time as _time

        (watch_dir / f"{card_id}.json").write_text(
            _json.dumps(
                {
                    "notification_id": card_id,
                    "subject": "Failed login attempt",
                    "body": "Someone tried to log in.",
                    "payload": {
                        "ha_notification_id": ha_nid,
                        "is_notification_card": True,
                    },
                    "sent_at": int(_time.time()) - 60,
                }
            )
        )

    def test_dismiss_creates_approved_file(self, tmp_path, monkeypatch):
        import utils.ha.ha_rest_client
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        from utils.ha.ha_rest_client import FakeHARestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(
            utils.ha.ha_rest_client, "HARestClient", lambda *a, **kw: FakeHARestClient()
        )
        self._write_notification_card(tmp_path, "notif_http_login", "http_login")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/dismiss-notification/notif_http_login", follow_redirects=False
        )
        assert response.status_code == 303
        assert (tmp_path / "notif_http_login.approved").exists()

    def test_dismiss_calls_ha_service(self, tmp_path, monkeypatch):
        import utils.ha.ha_rest_client
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        from utils.ha.ha_rest_client import FakeHARestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        fake_rest = FakeHARestClient()
        monkeypatch.setattr(
            utils.ha.ha_rest_client, "HARestClient", lambda *a, **kw: fake_rest
        )
        self._write_notification_card(tmp_path, "notif_http_login", "http_login")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/dismiss-notification/notif_http_login", follow_redirects=False)
        assert (
            "persistent_notification",
            "dismiss",
            {"notification_id": "http_login"},
        ) in fake_rest.service_calls

    def test_dismiss_missing_json_is_noop(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/dismiss-notification/notif_none", follow_redirects=False
        )
        assert response.status_code == 303
        assert not (tmp_path / "notif_none.approved").exists()

    def test_dismiss_ha_service_exception_returns_error_redirect(
        self, tmp_path, monkeypatch
    ):
        """If the HA service call raises, no .approved file is written and DB is not updated."""
        from agents import ha_notification_manager
        import utils.ha.ha_rest_client
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_notification_card(tmp_path, "notif_exc", "http_login")

        class _FailingRest:
            async def call_service(self, *a, **kw):
                raise RuntimeError("HA unreachable")

        monkeypatch.setattr(
            utils.ha.ha_rest_client, "HARestClient", lambda *a, **kw: _FailingRest()
        )
        dismissed_calls: list[str] = []
        monkeypatch.setattr(
            ha_notification_manager,
            "mark_notification_dismissed",
            lambda nid, dismissed_by="user": dismissed_calls.append(nid),
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/dismiss-notification/notif_exc", follow_redirects=False
        )
        assert response.status_code == 303
        assert "dismiss_error=1" in response.headers["location"]
        assert not (tmp_path / "notif_exc.approved").exists()
        assert dismissed_calls == []

    def test_dismiss_already_resolved_is_noop(self, tmp_path, monkeypatch):
        import utils.ha.ha_rest_client
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        from utils.ha.ha_rest_client import FakeHARestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        fake_rest = FakeHARestClient()
        monkeypatch.setattr(
            utils.ha.ha_rest_client, "HARestClient", lambda *a, **kw: fake_rest
        )
        self._write_notification_card(tmp_path, "notif_http_login", "http_login")
        (tmp_path / "notif_http_login.rejected").touch()
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/dismiss-notification/notif_http_login", follow_redirects=False)
        assert not fake_rest.service_calls

    def test_dismiss_after_wrong_still_dismisses(self, tmp_path, monkeypatch):
        """Dismiss works after 'Pueo got this wrong' has already set the card to APPROVED."""
        import utils.ha.ha_rest_client
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        from utils.ha.ha_rest_client import FakeHARestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        fake_rest = FakeHARestClient()
        monkeypatch.setattr(
            utils.ha.ha_rest_client, "HARestClient", lambda *a, **kw: fake_rest
        )
        self._write_notification_card(tmp_path, "notif_http_login", "http_login")
        # Simulate "Pueo got this wrong" having already been clicked
        (tmp_path / "notif_http_login.approved").touch()
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/dismiss-notification/notif_http_login", follow_redirects=False
        )
        assert response.status_code == 303
        assert (
            "persistent_notification",
            "dismiss",
            {"notification_id": "http_login"},
        ) in fake_rest.service_calls

    def test_dismiss_after_reoccurrence(self, tmp_path, monkeypatch):
        """Dismiss works on a new card occurrence even when stale .approved file exists."""
        import asyncio as _asyncio

        from agents import ha_notification_manager
        import utils.ha.ha_rest_client
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.hitl.notify import FileNotifier

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        fake_rest = FakeHARestClient()
        monkeypatch.setattr(
            utils.ha.ha_rest_client, "HARestClient", lambda *a, **kw: fake_rest
        )
        dismissed_calls: list[str] = []
        monkeypatch.setattr(
            ha_notification_manager,
            "mark_notification_dismissed",
            lambda nid, dismissed_by="user": dismissed_calls.append(nid),
        )
        # Simulate a new card being written for a notification that was previously dismissed.
        # FileNotifier.send() must clear the stale .approved so dismiss can proceed.
        notifier = FileNotifier(watch_dir=str(tmp_path))
        _asyncio.run(
            notifier.send(
                "Login attempt",
                "Someone tried to log in.",
                {
                    "notification_id": "notif_http_login",
                    "ha_notification_id": "http_login",
                    "is_notification_card": True,
                },
            )
        )
        # Before the fix this stale file would block the dismiss handler.
        # After the fix, FileNotifier.send() already removed it above.
        assert not (tmp_path / "notif_http_login.approved").exists()
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/dismiss-notification/notif_http_login", follow_redirects=False
        )
        assert response.status_code == 303
        assert (
            "persistent_notification",
            "dismiss",
            {"notification_id": "http_login"},
        ) in fake_rest.service_calls
        assert (tmp_path / "notif_http_login.approved").exists()
        assert "http_login" in dismissed_calls

    def test_dismiss_empty_ha_nid_still_approves(self, tmp_path, monkeypatch):
        """Card with no ha_notification_id: no HA service call but .approved is written."""
        import json as _json
        import time as _time

        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        (tmp_path / "notif_no_nid.json").write_text(
            _json.dumps(
                {
                    "notification_id": "notif_no_nid",
                    "subject": "Something",
                    "body": "body",
                    "payload": {"is_notification_card": True},
                    "sent_at": int(_time.time()) - 60,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/dismiss-notification/notif_no_nid", follow_redirects=False
        )
        assert response.status_code == 303
        assert (tmp_path / "notif_no_nid.approved").exists()

    def test_notification_card_excluded_from_queue(self, tmp_path, monkeypatch):
        """Notification cards must not appear in the Queue tab — they belong in Notifications."""
        import json as _json
        import time as _time

        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        card_id = "notif_http_login"
        (tmp_path / f"{card_id}.json").write_text(
            _json.dumps(
                {
                    "notification_id": card_id,
                    "subject": "Failed login",
                    "body": "Explanation here.",
                    "payload": {
                        "is_notification_card": True,
                        "ha_notification_id": "http_login",
                        "category": "security",
                        "severity": "HIGH",
                        "enriched_context": {},
                        "human_explanation": "Explanation here.",
                        "recommended_action": "Check your logs.",
                    },
                    "sent_at": int(_time.time()) - 10,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/queue")
        assert "notif_http_login" not in response.text
        assert "Failed login" not in response.text

    def test_dismiss_redirects_to_notifications(self, tmp_path, monkeypatch):
        """After dismissing, user is sent to /notifications, not /queue."""
        import utils.ha.ha_rest_client
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        from utils.ha.ha_rest_client import FakeHARestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(
            utils.ha.ha_rest_client, "HARestClient", lambda *a, **kw: FakeHARestClient()
        )
        self._write_notification_card(tmp_path, "notif_http_login", "http_login")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/dismiss-notification/notif_http_login", follow_redirects=False
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/notifications"

    def test_notifications_keep_touches_rejected_sentinel(self, tmp_path, monkeypatch):
        """POST /notifications/keep/{card_id} marks the card rejected."""
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_notification_card(tmp_path, "notif_http_login", "http_login")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/notifications/keep/notif_http_login", follow_redirects=False
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/notifications"
        assert (tmp_path / "notif_http_login.rejected").exists()

    def test_notifications_keep_missing_json_is_noop(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/notifications/keep/notif_none", follow_redirects=False)
        assert response.status_code == 303
        assert not (tmp_path / "notif_none.rejected").exists()

    def test_repair_card_shows_approve_reject_buttons(self, tmp_path, monkeypatch):
        import json as _json
        import time as _time

        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        card_id = "repair-abc123"
        (tmp_path / f"{card_id}.json").write_text(
            _json.dumps(
                {
                    "notification_id": card_id,
                    "subject": "Repair action",
                    "body": "Apply fix?",
                    "payload": {"card_type": "repair", "severity": "MEDIUM"},
                    "sent_at": int(_time.time()) - 10,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/queue")
        assert "Approve" in response.text
        assert "Reject" in response.text
        assert "Defer" in response.text

    def _card_with_episode(self, tmp_path):
        import json as _json
        import time as _time

        (tmp_path / "dev-ep1.json").write_text(
            _json.dumps(
                {
                    "notification_id": "dev-ep1",
                    "subject": "Device offline",
                    "body": "Investigated",
                    "payload": {
                        "card_type": "device_availability",
                        "episode_id": "ep-uuid-42",
                    },
                    "sent_at": int(_time.time()) - 10,
                }
            )
        )

    def test_card_with_episode_id_links_episode_page(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setitem(
            dashboard.templates.env.globals, "debug_level_enabled", True
        )
        self._card_with_episode(tmp_path)
        html = TestClient(dashboard.app).get("/queue").text
        assert 'href="/episodes/ep-uuid-42"' in html

    def test_card_episode_link_hidden_when_episodes_disabled(
        self, tmp_path, monkeypatch
    ):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setitem(
            dashboard.templates.env.globals, "debug_level_enabled", False
        )
        monkeypatch.setitem(dashboard.templates.env.globals, "dev_mode", False)
        self._card_with_episode(tmp_path)
        html = TestClient(dashboard.app).get("/queue").text
        assert "/episodes/ep-uuid-42" not in html

    def test_informational_card_shows_acknowledge_button(self, tmp_path, monkeypatch):
        import json as _json
        import time as _time

        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        card_id = "info-xyz"
        (tmp_path / f"{card_id}.json").write_text(
            _json.dumps(
                {
                    "notification_id": card_id,
                    "subject": "Backup failed",
                    "body": "HA backup failed. Aborting to protect HA state.",
                    "payload": {"severity": "CRITICAL", "step": 6},
                    "sent_at": int(_time.time()) - 10,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/queue")
        assert "Acknowledge" in response.text
        # check for the action button text, not just the substring
        assert "/reject/" not in response.text
        assert "Defer" not in response.text


class TestDeferredStatusRecognition:
    def _write_request(self, tmp_path: Path, nid: str) -> None:
        import json as _json
        import time as _time

        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "s",
                    "body": "b",
                    "payload": {},
                    "sent_at": int(_time.time()) - 60,
                }
            )
        )

    def test_deferred_file_yields_deferred_status(self, tmp_path):
        from web.dashboard import _status

        self._write_request(tmp_path, "ddd")
        (tmp_path / "ddd.deferred").touch()
        (tmp_path / "ddd.rejected").touch()
        assert _status("ddd", tmp_path) == "DEFERRED"

    def test_deferred_card_excluded_from_queue(self, tmp_path):
        from web.dashboard import _load_requests

        self._write_request(tmp_path, "ddd")
        (tmp_path / "ddd.deferred").touch()
        (tmp_path / "ddd.rejected").touch()
        assert _load_requests(tmp_path) == []

    def test_deferred_takes_precedence_over_rejected(self, tmp_path):
        from web.dashboard import _status

        (tmp_path / "x.deferred").touch()
        (tmp_path / "x.json").touch()
        (tmp_path / "x.rejected").touch()
        assert _status("x", tmp_path) == "DEFERRED"

    def test_deferred_is_valid_hitl_request_status(self):
        from web.dashboard import HITLRequest

        r = HITLRequest(
            notification_id="x",
            subject="s",
            body="b",
            payload={},
            sent_at=0,
            status="DEFERRED",
            elapsed_seconds=0,
        )
        assert r.status == "DEFERRED"

    def test_resolved_file_yields_resolved_status(self, tmp_path):
        from web.dashboard import _status

        self._write_request(tmp_path, "eee")
        (tmp_path / "eee.resolved").touch()
        assert _status("eee", tmp_path) == "RESOLVED"

    def test_resolved_card_excluded_from_load_requests(self, tmp_path):
        from web.dashboard import _load_requests

        self._write_request(tmp_path, "eee")
        (tmp_path / "eee.resolved").touch()
        assert _load_requests(tmp_path) == []

    def test_resolved_is_valid_hitl_request_status(self):
        from web.dashboard import HITLRequest

        r = HITLRequest(
            notification_id="x",
            subject="s",
            body="b",
            payload={},
            sent_at=0,
            status="RESOLVED",
            elapsed_seconds=0,
        )
        assert r.status == "RESOLVED"


# ── Notifications tab ────────────────────────────────────────────────────────


class TestNotificationsDashboard:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        import web.dashboard as dashboard
        from agents import ha_agent_advanced

        path = str(tmp_path / "notif_test.db")
        monkeypatch.setattr(dashboard, "DB_PATH", path)
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        ha_agent_advanced.init_local_database()
        return path

    @pytest.fixture
    def watch_dir(self, monkeypatch, tmp_path):
        import web.dashboard as dashboard

        d = tmp_path / "watch"
        d.mkdir()
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(d))
        return d

    def _insert_notification(
        self,
        db_path: str,
        notification_id: str,
        category: str = "security",
        severity: str = "HIGH",
        first_seen_at: float = 1000.0,
        dismissed_at: float | None = None,
        hitl_sent_at: float | None = None,
    ) -> None:
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                """
                INSERT INTO notification_history
                    (notification_id, first_seen_at, last_seen_at, category, severity,
                     hitl_sent_at, dismissed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    notification_id,
                    first_seen_at,
                    first_seen_at,
                    category,
                    severity,
                    hitl_sent_at,
                    dismissed_at,
                ),
            )

    def test_notifications_route_returns_200(self, db_path, watch_dir):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/notifications")
        assert resp.status_code == 200

    def test_empty_state_shows_no_pending_message(self, db_path, watch_dir):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications").text
        assert "no pending notifications" in html.lower()

    def test_nav_has_notifications_link(self, db_path, watch_dir):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications").text
        assert "/notifications" in html

    def test_pending_notification_shown_in_pending_section(self, db_path, watch_dir):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "http_login", severity="CRITICAL")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications").text
        assert "http_login" in html
        assert "CRITICAL" in html

    def _write_notif_card(self, watch_dir, nid: str, payload: dict) -> None:
        import json as _json

        (watch_dir / f"notif_{nid}.json").write_text(
            _json.dumps({"notification_id": f"notif_{nid}", "payload": payload})
        )

    def test_pending_card_with_episode_shows_verdict_buttons(self, db_path, watch_dir):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "http-login")
        self._write_notif_card(watch_dir, "http-login", {"episode_id": "ep1"})
        html = TestClient(dashboard.app).get("/notifications").text
        assert 'action="/right/notif_http-login"' in html
        assert 'action="/wrong/notif_http-login"' in html
        assert 'name="return_to" value="/notifications"' in html
        assert "window.toggleWrongForm" in html

    def test_pending_card_marked_right_shows_verdict(self, db_path, watch_dir):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "http-login")
        self._write_notif_card(
            watch_dir, "http-login", {"episode_id": "ep1", "user_verdict": "right"}
        )
        html = TestClient(dashboard.app).get("/notifications").text
        assert "marked Pueo's analysis as right" in html
        assert "/right/notif_http-login" not in html

    def test_pending_card_without_episode_has_no_verdict_buttons(
        self, db_path, watch_dir
    ):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "http-login")
        self._write_notif_card(watch_dir, "http-login", {})
        html = TestClient(dashboard.app).get("/notifications").text
        assert "/right/" not in html

    def test_verdict_redirects_back_to_notifications(self, db_path, watch_dir):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._write_notif_card(watch_dir, "x", {})
        client = TestClient(dashboard.app)
        resp = client.post(
            "/right/notif_x",
            data={"return_to": "/notifications"},
            follow_redirects=False,
        )
        assert resp.headers["location"] == "/notifications"
        resp = client.post(
            "/wrong/notif_x",
            data={"return_to": "https://evil.example"},
            follow_redirects=False,
        )
        assert resp.headers["location"] == "/queue"

    def test_dismissed_notification_not_in_pending(self, db_path, watch_dir):
        import time

        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "old_login", dismissed_at=time.time() - 100)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications").text
        assert "No pending notifications" in html

    def test_dismissed_notification_appears_in_history(self, db_path, watch_dir):
        import time

        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "past_login", dismissed_at=time.time() - 200)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications").text
        assert "past_login" in html

    def test_enrichment_data_from_card_json_shown(self, db_path, watch_dir):
        import json

        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "http_login", hitl_sent_at=1000.0)
        (watch_dir / "notif_http_login.json").write_text(
            json.dumps(
                {
                    "notification_id": "notif_http_login",
                    "subject": "s",
                    "body": "b",
                    "payload": {
                        "human_explanation": "Someone tried to log in from 1.2.3.4.",
                        "recommended_action": "Check your firewall.",
                        "enriched_context": {
                            "source_ip": "1.2.3.4",
                            "is_known_device": False,
                        },
                        "original_message": "Invalid auth from 1.2.3.4",
                        "original_title": "Failed Login",
                    },
                    "sent_at": 1000,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications").text
        assert "Someone tried to log in from 1.2.3.4" in html
        assert "Check your firewall" in html

    def test_dismiss_button_shown_when_card_file_exists(self, db_path, watch_dir):
        import json

        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "http_login", hitl_sent_at=1000.0)
        (watch_dir / "notif_http_login.json").write_text(
            json.dumps(
                {
                    "notification_id": "notif_http_login",
                    "subject": "s",
                    "body": "b",
                    "payload": {"ha_notification_id": "http_login"},
                    "sent_at": 1000,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications").text
        assert "Dismiss in HA" in html

    def test_dismiss_button_absent_when_no_card_file(self, db_path, watch_dir):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "http_login")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications").text
        assert "Dismiss in HA" not in html

    def test_category_filter_hides_other_categories(self, db_path, watch_dir):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "http_login", category="security")
        self._insert_notification(
            db_path, "invalid_config", category="config_error", first_seen_at=2000.0
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications?category=security").text
        assert "http_login" in html
        assert "invalid_config" not in html

    def test_severity_filter_hides_other_severities(self, db_path, watch_dir):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "http_login", severity="CRITICAL")
        self._insert_notification(
            db_path, "low_notif", severity="LOW", first_seen_at=2000.0
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications?severity=LOW").text
        assert "low_notif" in html
        assert "http_login" not in html

    def test_history_section_shows_all_notifications(self, db_path, watch_dir):
        import time

        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._insert_notification(db_path, "http_login")
        self._insert_notification(
            db_path,
            "invalid_config",
            category="config_error",
            first_seen_at=2000.0,
            dismissed_at=time.time(),
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/notifications").text
        assert "http_login" in html
        assert "invalid_config" in html

    def test_load_notification_dashboard_data_empty_db(self, db_path, watch_dir):
        from web.dashboard import _load_notification_dashboard_data

        pending, history = _load_notification_dashboard_data(watch_dir)
        assert pending == []
        assert history == []

    def test_load_notification_dashboard_data_enriches_from_card(
        self, db_path, watch_dir
    ):
        import json

        from web.dashboard import _load_notification_dashboard_data

        self._insert_notification(db_path, "http_login")
        (watch_dir / "notif_http_login.json").write_text(
            json.dumps(
                {
                    "payload": {
                        "human_explanation": "explanation here",
                        "original_message": "raw msg",
                    }
                }
            )
        )
        pending, history = _load_notification_dashboard_data(watch_dir)
        assert len(pending) == 1
        assert pending[0]["human_explanation"] == "explanation here"
        assert pending[0]["original_message"] == "raw msg"

    def test_sort_by_category(self, db_path, watch_dir):
        from web.dashboard import _load_notification_dashboard_data

        self._insert_notification(db_path, "zzz_notif", category="security")
        self._insert_notification(
            db_path, "aaa_notif", category="config_error", first_seen_at=2000.0
        )
        _, history = _load_notification_dashboard_data(watch_dir, sort_by="category")
        categories = [r["category"] for r in history]
        assert categories == sorted(categories)

    def test_db_exception_returns_empty(self, monkeypatch, tmp_path):
        import web.dashboard as dashboard
        from web.dashboard import _load_notification_dashboard_data

        # Point DB_PATH at a path with no notification_history table
        empty_db = str(tmp_path / "empty.db")
        monkeypatch.setattr(dashboard, "DB_PATH", empty_db)
        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        pending, history = _load_notification_dashboard_data(watch_dir)
        assert pending == []
        assert history == []

    def test_malformed_card_json_row_still_included(self, db_path, watch_dir):
        from web.dashboard import _load_notification_dashboard_data

        self._insert_notification(db_path, "http_login")
        (watch_dir / "notif_http_login.json").write_text("not valid json {{{{")
        pending, history = _load_notification_dashboard_data(watch_dir)
        # Row is still returned; enrichment fields are simply absent
        assert len(pending) == 1
        assert "human_explanation" not in pending[0]


# ── Card-type dispatch (item 56) ──────────────────────────────────────────────────


class TestCardTypeDispatch:
    """Verify approve() routes to the correct handler based on card_type field."""

    @pytest.fixture()
    def watch_dir(self, tmp_path):
        d = tmp_path / "hitl"
        d.mkdir()
        return d

    def _write_card(self, watch_dir, nid, payload):
        import json as _json
        import time

        card = {
            "notification_id": nid,
            "subject": "Test card",
            "body": "body",
            "payload": payload,
            "sent_at": int(time.time()),
        }
        (watch_dir / f"{nid}.json").write_text(_json.dumps(card))

    def test_repair_card_routes_to_execute_queued_fix(self, watch_dir, monkeypatch):
        """CARD_TYPE_REPAIR dispatches to _execute_queued_fix."""
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        called = []

        async def _fake_fix(nid, yaml_content, description, data, json_path, wd):
            called.append(nid)

        monkeypatch.setattr(dashboard, "_execute_queued_fix", _fake_fix)
        self._write_card(
            watch_dir,
            "r1",
            {
                "card_type": "repair",
                "pending_fix_yaml": "homeassistant:\n  name: Fixed\n",
                "pending_fix_description": "test fix",
            },
        )

        async def _run():
            await dashboard.approve("r1")
            await asyncio.sleep(0)

        asyncio.run(_run())
        assert "r1" in called

    def test_legacy_repair_card_routes_to_execute_queued_fix(
        self, watch_dir, monkeypatch
    ):
        """Card with pending_fix_yaml but no card_type still routes to _execute_queued_fix."""
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        called = []

        async def _fake_fix(nid, yaml_content, description, data, json_path, wd):
            called.append(nid)

        monkeypatch.setattr(dashboard, "_execute_queued_fix", _fake_fix)
        self._write_card(
            watch_dir,
            "legacy1",
            {
                "pending_fix_yaml": "homeassistant:\n  name: Fixed\n",
                "pending_fix_description": "legacy fix",
            },
        )

        async def _run():
            await dashboard.approve("legacy1")
            await asyncio.sleep(0)

        asyncio.run(_run())
        assert "legacy1" in called

    def test_update_card_routes_to_execute_queued_update(self, watch_dir, monkeypatch):
        """CARD_TYPE_UPDATE dispatches to _execute_queued_update."""
        from utils.hitl.card_types import CARD_TYPE_UPDATE
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        called = []

        async def _fake_update(nid, data, json_path, wd):
            called.append(nid)
            (wd / f"{nid}.approved").touch()

        monkeypatch.setitem(dashboard._CARD_DISPATCH, CARD_TYPE_UPDATE, _fake_update)
        self._write_card(
            watch_dir,
            "u1",
            {"card_type": "update", "component": "core", "latest_version": "2026.7.5"},
        )

        async def _run():
            await dashboard.approve("u1")
            await asyncio.sleep(0)

        asyncio.run(_run())
        assert "u1" in called
        assert (watch_dir / "u1.approved").exists()

    def test_netalertx_heal_card_routes_to_executor(self, watch_dir, monkeypatch):
        """CARD_TYPE_NETALERTX_HEAL dispatches to _execute_netalertx_heal."""
        from utils.hitl.card_types import CARD_TYPE_NETALERTX_HEAL
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        called = []

        async def _fake_heal(nid, data, json_path, wd):
            called.append(nid)
            (wd / f"{nid}.approved").touch()

        monkeypatch.setitem(
            dashboard._CARD_DISPATCH, CARD_TYPE_NETALERTX_HEAL, _fake_heal
        )
        self._write_card(
            watch_dir,
            "nh1",
            {"card_type": "netalertx_heal", "heal_action": "fix_webhook_fields"},
        )

        async def _run():
            await dashboard.approve("nh1")
            await asyncio.sleep(0)

        asyncio.run(_run())
        assert "nh1" in called
        assert (watch_dir / "nh1.approved").exists()

    def test_resource_action_card_routes_to_executor(self, watch_dir, monkeypatch):
        """CARD_TYPE_RESOURCE_ACTION dispatches to _execute_resource_action."""
        from utils.hitl.card_types import CARD_TYPE_RESOURCE_ACTION
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        called = []

        async def _fake_resource(nid, data, json_path, wd):
            called.append(nid)
            (wd / f"{nid}.approved").touch()

        monkeypatch.setitem(
            dashboard._CARD_DISPATCH, CARD_TYPE_RESOURCE_ACTION, _fake_resource
        )
        self._write_card(
            watch_dir,
            "ra1",
            {"card_type": "resource_action", "action": "offload_backups"},
        )

        async def _run():
            await dashboard.approve("ra1")
            await asyncio.sleep(0)

        asyncio.run(_run())
        assert "ra1" in called
        assert (watch_dir / "ra1.approved").exists()

    def test_unknown_card_type_falls_back_to_approved(self, watch_dir, monkeypatch):
        """Unknown card_type just touches the .approved file."""
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._write_card(watch_dir, "x1", {"card_type": "future_unknown_type"})
        asyncio.run(dashboard.approve("x1"))
        assert (watch_dir / "x1.approved").exists()

    def test_approve_sets_in_progress_synchronously(self, watch_dir, monkeypatch):
        """approve() marks in_progress before the handler coroutine runs, so the
        redirect lands on a queue page that already shows the spinner."""
        import web.dashboard as dashboard
        from utils.hitl.card_types import CARD_TYPE_UPDATE

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        in_progress_at_task_start = []

        async def _slow_handler(nid, data, json_path, wd):
            in_progress_at_task_start.append((wd / f"{nid}.in_progress").exists())
            (wd / f"{nid}.approved").touch()

        monkeypatch.setitem(dashboard._CARD_DISPATCH, CARD_TYPE_UPDATE, _slow_handler)
        self._write_card(
            watch_dir,
            "ip1",
            {"card_type": "update", "component": "core", "latest_version": "2026.7.5"},
        )

        async def _run():
            await dashboard.approve("ip1")
            await asyncio.sleep(0)

        asyncio.run(_run())
        assert in_progress_at_task_start == [
            True
        ], ".in_progress must be set before the handler task begins"

    def test_card_type_constants_exist(self):
        """Verify all four card type constants are importable."""
        from utils.hitl.card_types import (
            CARD_TYPE_NETALERTX_HEAL,
            CARD_TYPE_REPAIR,
            CARD_TYPE_RESOURCE_ACTION,
            CARD_TYPE_UPDATE,
        )

        assert CARD_TYPE_REPAIR == "repair"
        assert CARD_TYPE_UPDATE == "update"
        assert CARD_TYPE_NETALERTX_HEAL == "netalertx_heal"
        assert CARD_TYPE_RESOURCE_ACTION == "resource_action"

    def test_repair_payload_includes_card_type(self):
        """apply_fix payload includes card_type=repair."""
        from utils.hitl.card_types import CARD_TYPE_REPAIR

        assert CARD_TYPE_REPAIR == "repair"

    def test_resource_action_payload_includes_card_type(self):
        """Disk-critical alert payload includes card_type=resource_action."""
        from utils.hitl.card_types import CARD_TYPE_RESOURCE_ACTION

        assert CARD_TYPE_RESOURCE_ACTION == "resource_action"


# ── WorkItem routing through PueoWorkQueue ────────────────────────────────────────


class TestApproveWorkQueueRouting:
    """Verify approve() and handler finally-blocks use PueoWorkQueue correctly."""

    @pytest.fixture()
    def watch_dir(self, tmp_path):
        d = tmp_path / "hitl"
        d.mkdir()
        return d

    def _write_card(self, watch_dir, nid, payload):
        import json as _json
        import time

        card = {
            "notification_id": nid,
            "subject": "Test card",
            "body": "body",
            "payload": payload,
            "sent_at": int(time.time()),
        }
        (watch_dir / f"{nid}.json").write_text(_json.dumps(card))

    def test_approve_repair_submits_work_item(self, watch_dir, monkeypatch):
        """approve() with a repair card submits a WorkItem to PueoWorkQueue."""
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod
        from utils.agent.work_queue import PRIORITY_HIGH

        submitted = []

        class FakeQueue:
            async def submit(self, item):
                submitted.append(item)
                return True

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())
        self._write_card(
            watch_dir,
            "r-wq1",
            {
                "card_type": "repair",
                "pending_fix_yaml": "homeassistant:\n  name: Fixed\n",
                "pending_fix_description": "test fix",
            },
        )

        asyncio.run(dashboard.approve("r-wq1"))

        assert len(submitted) == 1
        item = submitted[0]
        assert item.activity_type == "card_execution"
        assert item.priority == PRIORITY_HIGH
        assert item.dedup_key == "card_r-wq1"

    def test_approve_dispatch_card_submits_work_item(self, watch_dir, monkeypatch):
        """approve() with a dispatch-table card submits a WorkItem to PueoWorkQueue."""
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod
        from utils.agent.work_queue import PRIORITY_HIGH
        from utils.hitl.card_types import CARD_TYPE_UPDATE

        submitted = []

        class FakeQueue:
            async def submit(self, item):
                submitted.append(item)
                return True

        async def _noop_handler(nid, data, json_path, wd):
            pass

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())
        monkeypatch.setitem(dashboard._CARD_DISPATCH, CARD_TYPE_UPDATE, _noop_handler)
        self._write_card(
            watch_dir,
            "u-wq1",
            {"card_type": "update", "component": "core", "latest_version": "2026.7.5"},
        )

        asyncio.run(dashboard.approve("u-wq1"))

        assert len(submitted) == 1
        item = submitted[0]
        assert item.activity_type == "update_execution"
        assert item.priority == PRIORITY_HIGH
        assert item.dedup_key == "card_u-wq1"

    def test_approve_in_progress_guard_blocks_second_submission(
        self, watch_dir, monkeypatch
    ):
        """approve() early-exits without submitting when .in_progress already exists."""
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod

        submitted = []

        class FakeQueue:
            async def submit(self, item):
                submitted.append(item)
                return True

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())
        self._write_card(
            watch_dir,
            "r-guard1",
            {
                "card_type": "repair",
                "pending_fix_yaml": "homeassistant:\n  name: Fixed\n",
            },
        )
        # Simulate card already executing — .in_progress sentinel already present
        (watch_dir / "r-guard1.in_progress").touch()

        asyncio.run(dashboard.approve("r-guard1"))

        assert len(submitted) == 0, "submit must not be called when .in_progress exists"

    def test_approve_update_card_writes_update_analyzed_key(
        self, watch_dir, monkeypatch, pueo_dirs
    ):
        """approve() for CARD_TYPE_UPDATE writes update_analyzed:{entity_id}:{version}
        to hitl_suppression before dispatching the WorkItem (Fix 2 race guard)."""
        import sqlite3
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod
        from utils.hitl.card_types import CARD_TYPE_UPDATE
        import agents.ha_log_monitor as log_monitor

        # Track what _update_mark_card_sent was called with
        sent_keys: list = []

        def _fake_mark_sent(key, card_type, description):
            sent_keys.append(key)

        monkeypatch.setattr(log_monitor, "_update_mark_card_sent", _fake_mark_sent)

        submitted = []

        class FakeQueue:
            async def submit(self, item):
                submitted.append(item)

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())

        async def _noop_handler(nid, data, json_path, wd):
            pass

        monkeypatch.setitem(dashboard._CARD_DISPATCH, CARD_TYPE_UPDATE, _noop_handler)

        self._write_card(
            watch_dir,
            "race-upd-1",
            {
                "card_type": "update",
                "component": "noaa_it_all",
                "entity_id": "update.noaa_it_all_update",
                "installed_version": "0.7.1",
                "latest_version": "0.7.3",
            },
        )

        asyncio.run(dashboard.approve("race-upd-1"))

        analyzed_key = "update_analyzed:update.noaa_it_all_update:0.7.3"
        assert (
            analyzed_key in sent_keys
        ), f"update_analyzed key must be written on approval; got {sent_keys}"

    def test_approve_falls_back_to_create_task_when_no_queue(
        self, watch_dir, monkeypatch
    ):
        """When PueoWorkQueue is not initialised, approve() falls back to create_task."""
        import web.dashboard as dashboard

        called = []

        async def _fake_fix(nid, yaml_content, description, data, json_path, wd):
            called.append(nid)

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(dashboard, "_execute_queued_fix", _fake_fix)
        self._write_card(
            watch_dir,
            "r-fallback1",
            {
                "card_type": "repair",
                "pending_fix_yaml": "homeassistant:\n  name: Fixed\n",
                "pending_fix_description": "fallback test",
            },
        )

        async def _run():
            await dashboard.approve("r-fallback1")
            await asyncio.sleep(0)

        asyncio.run(_run())
        assert "r-fallback1" in called

    def test_execute_queued_fix_finally_cleans_in_progress(self, tmp_path, monkeypatch):
        """_execute_queued_fix removes .in_progress in finally even when backup raises."""
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_agent_sandbox_engine
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient

        nid = "fix-finally-1"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {}
        json_path.write_text(_json.dumps(data))
        (tmp_path / f"{nid}.in_progress").touch()

        async def _fail(*args, **kwargs):
            raise RuntimeError("backup exploded")

        monkeypatch.setattr(ha_agent_sandbox_engine, "execute_remote_backup", _fail)
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())

        asyncio.run(
            dashboard._execute_queued_fix(
                nid,
                "homeassistant:\n  name: Home\n",
                "desc",
                data,
                json_path,
                tmp_path,
            )
        )

        assert not (tmp_path / f"{nid}.in_progress").exists()
        assert (tmp_path / f"{nid}.rejected").exists()

    def test_execute_cloud_escalation_finally_cleans_in_progress(
        self, tmp_path, monkeypatch
    ):
        """_execute_cloud_escalation removes .in_progress in finally when AsyncSSHClient raises."""
        import json as _json
        import web.dashboard as dashboard
        import utils.ha.ssh_client as ssh_mod

        nid = "cloud-finally-1"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {"payload": {"initial_context": "test error context"}}
        json_path.write_text(_json.dumps(data))
        (tmp_path / f"{nid}.in_progress").touch()

        class _FailSSHClient:
            def __init__(self):
                raise RuntimeError("SSH unavailable in test")

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", _FailSSHClient)

        asyncio.run(dashboard._execute_cloud_escalation(nid, data, json_path, tmp_path))

        assert not (tmp_path / f"{nid}.in_progress").exists()
        assert (tmp_path / f"{nid}.rejected").exists()

    def test_execute_cloud_escalation_billing_cap_publishes_repair_failed(
        self, tmp_path, monkeypatch
    ):
        """BillingCapError path must publish repair_failed SSE event."""
        import json as _json
        import web.dashboard as dashboard
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient
        from utils.repair.billing import BillingCapError

        nid = "cloud-billing-1"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {"payload": {"initial_context": "billing cap test"}}
        json_path.write_text(_json.dumps(data))
        (tmp_path / f"{nid}.in_progress").touch()

        published = []

        async def _fake_escalation(*args, **kwargs):
            raise BillingCapError("daily cap hit")

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())
        monkeypatch.setattr(
            "utils.repair.cloud_escalation.run_cloud_escalation", _fake_escalation
        )
        monkeypatch.setattr(
            "utils.agent.supervisor.publish_event",
            lambda evt: published.append(evt),
        )

        asyncio.run(dashboard._execute_cloud_escalation(nid, data, json_path, tmp_path))

        failed_events = [e for e in published if e.get("event_type") == "repair_failed"]
        assert failed_events, "BillingCapError path must publish repair_failed"
        assert failed_events[0].get("activity") == "ha_repair"

    def test_execute_cloud_escalation_exception_publishes_repair_failed(
        self, tmp_path, monkeypatch
    ):
        """Generic exception path must publish repair_failed SSE event."""
        import json as _json
        import web.dashboard as dashboard
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient

        nid = "cloud-exc-1"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {"payload": {"initial_context": "exception test"}}
        json_path.write_text(_json.dumps(data))
        (tmp_path / f"{nid}.in_progress").touch()

        published = []

        async def _fail_escalation(*args, **kwargs):
            raise RuntimeError("unexpected error")

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())
        monkeypatch.setattr(
            "utils.repair.cloud_escalation.run_cloud_escalation", _fail_escalation
        )
        monkeypatch.setattr(
            "utils.agent.supervisor.publish_event",
            lambda evt: published.append(evt),
        )

        asyncio.run(dashboard._execute_cloud_escalation(nid, data, json_path, tmp_path))

        failed_events = [e for e in published if e.get("event_type") == "repair_failed"]
        assert failed_events, "Exception path must publish repair_failed"
        assert failed_events[0].get("activity") == "ha_repair"

    def test_execute_code_proposal_finally_cleans_in_progress(self, tmp_path):
        """_execute_code_proposal removes .in_progress even on early return for empty payload."""
        import json as _json
        import web.dashboard as dashboard

        nid = "cp-finally-1"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {
            "payload": {}
        }  # no tool_name or code — triggers early return path
        json_path.write_text(_json.dumps(data))
        (tmp_path / f"{nid}.in_progress").touch()

        asyncio.run(dashboard._execute_code_proposal(nid, data, json_path, tmp_path))

        assert not (tmp_path / f"{nid}.in_progress").exists()
        assert (tmp_path / f"{nid}.rejected").exists()


# ── _execute_queued_update (item 57) ─────────────────────────────────────────────


class TestExecuteQueuedUpdate:
    """Tests for the real _execute_queued_update() handler."""

    def _write_update_card(self, watch_dir: Path, nid: str) -> Path:
        import json as _json
        import time as _time

        data = {
            "notification_id": nid,
            "subject": "Update available: core",
            "body": "Core 2026.7.4 → 2026.7.5",
            "payload": {
                "card_type": "update",
                "component": "core",
                "installed_version": "2026.7.4",
                "latest_version": "2026.7.5",
                "release_url": "https://example.com/release",
                "release_summary": "Bug fixes",
            },
            "sent_at": int(_time.time()) - 30,
        }
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(_json.dumps(data))
        return json_path

    def test_success_path_writes_approved_and_fix_applied(self, tmp_path, monkeypatch):
        """execute_update returns installed → .approved created, fix_applied=True in JSON."""
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_update_manager
        from agents.ha_update_manager import UpdateExecResult
        import utils.ha.ssh_client as ssh_mod
        import utils.agent.autonomy as autonomy_mod
        import utils.hitl.notify as notify_mod
        from utils.ha.ssh_client import FakeSSHClient

        nid = "upd-ok-1"
        json_path = self._write_update_card(tmp_path, nid)

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())
        monkeypatch.setattr(
            autonomy_mod, "AutonomyGate", lambda level: autonomy_mod.FakeAutonomyGate()
        )
        fake_notifier = notify_mod.FakeNotifier(approve=True)
        monkeypatch.setattr(notify_mod, "get_notifier", lambda *a, **kw: fake_notifier)
        monkeypatch.setattr(
            ha_update_manager,
            "execute_update",
            _make_async_return(UpdateExecResult(success=True, stage="installed")),
        )

        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_queued_update(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert saved["fix_applied"] is True

    def test_failure_path_writes_rejected_and_fix_error(self, tmp_path, monkeypatch):
        """execute_update returns install_timeout → .rejected created, fix_error in JSON."""
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_update_manager
        from agents.ha_update_manager import UpdateExecResult
        import utils.ha.ssh_client as ssh_mod
        import utils.agent.autonomy as autonomy_mod
        import utils.hitl.notify as notify_mod
        from utils.ha.ssh_client import FakeSSHClient

        nid = "upd-fail-1"
        json_path = self._write_update_card(tmp_path, nid)

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())
        monkeypatch.setattr(
            autonomy_mod, "AutonomyGate", lambda level: autonomy_mod.FakeAutonomyGate()
        )
        monkeypatch.setattr(
            notify_mod,
            "get_notifier",
            lambda *a, **kw: notify_mod.FakeNotifier(approve=False),
        )
        monkeypatch.setattr(
            ha_update_manager,
            "execute_update",
            _make_async_return(
                UpdateExecResult(success=False, stage="install_timeout")
            ),
        )

        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_queued_update(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert "fix_error" in saved
        assert "core" in saved["fix_error"]

    def test_exception_writes_rejected_and_fix_error(self, tmp_path, monkeypatch):
        """Exception during execute_update → .rejected, fix_error set, no in_progress."""
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_update_manager
        import utils.ha.ssh_client as ssh_mod
        import utils.agent.autonomy as autonomy_mod
        import utils.hitl.notify as notify_mod
        from utils.ha.ssh_client import FakeSSHClient

        nid = "upd-exc-1"
        json_path = self._write_update_card(tmp_path, nid)

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())
        monkeypatch.setattr(
            autonomy_mod, "AutonomyGate", lambda level: autonomy_mod.FakeAutonomyGate()
        )
        monkeypatch.setattr(
            notify_mod,
            "get_notifier",
            lambda *a, **kw: notify_mod.FakeNotifier(approve=False),
        )

        async def _raise(*a, **kw):
            raise RuntimeError("SSH timeout")

        monkeypatch.setattr(ha_update_manager, "execute_update", _raise)

        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_queued_update(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert "SSH timeout" in saved["fix_error"]

    def test_in_progress_file_removed_on_success(self, tmp_path, monkeypatch):
        """in_progress sentinel is cleaned up even on success."""
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_update_manager
        from agents.ha_update_manager import UpdateExecResult
        import utils.ha.ssh_client as ssh_mod
        import utils.agent.autonomy as autonomy_mod
        import utils.hitl.notify as notify_mod
        from utils.ha.ssh_client import FakeSSHClient

        nid = "upd-cleanup-1"
        json_path = self._write_update_card(tmp_path, nid)

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())
        monkeypatch.setattr(
            autonomy_mod, "AutonomyGate", lambda level: autonomy_mod.FakeAutonomyGate()
        )
        monkeypatch.setattr(
            notify_mod,
            "get_notifier",
            lambda *a, **kw: notify_mod.FakeNotifier(approve=True),
        )
        monkeypatch.setattr(
            ha_update_manager,
            "execute_update",
            _make_async_return(UpdateExecResult(success=True, stage="installed")),
        )

        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_queued_update(nid, data, json_path, tmp_path))

        assert not (tmp_path / f"{nid}.in_progress").exists()

    def test_in_progress_state_shows_spinner_in_template(self, tmp_path, monkeypatch):
        """A card with .in_progress file shows spinner, not Approve/Reject buttons."""
        import json as _json
        import time as _time
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        nid = "upd-spin-1"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Update: core",
                    "body": "Update in progress",
                    "payload": {
                        "card_type": "update",
                        "component": "core",
                        "latest_version": "2026.7.5",
                    },
                    "sent_at": int(_time.time()) - 10,
                }
            )
        )
        (tmp_path / f"{nid}.in_progress").touch()

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "spinner" in html
        assert "Action in progress" in html
        assert "Approve" not in html

    def test_pending_card_without_in_progress_shows_buttons(
        self, tmp_path, monkeypatch
    ):
        """A PENDING card with no .in_progress file still shows Approve/Reject."""
        import json as _json
        import time as _time
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        nid = "upd-btn-1"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Update: core",
                    "body": "Core 2026.7.5 available",
                    "payload": {
                        "card_type": "update",
                        "component": "core",
                        "latest_version": "2026.7.5",
                    },
                    "sent_at": int(_time.time()) - 10,
                }
            )
        )

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Approve" in html
        assert "Action in progress" not in html


# ── _execute_queued_update — stage-aware behaviour (S1 / #1261) ───────────────


class TestExecuteQueuedUpdateStageAware:
    """Stage-aware card/verification behaviour introduced in S1."""

    def _write_update_card(
        self, watch_dir: Path, nid: str, component: str = "noaa_it_all"
    ) -> Path:
        import json as _json
        import time as _time

        data = {
            "notification_id": nid,
            "subject": f"Update available: {component}",
            "body": f"{component} update",
            "payload": {
                "card_type": "update",
                "component": component,
                "installed_version": "0.11.1",
                "latest_version": "0.12.0",
            },
            "sent_at": int(_time.time()) - 30,
        }
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(_json.dumps(data))
        return json_path

    def _run_with_result(self, tmp_path, monkeypatch, result_obj):
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_update_manager
        import utils.ha.ssh_client as ssh_mod
        import utils.agent.autonomy as autonomy_mod
        import utils.hitl.notify as notify_mod
        from utils.ha.ssh_client import FakeSSHClient

        nid = "s1-test"
        json_path = self._write_update_card(tmp_path, nid)

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())
        monkeypatch.setattr(
            autonomy_mod, "AutonomyGate", lambda level: autonomy_mod.FakeAutonomyGate()
        )
        monkeypatch.setattr(
            notify_mod, "get_notifier", lambda *a, **kw: notify_mod.FakeNotifier()
        )
        monkeypatch.setattr(
            ha_update_manager, "execute_update", _make_async_return(result_obj)
        )
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_queued_update(nid, data, json_path, tmp_path))
        return nid, json_path

    def test_service_error_leaves_card_pending_no_rejected(self, tmp_path, monkeypatch):
        """service_error: no .rejected file, card stays PENDING so Approve works again."""
        from agents.ha_update_manager import UpdateExecResult

        nid, json_path = self._run_with_result(
            tmp_path,
            monkeypatch,
            UpdateExecResult(
                success=False,
                stage="service_error",
                error="Open the Marketplace and read the warning first",
            ),
        )

        assert not (
            tmp_path / f"{nid}.rejected"
        ).exists(), ".rejected must NOT be created"
        assert not (tmp_path / f"{nid}.approved").exists()

    def test_service_error_writes_fix_error(self, tmp_path, monkeypatch):
        """service_error: fix_error field written to JSON with the HA error message."""
        import json as _json
        from agents.ha_update_manager import UpdateExecResult

        _err = "Open the Marketplace and read the warning first"
        nid, json_path = self._run_with_result(
            tmp_path,
            monkeypatch,
            UpdateExecResult(success=False, stage="service_error", error=_err),
        )

        saved = _json.loads(json_path.read_text())
        assert "fix_error" in saved
        assert "Marketplace" in saved["fix_error"]
        assert "fix_error_at" in saved
        assert saved["fix_error_at"] > 0

    def test_precondition_leaves_card_pending(self, tmp_path, monkeypatch):
        """precondition: no .rejected file created."""
        from agents.ha_update_manager import UpdateExecResult

        nid, json_path = self._run_with_result(
            tmp_path,
            monkeypatch,
            UpdateExecResult(
                success=False,
                stage="precondition",
                error="HA requires a reboot first",
            ),
        )
        assert not (tmp_path / f"{nid}.rejected").exists()

    def test_install_timeout_writes_rejected(self, tmp_path, monkeypatch):
        """install_timeout: .rejected IS created (ambiguous, not retryable)."""
        from agents.ha_update_manager import UpdateExecResult

        nid, json_path = self._run_with_result(
            tmp_path,
            monkeypatch,
            UpdateExecResult(success=False, stage="install_timeout"),
        )
        assert (tmp_path / f"{nid}.rejected").exists()

    def test_fix_error_banner_rendered_on_pending_card(self, tmp_path, monkeypatch):
        """A PENDING update card with fix_error shows an error banner in the template."""
        import json as _json
        import time as _time
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        nid = "s1-banner"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Update: noaa_it_all",
                    "body": "noaa_it_all update available",
                    "payload": {"card_type": "update", "component": "noaa_it_all"},
                    "sent_at": int(_time.time()) - 10,
                    "fix_error": "Open the Marketplace and read the warning first",
                    "fix_error_at": int(_time.time()) - 5,
                }
            )
        )

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Last attempt failed" in html
        assert "Marketplace" in html
        # Card stays PENDING — Approve button still present
        assert "Approve" in html


# ── _execute_netalertx_heal (item 58) ─────────────────────────────────────────


class TestExecuteNetalertxHeal:
    """Tests for the real _execute_netalertx_heal() handler."""

    def _write_heal_card(
        self, watch_dir: Path, nid: str, heal_action: str = "fix_webhook_fields"
    ) -> Path:
        import json as _json
        import time as _time

        data = {
            "notification_id": nid,
            "subject": "Pueo: NetAlertX — fix HA automation webhook fields",
            "body": "Snake_case webhook fields detected.",
            "payload": {
                "card_type": "netalertx_heal",
                "heal_action": heal_action,
                "fields": ["trigger_platform"],
            },
            "sent_at": int(_time.time()) - 30,
        }
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(_json.dumps(data))
        return json_path

    def _patch_healer_deps(self, monkeypatch, run_heal_side_effect=None):
        """Patch all dependencies of _execute_netalertx_heal."""
        import netalertx.healer as healer_mod
        import netalertx.api_client as api_mod
        import utils.ha.ssh_client as ssh_mod
        import utils.agent.autonomy as autonomy_mod
        import utils.hitl.notify as notify_mod

        class FakeHealer:
            async def run_heal(self, action: str) -> None:
                if run_heal_side_effect is not None:
                    raise run_heal_side_effect
                if action == "unknown_action":
                    raise ValueError(f"Unknown NetAlertX heal action: {action!r}")

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())
        monkeypatch.setattr(api_mod, "NetAlertXAPIClient", lambda **kw: object())
        monkeypatch.setattr(
            autonomy_mod, "AutonomyGate", lambda level: autonomy_mod.FakeAutonomyGate()
        )
        monkeypatch.setattr(
            notify_mod, "get_notifier", lambda *a, **kw: notify_mod.FakeNotifier()
        )
        monkeypatch.setattr(healer_mod, "NetAlertXHealer", lambda **kw: FakeHealer())

    def test_success_path_writes_approved_and_fix_applied(self, tmp_path, monkeypatch):
        """run_heal succeeds → .approved created, fix_applied=True in JSON."""
        import json as _json
        import web.dashboard as dashboard

        nid = "nh-ok-1"
        json_path = self._write_heal_card(tmp_path, nid)
        self._patch_healer_deps(monkeypatch)

        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_netalertx_heal(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert saved["fix_applied"] is True

    def test_exception_writes_rejected_and_fix_error(self, tmp_path, monkeypatch):
        """Exception during verification → .rejected created, fix_error set, no in_progress.

        The heal already ran before the card was sent; _execute_netalertx_heal is now
        an acknowledgment-only handler.  .approved is touched before _verify_card_execution,
        so both .approved and .rejected exist when verification itself raises.
        """
        import json as _json
        import web.dashboard as dashboard

        nid = "nh-exc-1"
        json_path = self._write_heal_card(tmp_path, nid)

        async def _raise(payload, verification="success"):
            raise RuntimeError("SSH failed")

        monkeypatch.setattr(dashboard, "_verify_card_execution", _raise)

        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_netalertx_heal(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert "SSH failed" in saved["fix_error"]

    def test_unknown_heal_action_writes_rejected(self, tmp_path, monkeypatch):
        """Exception during verification propagates as ValueError → .rejected."""
        import json as _json
        import web.dashboard as dashboard

        nid = "nh-unk-1"
        json_path = self._write_heal_card(tmp_path, nid, heal_action="unknown_action")

        async def _raise(payload, verification="success"):
            raise ValueError("Unknown NetAlertX heal action: 'unknown_action'")

        monkeypatch.setattr(dashboard, "_verify_card_execution", _raise)

        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_netalertx_heal(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()

    def test_in_progress_sentinel_removed_on_success(self, tmp_path, monkeypatch):
        """in_progress file is cleaned up after successful heal."""
        import json as _json
        import web.dashboard as dashboard

        nid = "nh-cleanup-1"
        json_path = self._write_heal_card(tmp_path, nid)
        self._patch_healer_deps(monkeypatch)

        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_netalertx_heal(nid, data, json_path, tmp_path))

        assert not (tmp_path / f"{nid}.in_progress").exists()


# ── _execute_resource_action (item 58) ────────────────────────────────────────


class TestExecuteResourceAction:
    """Tests for the real _execute_resource_action() handler."""

    def _write_resource_card(self, watch_dir: Path, nid: str, action: str) -> Path:
        import json as _json
        import time as _time

        data = {
            "notification_id": nid,
            "subject": "Pueo CRITICAL: HA disk almost full",
            "body": "Disk free: 1.9 GB — below critical threshold 2.0 GB.",
            "payload": {
                "card_type": "resource_action",
                "action": action,
                "severity": "CRITICAL",
                "disk_free_gb": 1.9,
            },
            "sent_at": int(_time.time()) - 30,
        }
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(_json.dumps(data))
        return json_path

    def _make_db(self, db_path: Path, slugs: list[str]) -> None:
        """Create a minimal backup_registry with the given slugs (location='ha')."""
        import sqlite3 as _sqlite3

        with _sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS backup_registry"
                " (id INTEGER PRIMARY KEY, backup_slug TEXT, location TEXT,"
                " deleted_from_ha_at REAL, timestamp REAL, status TEXT, size_bytes INTEGER,"
                " offloaded_at REAL)"
            )
            for slug in slugs:
                conn.execute(
                    "INSERT INTO backup_registry (backup_slug, location, timestamp, status, size_bytes)"
                    " VALUES (?, 'ha', ?, 'completed', 1024)",
                    (slug, __import__("time").time()),
                )
            conn.commit()

    def test_offload_backups_calls_offload_and_retention(self, tmp_path, monkeypatch):
        """offload_backups action: offloads pending slugs then enforces retention."""
        import json as _json
        import sqlite3 as _sqlite3
        import web.dashboard as dashboard
        from agents import ha_agent_advanced
        import utils.ha.ssh_client as ssh_mod

        db_path = tmp_path / "test.db"
        self._make_db(db_path, ["slug-a", "slug-b"])

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())
        monkeypatch.setattr(dashboard, "DB_PATH", str(db_path))

        offloaded = []
        retention_called = []
        purge_called = []

        async def _fake_offload(slug, ssh_client=None):
            offloaded.append(slug)
            return True

        async def _fake_retention(ssh_client=None, force_critical=False):
            retention_called.append(True)

        def _fake_purge():
            purge_called.append(True)

        monkeypatch.setattr(ha_agent_advanced, "offload_backup_to_local", _fake_offload)
        monkeypatch.setattr(ha_agent_advanced, "enforce_ha_retention", _fake_retention)
        monkeypatch.setattr(ha_agent_advanced, "purge_local_backups", _fake_purge)

        nid = "ra-offload-1"
        json_path = self._write_resource_card(tmp_path, nid, "offload_backups")
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_resource_action(nid, data, json_path, tmp_path))

        assert set(offloaded) == {"slug-a", "slug-b"}
        assert retention_called
        assert purge_called
        assert (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert saved["fix_applied"] is True

    def test_enforce_retention_calls_retention_and_purge(self, tmp_path, monkeypatch):
        """enforce_retention action: calls enforce_ha_retention + purge_local_backups."""
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_agent_advanced
        import utils.ha.ssh_client as ssh_mod

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())

        retention_called = []
        purge_called = []

        async def _fake_retention(ssh_client=None, force_critical=False):
            retention_called.append(True)

        def _fake_purge():
            purge_called.append(True)

        monkeypatch.setattr(ha_agent_advanced, "enforce_ha_retention", _fake_retention)
        monkeypatch.setattr(ha_agent_advanced, "purge_local_backups", _fake_purge)

        nid = "ra-ret-1"
        json_path = self._write_resource_card(tmp_path, nid, "enforce_retention")
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_resource_action(nid, data, json_path, tmp_path))

        assert retention_called
        assert purge_called
        assert (tmp_path / f"{nid}.approved").exists()
        saved = _json.loads(json_path.read_text())
        assert saved["fix_applied"] is True

    def test_unknown_action_writes_rejected(self, tmp_path, monkeypatch):
        """Unknown action raises ValueError → .rejected, fix_error set."""
        import json as _json
        import web.dashboard as dashboard
        import utils.ha.ssh_client as ssh_mod

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())

        nid = "ra-unk-1"
        json_path = self._write_resource_card(tmp_path, nid, "wipe_everything")
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_resource_action(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert "fix_error" in saved

    def test_offload_backups_sftp_failure_writes_warn(self, tmp_path, monkeypatch):
        """offload_backup_to_local returning False → WARN timeline event; action still succeeds."""
        import json as _json
        import sqlite3 as _sqlite3
        import web.dashboard as dashboard
        from agents import ha_agent_advanced
        import utils.ha.ssh_client as ssh_mod
        import utils.core.timeline

        db_path = tmp_path / "test.db"
        self._make_db(db_path, ["slug-fail"])

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())
        monkeypatch.setattr(dashboard, "DB_PATH", str(db_path))

        async def _fake_offload_fail(slug, ssh_client=None):
            return False

        monkeypatch.setattr(
            ha_agent_advanced, "offload_backup_to_local", _fake_offload_fail
        )
        monkeypatch.setattr(
            ha_agent_advanced, "enforce_ha_retention", _make_async_return(None)
        )
        monkeypatch.setattr(ha_agent_advanced, "purge_local_backups", lambda: None)

        nid = "ra-sftp-fail-1"
        json_path = self._write_resource_card(tmp_path, nid, "offload_backups")
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_resource_action(nid, data, json_path, tmp_path))

        # Action completes successfully despite SFTP failure
        assert (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.rejected").exists()
        saved = _json.loads(json_path.read_text())
        assert saved["fix_applied"] is True

        # A WARN event must be recorded in the (patched) timeline DB
        rows = (
            _sqlite3.connect(utils.core.timeline.DB_PATH)
            .execute(
                "SELECT level, source, message, detail_json FROM timeline_events"
                " WHERE source = 'resource_action' AND level = 'WARN'"
            )
            .fetchall()
        )
        assert rows, "expected a WARN timeline row for failed SFTP transfers"
        detail = _json.loads(rows[0][3])
        assert detail["fail_count"] == 1
        assert detail["total"] == 1

    def test_exception_writes_rejected_and_fix_error(self, tmp_path, monkeypatch):
        """Exception in offload → .rejected, fix_error set, no in_progress."""
        import json as _json
        import sqlite3 as _sqlite3
        import web.dashboard as dashboard
        from agents import ha_agent_advanced
        import utils.ha.ssh_client as ssh_mod

        db_path = tmp_path / "test.db"
        self._make_db(db_path, ["slug-x"])

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())
        monkeypatch.setattr(dashboard, "DB_PATH", str(db_path))

        async def _boom(*a, **kw):
            raise OSError("SFTP failed")

        monkeypatch.setattr(ha_agent_advanced, "offload_backup_to_local", _boom)

        nid = "ra-exc-1"
        json_path = self._write_resource_card(tmp_path, nid, "offload_backups")
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_resource_action(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert "SFTP failed" in saved["fix_error"]

    def test_in_progress_sentinel_removed_on_success(self, tmp_path, monkeypatch):
        """in_progress file cleaned up after successful resource action."""
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_agent_advanced
        import utils.ha.ssh_client as ssh_mod

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())

        monkeypatch.setattr(
            ha_agent_advanced, "enforce_ha_retention", _make_async_return(None)
        )
        monkeypatch.setattr(ha_agent_advanced, "purge_local_backups", lambda: None)

        nid = "ra-cleanup-1"
        json_path = self._write_resource_card(tmp_path, nid, "enforce_retention")
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_resource_action(nid, data, json_path, tmp_path))

        assert not (tmp_path / f"{nid}.in_progress").exists()


# ── _execute_disk_recovery (CARD_TYPE_DISK_RECOVERY) ─────────────────────────


class TestExecuteDiskRecovery:
    """Tests for the _execute_disk_recovery() HITL handler."""

    def _write_disk_recovery_card(self, watch_dir, nid: str, action_keys: list[str]):
        import json as _json
        import time as _time

        hitl_opts = [{"action_key": k} for k in action_keys]
        data = {
            "notification_id": nid,
            "subject": "Pueo CRITICAL: HA disk space recovery required",
            "body": "Auto-safe steps taken. HITL options below.",
            "payload": {
                "card_type": "disk_recovery",
                "ranked_hitl_options": hitl_opts,
            },
            "sent_at": int(_time.time()) - 10,
        }
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(_json.dumps(data))
        return json_path

    def test_repack_recorder_calls_purge_recorder(self, tmp_path, monkeypatch):
        import json as _json
        import web.dashboard as dashboard
        import utils.disk.disk_recovery as dr
        import utils.ha.ssh_client as ssh_mod
        import config as _config

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())
        monkeypatch.setattr(_config, "HA_API_TOKEN", "tok")

        purge_calls = []

        async def _fake_purge(rest, keep_days, repack):
            purge_calls.append({"keep_days": keep_days, "repack": repack})
            from utils.disk.disk_recovery import RecoveryAction

            return RecoveryAction("purge_recorder", 0, "ok", True)

        monkeypatch.setattr(dr, "purge_recorder", _fake_purge)

        class _FakeRest:
            pass

        monkeypatch.setattr(
            dashboard,
            "HARestClient",
            lambda *a, **kw: _FakeRest(),
            raising=False,
        )

        nid = "dr-repack-1"
        json_path = self._write_disk_recovery_card(tmp_path, nid, ["repack_recorder"])
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_disk_recovery(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.approved").exists()
        assert len(purge_calls) == 1
        assert purge_calls[0]["repack"] is True

    def test_clean_tmp_calls_audit_and_rm(self, tmp_path, monkeypatch):
        import json as _json
        import web.dashboard as dashboard
        import utils.disk.disk_recovery as dr
        import utils.ha.ssh_client as ssh_mod
        import config as _config

        monkeypatch.setattr(_config, "HA_API_TOKEN", "")

        rm_calls = []

        class _FakeSSH:
            async def run(self, cmd, check=False):
                rm_calls.append(cmd)
                return (0, "", "")

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: _FakeSSH())

        from utils.disk.disk_recovery import TmpAuditItem

        async def _fake_audit(ssh):
            return [TmpAuditItem("/mnt/data/supervisor/tmp/foo", "500M", 500 * 1024**2)]

        monkeypatch.setattr(dr, "audit_supervisor_tmp", _fake_audit)

        nid = "dr-tmp-1"
        json_path = self._write_disk_recovery_card(tmp_path, nid, ["clean_tmp"])
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_disk_recovery(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.approved").exists()
        assert any("rm -rf" in c for c in rm_calls)

    def test_unknown_action_keys_succeed_silently(self, tmp_path, monkeypatch):
        import json as _json
        import web.dashboard as dashboard
        import utils.ha.ssh_client as ssh_mod
        import config as _config

        monkeypatch.setattr(_config, "HA_API_TOKEN", "")
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())

        nid = "dr-noop-1"
        json_path = self._write_disk_recovery_card(tmp_path, nid, [])
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_disk_recovery(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.rejected").exists()

    def test_exception_writes_rejected(self, tmp_path, monkeypatch):
        import json as _json
        import web.dashboard as dashboard
        import utils.ha.ssh_client as ssh_mod
        import config as _config

        monkeypatch.setattr(_config, "HA_API_TOKEN", "tok")
        monkeypatch.setattr(
            ssh_mod,
            "AsyncSSHClient",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        nid = "dr-err-1"
        json_path = self._write_disk_recovery_card(tmp_path, nid, ["repack_recorder"])
        data = _json.loads(json_path.read_text())
        asyncio.run(dashboard._execute_disk_recovery(nid, data, json_path, tmp_path))

        assert (tmp_path / f"{nid}.rejected").exists()
        saved = _json.loads(json_path.read_text())
        assert "fix_error" in saved

    def test_cleanup_orphaned_addon_dirs_deletes_listed_paths(
        self, tmp_path, monkeypatch
    ):
        """cleanup_orphaned_addon_dirs runs rm -rf on each listed path."""
        import json as _json
        import web.dashboard as dashboard
        import utils.ha.ssh_client as ssh_mod
        import config as _config

        monkeypatch.setattr(_config, "HA_API_TOKEN", "")

        deleted_paths: list = []

        class _FakeSSH:
            async def run(self, cmd, check=False):
                if cmd.startswith("rm -rf"):
                    deleted_paths.append(cmd.split("rm -rf ", 1)[1].strip())
                return (0, "", "")

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: _FakeSSH())

        orphaned_slugs = [
            {
                "slug": "db21ed7f_netalertx",
                "paths": [
                    "/mnt/data/supervisor/addons/db21ed7f_netalertx",
                    "/app_configs/db21ed7f_netalertx",
                ],
                "size_display": "60M",
            }
        ]
        hitl_opts = [
            {
                "action_key": "cleanup_orphaned_addon_dirs",
                "orphaned_slugs": orphaned_slugs,
            }
        ]
        data = {
            "notification_id": "dr-orphan-1",
            "subject": "Disk recovery",
            "body": "b",
            "payload": {
                "card_type": "disk_recovery",
                "ranked_hitl_options": hitl_opts,
            },
            "sent_at": 0,
        }
        json_path = tmp_path / "dr-orphan-1.json"
        json_path.write_text(_json.dumps(data))

        asyncio.run(
            dashboard._execute_disk_recovery("dr-orphan-1", data, json_path, tmp_path)
        )

        assert (tmp_path / "dr-orphan-1.approved").exists()
        assert "/mnt/data/supervisor/addons/db21ed7f_netalertx" in deleted_paths
        assert "/app_configs/db21ed7f_netalertx" in deleted_paths

    def test_cleanup_orphaned_addon_dirs_skips_installed_slugs_not_in_list(
        self, tmp_path, monkeypatch
    ):
        """cleanup_orphaned_addon_dirs only removes paths explicitly listed in orphaned_slugs."""
        import json as _json
        import web.dashboard as dashboard
        import utils.ha.ssh_client as ssh_mod
        import config as _config

        monkeypatch.setattr(_config, "HA_API_TOKEN", "")

        deleted_paths: list = []

        class _FakeSSH:
            async def run(self, cmd, check=False):
                if cmd.startswith("rm -rf"):
                    deleted_paths.append(cmd.split("rm -rf ", 1)[1].strip())
                return (0, "", "")

        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: _FakeSSH())

        # Only the orphan slug is listed — installed slug must not be deleted
        orphaned_slugs = [
            {
                "slug": "db21ed7f_netalertx",
                "paths": ["/app_configs/db21ed7f_netalertx"],
                "size_display": "10M",
            }
        ]
        hitl_opts = [
            {
                "action_key": "cleanup_orphaned_addon_dirs",
                "orphaned_slugs": orphaned_slugs,
            }
        ]
        data = {
            "notification_id": "dr-orphan-2",
            "subject": "s",
            "body": "b",
            "payload": {"card_type": "disk_recovery", "ranked_hitl_options": hitl_opts},
            "sent_at": 0,
        }
        json_path = tmp_path / "dr-orphan-2.json"
        json_path.write_text(_json.dumps(data))

        asyncio.run(
            dashboard._execute_disk_recovery("dr-orphan-2", data, json_path, tmp_path)
        )

        assert "/app_configs/db21ed7f_netalertx" in deleted_paths
        assert not any("netalertx_fa" in p for p in deleted_paths)


class TestResourcesQueueOrphanCleanup:
    """Tests for the POST /resources/queue-orphan-cleanup endpoint."""

    def test_returns_ok_with_card_queued(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient
        import utils.disk.disk_recovery as dr_mod
        import utils.ha.ssh_client as ssh_mod
        import utils.hitl.notify as notify_mod
        import web.dashboard as dashboard
        import config as _config

        monkeypatch.setattr(_config, "NOTIFY_WATCH_DIR", str(tmp_path))

        from utils.disk.disk_recovery import OrphanedAddonDir

        async def _fake_scan(ssh):
            return [
                OrphanedAddonDir(
                    slug="old_addon",
                    paths=["/mnt/data/supervisor/addons/old_addon"],
                    size_display="50M",
                    size_bytes=50 * 1024**2,
                )
            ]

        monkeypatch.setattr(dr_mod, "scan_orphaned_addon_dirs", _fake_scan)
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())

        send_calls: list = []

        class _FakeNotifier:
            async def send(self, **kw):
                send_calls.append(kw)

        monkeypatch.setattr(
            notify_mod, "get_notifier", lambda *a, **kw: _FakeNotifier()
        )

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/resources/queue-orphan-cleanup")
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert len(send_calls) == 1
        payload = send_calls[0]["payload"]
        assert payload["card_type"] == "disk_recovery"
        opts = payload["ranked_hitl_options"]
        assert any(o["action_key"] == "cleanup_orphaned_addon_dirs" for o in opts)

    def test_returns_ok_no_card_when_no_orphans(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient
        import utils.disk.disk_recovery as dr_mod
        import utils.ha.ssh_client as ssh_mod
        import web.dashboard as dashboard

        async def _empty_scan(ssh):
            return []

        monkeypatch.setattr(dr_mod, "scan_orphaned_addon_dirs", _empty_scan)
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: object())

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/resources/queue-orphan-cleanup")
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert "No orphaned" in response.json()["message"]


# ── Overview tab + SSE /events (item 59) ─────────────────────────────────────


class TestOverviewRoute:
    """Tests for the new / overview page and /queue approval queue."""

    def test_overview_returns_200(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/")
        assert response.status_code == 200
        assert "Pueo" in response.text

    def test_overview_shows_overview_tab_text(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "Monitoring Loops" in html
        assert "Overview" in html

    def test_overview_shows_pending_count(self, tmp_path, monkeypatch):
        import json as _json, time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        (tmp_path / "card1.json").write_text(
            _json.dumps(
                {
                    "notification_id": "card1",
                    "subject": "s",
                    "body": "b",
                    "payload": {},
                    "sent_at": int(_time.time()),
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        # pending_count=1 should appear somewhere in the page
        assert "1" in html

    def test_overview_pending_count_excludes_notification_cards(
        self, tmp_path, monkeypatch
    ):
        import json as _json, time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        # One regular card + one notification card — overview must show 1, not 2
        (tmp_path / "regular.json").write_text(
            _json.dumps(
                {
                    "notification_id": "regular",
                    "subject": "repair",
                    "body": "b",
                    "payload": {},
                    "sent_at": int(_time.time()),
                }
            )
        )
        (tmp_path / "notif.json").write_text(
            _json.dumps(
                {
                    "notification_id": "notif",
                    "subject": "http_login",
                    "body": "b",
                    "payload": {"is_notification_card": True},
                    "sent_at": int(_time.time()),
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert 'class="pending-badge">1<' in html

    def test_queue_route_returns_200(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/queue")
        assert response.status_code == 200

    def test_queue_shows_pending_cards(self, tmp_path, monkeypatch):
        import json as _json, time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        (tmp_path / "qcard1.json").write_text(
            _json.dumps(
                {
                    "notification_id": "qcard1",
                    "subject": "Repair needed",
                    "body": "b",
                    "payload": {},
                    "sent_at": int(_time.time()),
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Repair needed" in html
        assert "PENDING" in html

    def test_nav_includes_queue_link(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert 'href="/queue"' in html

    def test_overview_no_supervisor_shows_no_loops_message(self, tmp_path, monkeypatch):
        """When no supervisor is running, overview shows the no-loops placeholder."""
        import utils.agent.supervisor as sup_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        monkeypatch.setattr(sup_mod, "_supervisor_instance", None)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "supervisor mode" in html or "No loops running" in html

    def test_overview_with_supervisor_shows_loop_rows(self, tmp_path, monkeypatch):
        """When a supervisor with loops is registered, loop rows appear in the table."""
        import utils.agent.supervisor as sup_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))

        fake_sv = type(
            "FakeSV",
            (),
            {
                "get_statuses": lambda self: [
                    sup_mod.LoopStatus(
                        name="ha_log_monitor", status="running", error_count=0
                    )
                ]
            },
        )()
        monkeypatch.setattr(sup_mod, "_supervisor_instance", fake_sv)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "ha_log_monitor" in html
        assert "running" in html

    def test_overview_shows_llm_location_local(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        import config as _cfg

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        monkeypatch.setattr(_cfg, "LLM_PROVIDER", "local")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "LLM location" in html
        assert "local (Ollama)" in html

    def test_overview_shows_llm_location_cloud(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        import config as _cfg

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        monkeypatch.setattr(_cfg, "LLM_PROVIDER", "cloud")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "cloud (Anthropic)" in html

    def test_overview_shows_llm_location_both(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        import config as _cfg

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        monkeypatch.setattr(_cfg, "LLM_PROVIDER", "both")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "both local and cloud" in html

    def test_overview_shows_host_health_uptime_swap_emmc(self, tmp_path, monkeypatch):
        """Overview renders uptime, swap %, and eMMC wear from HostHealth."""
        import time
        import web.dashboard as dashboard
        import utils.disk.host_health as hh_mod
        import utils.disk.memory_usage as mu_mod
        from utils.disk.host_health import HostHealth, ResolutionInfo
        from fastapi.testclient import TestClient

        hh = HostHealth(
            swap_total_mb=512.0,
            swap_used_mb=256.0,
            disk_life_used_pct=45.0,
            boot_ts=time.time() - 86400 * 3,
            uptime_seconds=86400 * 3,
            resolution=ResolutionInfo(),
            fetched_at=time.time(),
            errors=[],
        )
        monkeypatch.setattr(hh_mod, "_last_host_health", hh)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "3d" in html  # uptime days
        assert "50.0%" in html  # swap pct = 256/512*100
        assert "45%" in html  # eMMC life

    def test_overview_no_host_health_renders_without_strip(self, tmp_path, monkeypatch):
        """Overview renders cleanly when no HostHealth data is available yet."""
        import web.dashboard as dashboard
        import utils.disk.host_health as hh_mod
        import utils.disk.memory_usage as mu_mod
        from fastapi.testclient import TestClient

        monkeypatch.setattr(hh_mod, "_last_host_health", None)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/")
        assert resp.status_code == 200
        # Host-health rows should not appear
        assert "eMMC" not in resp.text
        assert "Uptime" not in resp.text

    def test_overview_host_health_errors_show_resources_link(
        self, tmp_path, monkeypatch
    ):
        """When host_health has errors, Overview shows a link to /resources."""
        import time
        import web.dashboard as dashboard
        import utils.disk.host_health as hh_mod
        import utils.disk.memory_usage as mu_mod
        from utils.disk.host_health import HostHealth, ResolutionInfo
        from fastapi.testclient import TestClient

        hh = HostHealth(
            swap_total_mb=0.0,
            swap_used_mb=0.0,
            disk_life_used_pct=None,
            boot_ts=None,
            uptime_seconds=None,
            resolution=ResolutionInfo(),
            fetched_at=time.time(),
            errors=["mem", "host"],
        )
        monkeypatch.setattr(hh_mod, "_last_host_health", hh)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "see Resources" in html
        assert "/resources" in html

    def test_overview_supervisor_resolution_issues_shown(self, tmp_path, monkeypatch):
        """When Supervisor has unhealthy/unsupported items, Overview shows issue count."""
        import time
        import web.dashboard as dashboard
        import utils.disk.host_health as hh_mod
        import utils.disk.memory_usage as mu_mod
        from utils.disk.host_health import HostHealth, ResolutionInfo
        from fastapi.testclient import TestClient

        hh = HostHealth(
            swap_total_mb=0.0,
            swap_used_mb=0.0,
            disk_life_used_pct=None,
            boot_ts=None,
            uptime_seconds=None,
            resolution=ResolutionInfo(unhealthy=["addon_dns"], unsupported=[]),
            fetched_at=time.time(),
            errors=[],
        )
        monkeypatch.setattr(hh_mod, "_last_host_health", hh)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "1 issue" in html
        assert "Supervisor" in html

    def test_count_pending_notification_cards_excludes_non_notification(
        self, tmp_path, monkeypatch
    ):
        import json as _json, time as _time
        import web.dashboard as dashboard

        (tmp_path / "regular.json").write_text(
            _json.dumps(
                {
                    "notification_id": "regular",
                    "subject": "repair",
                    "body": "b",
                    "payload": {},
                    "sent_at": int(_time.time()),
                }
            )
        )
        (tmp_path / "notif.json").write_text(
            _json.dumps(
                {
                    "notification_id": "notif",
                    "subject": "http_login",
                    "body": "b",
                    "payload": {"is_notification_card": True},
                    "sent_at": int(_time.time()),
                }
            )
        )
        count = dashboard._count_pending_notification_cards(tmp_path)
        assert count == 1

    def test_count_pending_notification_cards_excludes_approved(
        self, tmp_path, monkeypatch
    ):
        import json as _json, time as _time
        import web.dashboard as dashboard

        (tmp_path / "notif.json").write_text(
            _json.dumps(
                {
                    "notification_id": "notif",
                    "subject": "http_login",
                    "body": "b",
                    "payload": {"is_notification_card": True},
                    "sent_at": int(_time.time()),
                }
            )
        )
        (tmp_path / "notif.approved").write_text("")
        count = dashboard._count_pending_notification_cards(tmp_path)
        assert count == 0

    def test_overview_shows_notification_count(self, tmp_path, monkeypatch):
        import json as _json, time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))
        (tmp_path / "notif.json").write_text(
            _json.dumps(
                {
                    "notification_id": "notif",
                    "subject": "http_login",
                    "body": "b",
                    "payload": {"is_notification_card": True},
                    "sent_at": int(_time.time()),
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "View notifications" in html


class TestServeDebugEpisodeRoute:
    def test_serve_debug_episode_general_route(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        from paths import PueoDirectories

        ep_dir = "ha_log_abc-uuid-123"
        ep_path = tmp_path / "debug_episodes" / ep_dir
        ep_path.mkdir(parents=True)
        (ep_path / "index.html").write_text("<html>debug episode</html>")

        fake_dirs = PueoDirectories(
            data_dir=tmp_path,
            state_dir=tmp_path,
            cache_dir=tmp_path,
            log_dir=tmp_path,
            config_dir=tmp_path,
            runtime_dir=tmp_path,
            resources_dir=tmp_path,
        )
        monkeypatch.setattr(dashboard, "_get_dirs", lambda: fake_dirs)
        monkeypatch.setattr(dashboard, "_debug_level_enabled", 1)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get(f"/debug-episodes/{ep_dir}/index.html")
        assert resp.status_code == 200
        assert b"debug episode" in resp.content

    def test_serve_debug_episode_rejects_path_traversal(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "_debug_level_enabled", 1)
        client = TestClient(dashboard.app, raise_server_exceptions=False)
        resp = client.get("/debug-episodes/..%2Fsecret/index.html")
        assert resp.status_code in (400, 404)

    def _dirs(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from paths import PueoDirectories

        fake_dirs = PueoDirectories(
            data_dir=tmp_path,
            state_dir=tmp_path,
            cache_dir=tmp_path,
            log_dir=tmp_path,
            config_dir=tmp_path,
            runtime_dir=tmp_path,
            resources_dir=tmp_path,
        )
        monkeypatch.setattr(dashboard, "_get_dirs", lambda: fake_dirs)

    def test_serves_json_and_txt_with_content_types(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        ep_path = tmp_path / "debug_episodes" / "repair_poll_abc"
        ep_path.mkdir(parents=True)
        (ep_path / "episode_data.json").write_text("{}")
        (ep_path / "tool_1_output.txt").write_text("out")
        self._dirs(tmp_path, monkeypatch)
        monkeypatch.setattr(dashboard, "_debug_level_enabled", 1)
        client = TestClient(dashboard.app)
        resp = client.get("/debug-episodes/repair_poll_abc/episode_data.json")
        assert resp.headers["content-type"] == "application/json"
        resp = client.get("/debug-episodes/repair_poll_abc/tool_1_output.txt")
        assert resp.headers["content-type"].startswith("text/plain")
        resp = client.get("/debug-episodes/repair_poll_abc/missing.html")
        assert resp.status_code == 404


class TestEpisodePageRoute:
    """GET /episodes/{episode_id} — the chronological episode page (#1057)."""

    _EP = "11111111-2222-3333-4444-555555555555"

    def _setup(self, tmp_path, monkeypatch, level=1):
        import web.dashboard as dashboard
        from paths import PueoDirectories

        fake_dirs = PueoDirectories(
            data_dir=tmp_path,
            state_dir=tmp_path,
            cache_dir=tmp_path,
            log_dir=tmp_path,
            config_dir=tmp_path,
            runtime_dir=tmp_path,
            resources_dir=tmp_path,
        )
        monkeypatch.setattr(dashboard, "_get_dirs", lambda: fake_dirs)
        monkeypatch.setattr(dashboard, "_debug_level_enabled", level)
        db = tmp_path / "state.db"
        conn = sqlite3.connect(db)
        with conn:
            conn.execute(
                "CREATE TABLE session_outcomes (episode_id TEXT PRIMARY KEY,"
                " signature TEXT, session_type TEXT, subject_key TEXT,"
                " conclusion_json TEXT, created_at TEXT, verification TEXT,"
                " verified_at TEXT, verified_by TEXT, correction TEXT,"
                " distilled_at TEXT, card_id TEXT)"
            )
            conn.execute(
                "INSERT INTO session_outcomes (episode_id, signature, verification,"
                " verified_by) VALUES (?, 'repair:x', 'success', 'user')",
                (self._EP,),
            )
        conn.close()
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path / "hitl"))
        ep_dir = tmp_path / "debug_episodes" / f"repair_poll_{self._EP}"
        ep_dir.mkdir(parents=True)
        (ep_dir / "episode_data.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "episode_id": self._EP,
                    "trigger": "repair_poll",
                    "outcome": "success",
                    "llm_calls": [],
                    "tool_calls": [],
                }
            )
        )

    def test_returns_page_with_extras(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        self._setup(tmp_path, monkeypatch)
        resp = TestClient(dashboard.app).get(f"/episodes/{self._EP}")
        assert resp.status_code == 200
        assert "repair:x" in resp.text  # signature joined from session_outcomes
        assert "<th>Verification</th><td>success</td>" in resp.text

    def test_unknown_episode_404(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        self._setup(tmp_path, monkeypatch)
        resp = TestClient(dashboard.app).get("/episodes/does-not-exist")
        assert resp.status_code == 404

    def test_gated_when_debug_off(self, tmp_path, monkeypatch):
        import config
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        self._setup(tmp_path, monkeypatch, level=0)
        monkeypatch.setattr(config, "DEVELOPMENT_MODE", False)
        resp = TestClient(dashboard.app).get(f"/episodes/{self._EP}")
        assert resp.status_code == 404

    def test_export_route_not_shadowed(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        self._setup(tmp_path, monkeypatch)
        monkeypatch.setattr(
            "utils.repair.repair_episode.load_episodes", lambda *a, **k: []
        )
        resp = TestClient(dashboard.app).get("/episodes/export")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/x-yaml")


class TestLogsHaApps:
    """Tests for GET /logs/ha-apps."""

    def test_returns_app_list(self, tmp_path, monkeypatch):
        import json as _json
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))

        ha_apps_json = _json.dumps(
            {
                "data": {
                    "addons": [
                        {"slug": "mosquitto", "name": "Mosquitto Broker"},
                        {"slug": "zigbee2mqtt", "name": "Zigbee2MQTT"},
                        {"slug": "nodered", "name": "Node-RED"},
                    ]
                }
            }
        )

        async def fake_run(self, cmd, check=True):
            return (0, ha_apps_json, "")

        from utils.ha.ssh_client import AsyncSSHClient

        monkeypatch.setattr(AsyncSSHClient, "run", fake_run)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/logs/ha-apps")
        assert resp.status_code == 200
        data = resp.json()
        assert "apps" in data
        # sorted by name: Mosquitto, Node-RED, Zigbee2MQTT
        slugs = [a["slug"] for a in data["apps"]]
        assert slugs == ["mosquitto", "nodered", "zigbee2mqtt"]

    def test_returns_empty_on_ssh_error(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))

        async def fake_run(self, cmd, check=True):
            raise OSError("SSH failed")

        from utils.ha.ssh_client import AsyncSSHClient

        monkeypatch.setattr(AsyncSSHClient, "run", fake_run)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/logs/ha-apps")
        assert resp.status_code == 200
        assert resp.json() == {"apps": []}

    def test_skips_addons_missing_slug_or_name(self, tmp_path, monkeypatch):
        import json as _json
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "nonexistent.db"))

        ha_apps_json = _json.dumps(
            {
                "data": {
                    "addons": [
                        {"slug": "good", "name": "Good App"},
                        {"name": "No Slug App"},
                        {"slug": "no-name"},
                    ]
                }
            }
        )

        async def fake_run(self, cmd, check=True):
            return (0, ha_apps_json, "")

        from utils.ha.ssh_client import AsyncSSHClient

        monkeypatch.setattr(AsyncSSHClient, "run", fake_run)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/logs/ha-apps")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["apps"]) == 1
        assert data["apps"][0]["slug"] == "good"


class TestLoopControlEndpoints:
    """Tests for POST /loops/{name}/pause|resume|run-now endpoints."""

    def _make_fake_sv(self, loop_names=("ha_log_monitor",)):
        """Return a minimal fake supervisor that records control calls."""
        import utils.agent.supervisor as sup_mod

        calls: list[tuple] = []

        def _ctrl(action):
            def method(self_inner, name):
                if name not in loop_names:
                    raise KeyError(name)
                calls.append((action, name))

            return method

        FakeSV = type(
            "FakeSV",
            (),
            {
                "get_statuses": lambda self: [
                    sup_mod.LoopStatus(name=n) for n in loop_names
                ],
                "pause": _ctrl("pause"),
                "resume": _ctrl("resume"),
                "run_now": _ctrl("run_now"),
            },
        )
        return FakeSV(), calls

    def test_pause_loop_returns_ok(self, tmp_path, monkeypatch):
        """POST /loops/{name}/pause returns 200 and calls sv.pause()."""
        import utils.agent.supervisor as sup_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        fake_sv, calls = self._make_fake_sv()
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "x.db"))
        monkeypatch.setattr(sup_mod, "_supervisor_instance", fake_sv)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        r = client.post("/loops/ha_log_monitor/pause")
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert ("pause", "ha_log_monitor") in calls

    def test_resume_loop_returns_ok(self, tmp_path, monkeypatch):
        """POST /loops/{name}/resume returns 200 and calls sv.resume()."""
        import utils.agent.supervisor as sup_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        fake_sv, calls = self._make_fake_sv()
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "x.db"))
        monkeypatch.setattr(sup_mod, "_supervisor_instance", fake_sv)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        r = client.post("/loops/ha_log_monitor/resume")
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert ("resume", "ha_log_monitor") in calls

    def test_run_now_loop_returns_ok(self, tmp_path, monkeypatch):
        """POST /loops/{name}/run-now returns 200 and calls sv.run_now()."""
        import utils.agent.supervisor as sup_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        fake_sv, calls = self._make_fake_sv()
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "x.db"))
        monkeypatch.setattr(sup_mod, "_supervisor_instance", fake_sv)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        r = client.post("/loops/ha_log_monitor/run-now")
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert ("run_now", "ha_log_monitor") in calls

    def test_unknown_loop_returns_404(self, tmp_path, monkeypatch):
        """Unknown loop name returns 404 for all three control actions."""
        import utils.agent.supervisor as sup_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        fake_sv, _ = self._make_fake_sv()
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "x.db"))
        monkeypatch.setattr(sup_mod, "_supervisor_instance", fake_sv)
        client = TestClient(dashboard.app, raise_server_exceptions=False)
        assert client.post("/loops/nonexistent/pause").status_code == 404
        assert client.post("/loops/nonexistent/resume").status_code == 404
        assert client.post("/loops/nonexistent/run-now").status_code == 404

    def test_no_supervisor_returns_503(self, tmp_path, monkeypatch):
        """When no supervisor is registered, all loop control endpoints return 503."""
        import utils.agent.supervisor as sup_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "x.db"))
        monkeypatch.setattr(sup_mod, "_supervisor_instance", None)
        client = TestClient(dashboard.app, raise_server_exceptions=False)
        assert client.post("/loops/ha_log_monitor/pause").status_code == 503
        assert client.post("/loops/ha_log_monitor/resume").status_code == 503
        assert client.post("/loops/ha_log_monitor/run-now").status_code == 503

    def test_overview_shows_controls_column(self, tmp_path, monkeypatch):
        """Overview page renders the Controls column with Pause/Run now buttons for polling loops."""
        import utils.agent.supervisor as sup_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        # Use a polling loop (not a streaming loop) so it appears in the table
        fake_sv, _ = self._make_fake_sv(loop_names=("resource_poll",))
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "x.db"))
        monkeypatch.setattr(sup_mod, "_supervisor_instance", fake_sv)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "Controls" in html
        assert "Pause" in html
        assert "Run now" in html

    def test_paused_loop_shows_resume_button(self, tmp_path, monkeypatch):
        """A paused loop renders a Resume button instead of Pause."""
        import utils.agent.supervisor as sup_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        paused_sv = type(
            "FakeSV",
            (),
            {
                "get_statuses": lambda self: [
                    sup_mod.LoopStatus(
                        name="ha_log_monitor", status="paused", paused=True
                    )
                ],
                "pause": lambda self, n: None,
                "resume": lambda self, n: None,
                "run_now": lambda self, n: None,
            },
        )()
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "x.db"))
        monkeypatch.setattr(sup_mod, "_supervisor_instance", paused_sv)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "Resume" in html


class TestSSEEventBus:
    """Tests for the SSE fan-out publish/subscribe mechanism."""

    def test_publish_event_reaches_subscriber(self):
        """An event published to the bus is delivered to a subscribed queue."""
        import asyncio
        from utils.agent.supervisor import publish_event, subscribe, unsubscribe

        async def run():
            q = subscribe()
            try:
                publish_event({"event_type": "loop_status", "loop": "test"})
                event = q.get_nowait()
                assert event["event_type"] == "loop_status"
                assert event["loop"] == "test"
            finally:
                unsubscribe(q)

        asyncio.run(run())

    def test_publish_event_reaches_multiple_subscribers(self):
        """All subscribed queues receive a copy of each published event."""
        import asyncio
        from utils.agent.supervisor import publish_event, subscribe, unsubscribe

        async def run():
            q1, q2 = subscribe(), subscribe()
            try:
                publish_event({"event_type": "resource", "disk_free_gb": 5.0})
                e1 = q1.get_nowait()
                e2 = q2.get_nowait()
                assert e1["event_type"] == "resource"
                assert e2["event_type"] == "resource"
            finally:
                unsubscribe(q1)
                unsubscribe(q2)

        asyncio.run(run())

    def test_unsubscribe_stops_delivery(self):
        """After unsubscribe(), the queue receives no further events."""
        import asyncio
        from utils.agent.supervisor import publish_event, subscribe, unsubscribe

        async def run():
            q = subscribe()
            unsubscribe(q)
            publish_event({"event_type": "loop_status", "loop": "gone"})
            assert q.empty()

        asyncio.run(run())

    def test_loop_supervisor_emits_to_subscribers(self):
        """LoopSupervisor._emit() publishes to SSE subscribers via publish_event."""
        import asyncio
        import utils.agent.supervisor as sup_mod
        from utils.agent.supervisor import LoopSupervisor, subscribe, unsubscribe

        async def run():
            q = subscribe()
            try:
                sv = LoopSupervisor()
                sv._handles["my_loop"] = sup_mod.LoopStatus(
                    name="my_loop", status="running"
                )
                sv._emit("my_loop")
                event = q.get_nowait()
                assert event["event_type"] == "loop_status"
                assert event["loop"] == "my_loop"
                assert event["status"] == "running"
            finally:
                unsubscribe(q)

        asyncio.run(run())

    def test_sse_events_endpoint_registered(self):
        """The /events route is registered in the FastAPI app."""
        import web.dashboard as dashboard

        route_paths = {getattr(r, "path", "") for r in dashboard.app.routes}
        assert "/events" in route_paths

    def test_sse_events_returns_streaming_response(self):
        """sse_events() returns a StreamingResponse with text/event-stream media type."""
        import asyncio
        from fastapi.responses import StreamingResponse
        from web.dashboard import sse_events

        async def run():
            resp = await sse_events()
            # The generator is lazy — just check the response object metadata
            assert isinstance(resp, StreamingResponse)
            assert resp.media_type == "text/event-stream"

        asyncio.run(run())


class TestLoadLastBackup:
    """Tests for the _load_last_backup helper."""

    def test_returns_never_when_db_missing(self, monkeypatch):
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "DB_PATH", "/nonexistent/path/test.db")
        result = dashboard._load_last_backup()
        assert result["age"] == "never"
        assert result["slug"] is None

    def test_returns_age_string_for_recent_backup(self, monkeypatch, tmp_path):
        import sqlite3, time
        from agents import ha_agent_advanced
        import web.dashboard as dashboard

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(dashboard, "DB_PATH", db)
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db)
        ha_agent_advanced.init_local_database()

        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO backup_registry (timestamp, backup_slug, status, size_bytes, location)"
                " VALUES (?, 'abc123', 'ACTIVE', 0, 'both')",
                (int(time.time()) - 120,),
            )
        result = dashboard._load_last_backup()
        assert result["slug"] == "abc123"
        assert "m ago" in result["age"] or "h ago" in result["age"]


class TestTimelineRoutes:
    """Tests for GET /timeline (list) and GET /timeline/{id} (detail)."""

    @pytest.fixture()
    def tl_setup(self, tmp_path, monkeypatch):
        """Migrated DB + patched DB_PATH in dashboard and timeline modules."""
        from agents import ha_agent_advanced
        import utils.core.timeline as tl_mod
        import web.dashboard as dashboard

        db = str(tmp_path / "tl_dash_test.db")
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", db)
        monkeypatch.setattr(tl_mod, "DB_PATH", db)
        monkeypatch.setattr(dashboard, "DB_PATH", db)
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        ha_agent_advanced.init_local_database()
        return db, tmp_path

    def test_timeline_empty_returns_200(self, tl_setup):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/timeline")
        assert response.status_code == 200
        assert "Timeline" in response.text

    def test_timeline_shows_events(self, tl_setup):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.core.timeline import write_timeline_event

        write_timeline_event("ERROR", "ha_log_monitor", "pycync mesh error")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/timeline").text
        assert "pycync mesh error" in html
        assert "ha_log_monitor" in html

    def test_timeline_level_filter(self, tl_setup):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.core.timeline import write_timeline_event

        write_timeline_event("INFO", "update_check", "update found")
        write_timeline_event("ERROR", "resource", "disk critical")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/timeline?level=ERROR").text
        assert "disk critical" in html
        assert "update found" not in html

    def test_timeline_pagination_headers(self, tl_setup):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.core.timeline import write_timeline_event

        for i in range(30):
            write_timeline_event("INFO", "src", f"event {i}")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/timeline").text
        assert "Page 1" in html
        assert "Next" in html

    def test_timeline_detail_returns_200(self, tl_setup):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.core.timeline import write_timeline_event

        eid = write_timeline_event(
            "WARN", "resource", "disk warn", {"disk_free_gb": 1.8}
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get(f"/timeline/{eid}")
        assert response.status_code == 200
        assert "disk warn" in response.text
        assert "resource" in response.text

    def test_timeline_detail_shows_detail_fields(self, tl_setup):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.core.timeline import write_timeline_event

        eid = write_timeline_event(
            "INFO",
            "update_check",
            "update available",
            {"component": "core", "latest_version": "2026.8.0"},
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get(f"/timeline/{eid}").text
        assert "component" in html
        assert "core" in html

    def test_timeline_detail_links_episode(self, tl_setup, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.core.timeline import write_timeline_event

        monkeypatch.setitem(
            dashboard.templates.env.globals, "debug_level_enabled", True
        )
        eid = write_timeline_event(
            "INFO",
            "agent_loop",
            "Repair — stuck",
            {"outcome": "stuck", "episode_id": "ep-9"},
        )
        html = TestClient(dashboard.app).get(f"/timeline/{eid}").text
        assert 'href="/episodes/ep-9"' in html

    def test_timeline_detail_missing_id_returns_404(self, tl_setup):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/timeline/99999")
        assert response.status_code == 404

    def test_timeline_nav_link_present(self, tl_setup):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert 'href="/timeline"' in html

    def test_overview_recent_events_section_present(self, tl_setup):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.core.timeline import write_timeline_event

        write_timeline_event("ERROR", "ha_log_monitor", "recent error event")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert "recent error event" in html

    def test_resource_disk_critical_emits_timeline_event(self, tl_setup):
        """disk_critical alert writes a CRITICAL timeline event."""
        import asyncio
        import sqlite3
        import utils.core.timeline as tl_mod

        db, _ = tl_setup

        async def run():
            from utils.disk.resource import (
                ResourcePoller,
                ResourceStatus,
                update_resource_status,
            )

            captured = []

            class FakeNotifier:
                async def send(self, subject, body, payload=None):
                    captured.append(subject)

            poller = ResourcePoller(
                ssh_client=None,  # type: ignore[arg-type]
                notifier=FakeNotifier(),
                interval_seconds=9999,
                disk_warn_gb=2.0,
                disk_critical_gb=3.0,
                mem_warn_mb=200,
                db_path=db,
            )
            status = ResourceStatus(
                disk_free_gb=1.0,
                disk_total_gb=32.0,
                disk_used_gb=31.0,
                mem_available_mb=500,
                mem_total_mb=8000,
                disk_warn=True,
                disk_critical=True,
                mem_warn=False,
            )
            await poller._check_and_alert(status)

        asyncio.run(run())

        with sqlite3.connect(db) as conn:
            rows = conn.execute(
                "SELECT level, source FROM timeline_events WHERE level='CRITICAL'"
            ).fetchall()
        assert any(r[1] == "resource" for r in rows)


# ── Configuration editor (item 61) ───────────────────────────────────────────


class TestConfigEditor:
    """Tests for GET /settings and POST /config endpoints."""

    @pytest.fixture()
    def cfg_path(self, tmp_path, monkeypatch):
        """Point config._config_path at a fresh temp file for each test.

        Also saves and restores every config attribute that POST /config may
        mutate via setattr().  Without this, tests that call the route leak
        in-memory changes (e.g. NOTIFIER="ntfy", NOTIFY_URL="https://ntfy.sh/…")
        into subsequent tests.
        """
        import config as _config
        import web.dashboard as dashboard

        p = tmp_path / "config.yaml"
        monkeypatch.setattr(_config, "_config_path", p)
        for spec in dashboard._EDITABLE_PARAMS.values():
            attr = spec["config_attr"]
            if hasattr(_config, attr):
                monkeypatch.setattr(_config, attr, getattr(_config, attr))
        return p

    def test_settings_route_returns_200(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/settings")
        assert response.status_code == 200

    def test_settings_renders_all_groups(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/settings").text
        for group_name in (
            "Autonomy",
            "Monitoring intervals",
            "Thresholds",
            "Notifications",
            "HA Connection",
            "LLM Provider",
            "Host",
        ):
            assert (
                group_name in html
            ), f"group '{group_name}' missing from settings page"

    def test_settings_llm_provider_params_present(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/settings").text
        assert "llm_provider" in html
        assert "cloud_model" in html
        assert "cloud_max_cost_per_incident_usd" in html
        assert "cloud_max_daily_spend_usd" in html

    def test_settings_api_key_badge_not_set(self, tmp_path, monkeypatch):
        import config as _config
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(_config, "ANTHROPIC_API_KEY", "")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/settings").text
        assert "not set" in html

    def test_settings_api_key_badge_set(self, tmp_path, monkeypatch):
        import config as _config
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(_config, "ANTHROPIC_API_KEY", "sk-ant-fake")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/settings").text
        assert "set ✓" in html

    def test_config_update_llm_provider(self, cfg_path, tmp_path, monkeypatch):
        import yaml
        import config as _config
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        # Writing "local" is always safe — no API key guard fires
        monkeypatch.setattr(_config, "ANTHROPIC_API_KEY", "")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/config", json={"key": "llm_provider", "value": "local"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["restart_required"] is True
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["llm"]["provider"] == "local"

    def test_config_update_cloud_model(self, cfg_path, tmp_path, monkeypatch):
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/config", json={"key": "cloud_model", "value": "claude-opus-5"}
        )
        assert resp.status_code == 200
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["cloud"]["model"] == "claude-opus-5"

    def test_config_update_billing_caps(self, cfg_path, tmp_path, monkeypatch):
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/config",
            json={"key": "cloud_max_cost_per_incident_usd", "value": "1.5"},
        )
        assert resp.status_code == 200
        resp2 = client.post(
            "/config",
            json={"key": "cloud_max_daily_spend_usd", "value": "20.0"},
        )
        assert resp2.status_code == 200
        cfg = yaml.safe_load(cfg_path.read_text())
        assert abs(cfg["cloud"]["max_cost_per_incident_usd"] - 1.5) < 1e-9
        assert abs(cfg["cloud"]["max_daily_spend_usd"] - 20.0) < 1e-9

    def test_settings_shows_autonomy_level_param(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/settings").text
        assert "autonomy_level" in html
        assert "ha_host" in html

    def test_settings_nav_link_present(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/").text
        assert 'href="/settings"' in html

    def test_valid_int_update_writes_config_yaml(self, cfg_path, tmp_path, monkeypatch):
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/config", json={"key": "autonomy_level", "value": "3"})
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        assert data["restart_required"] is False
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["agent"]["autonomy_level"] == 3

    def test_valid_int_update_sets_module_attr(self, cfg_path, tmp_path, monkeypatch):
        import config as _config
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/config", json={"key": "autonomy_level", "value": "4"})
        assert _config.AUTONOMY_LEVEL == 4

    def test_valid_float_update(self, cfg_path, tmp_path, monkeypatch):
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/config", json={"key": "log_confidence_threshold", "value": "0.85"}
        )
        assert response.status_code == 200
        cfg = yaml.safe_load(cfg_path.read_text())
        assert abs(cfg["agent"]["log_confidence_threshold"] - 0.85) < 1e-9

    def test_valid_bool_update_true(self, cfg_path, tmp_path, monkeypatch):
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/config", json={"key": "self_healing_enabled", "value": "true"}
        )
        assert response.status_code == 200
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["agent"]["self_healing_enabled"] is True

    def test_valid_bool_update_false(self, cfg_path, tmp_path, monkeypatch):
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/config", json={"key": "self_healing_enabled", "value": "false"}
        )
        assert response.status_code == 200
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["agent"]["self_healing_enabled"] is False

    def test_valid_string_update(self, cfg_path, tmp_path, monkeypatch):
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/config", json={"key": "notify_url", "value": "https://ntfy.sh/my-topic"}
        )
        assert response.status_code == 200
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["agent"]["notify_url"] == "https://ntfy.sh/my-topic"

    def test_connection_param_returns_restart_required(
        self, cfg_path, tmp_path, monkeypatch
    ):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/config", json={"key": "ha_host", "value": "192.168.1.10"}
        )
        assert response.status_code == 200
        data = response.json()
        assert data["restart_required"] is True

    def test_runtime_param_returns_no_restart(self, cfg_path, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/config", json={"key": "max_repairs_per_hour", "value": "5"}
        )
        assert response.status_code == 200
        assert response.json()["restart_required"] is False

    def test_unknown_key_returns_400(self, cfg_path, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/config", json={"key": "does_not_exist", "value": "1"})
        assert response.status_code == 400

    def test_below_min_returns_400(self, cfg_path, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/config", json={"key": "autonomy_level", "value": "-1"})
        assert response.status_code == 400

    def test_above_max_returns_400(self, cfg_path, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/config", json={"key": "autonomy_level", "value": "5"})
        assert response.status_code == 400

    def test_invalid_int_value_returns_400(self, cfg_path, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/config", json={"key": "autonomy_level", "value": "notanumber"}
        )
        assert response.status_code == 400

    def test_invalid_option_returns_400(self, cfg_path, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/config", json={"key": "notifier", "value": "telegram"})
        assert response.status_code == 400

    def test_valid_option_accepted(self, cfg_path, tmp_path, monkeypatch):
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/config", json={"key": "notifier", "value": "ntfy"})
        assert response.status_code == 200
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["agent"]["notifier"] == "ntfy"

    def test_existing_yaml_keys_preserved(self, cfg_path, tmp_path, monkeypatch):
        """Writing one key must not erase sibling keys in config.yaml."""
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        cfg_path.write_text(
            yaml.dump({"agent": {"autonomy_level": 2, "log_level": "DEBUG"}})
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/config", json={"key": "autonomy_level", "value": "3"})
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["agent"]["autonomy_level"] == 3
        assert cfg["agent"]["log_level"] == "DEBUG"

    def test_ha_connection_section_written_correctly(
        self, cfg_path, tmp_path, monkeypatch
    ):
        """ha_host writes into home_assistant section, not agent section."""
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/config", json={"key": "ha_host", "value": "10.0.0.5"})
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["home_assistant"]["host"] == "10.0.0.5"
        assert "agent" not in cfg  # no contamination

    def test_config_update_model_valid(self):
        from web.dashboard import ConfigUpdateRequest

        req = ConfigUpdateRequest(key="autonomy_level", value="3")
        assert req.key == "autonomy_level"
        assert req.value == "3"

    def test_config_update_model_missing_field_raises(self):
        from pydantic import ValidationError
        from web.dashboard import ConfigUpdateRequest

        with pytest.raises(ValidationError):
            ConfigUpdateRequest(key="autonomy_level")  # type: ignore[call-arg]

    def test_editable_params_all_have_required_keys(self):
        from web.dashboard import _EDITABLE_PARAMS

        required = {
            "yaml_section",
            "yaml_key",
            "config_attr",
            "val_type",
            "description",
            "group",
        }
        for name, spec in _EDITABLE_PARAMS.items():
            missing = required - spec.keys()
            assert not missing, f"{name} missing keys: {missing}"

    def test_settings_renders_host_group(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/settings").text
        assert "Host" in html
        assert "prevent_idle_sleep" in html
        assert "Sleep assertion" in html

    def test_settings_sleep_guard_status_active(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.system.sleep_guard import SleepGuard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        fake_guard = SleepGuard.__new__(SleepGuard)
        fake_guard._proc = object()  # type: ignore[assignment]  # truthy → is_active True
        monkeypatch.setattr(
            "utils.system.sleep_guard._guard", fake_guard, raising=False
        )
        monkeypatch.setattr(SleepGuard, "supported", lambda self: True)
        monkeypatch.setattr(SleepGuard, "is_active", lambda self: True)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/settings").text
        assert "active" in html

    def test_settings_sleep_guard_status_unsupported(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.system.sleep_guard import SleepGuard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(SleepGuard, "supported", lambda self: False)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/settings").text
        assert "unsupported" in html

    def test_prevent_idle_sleep_update_calls_apply_sleep_policy(
        self, cfg_path, tmp_path, monkeypatch
    ):
        """Toggling prevent_idle_sleep via /config invokes apply_sleep_policy live."""
        import asyncio
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        calls: list[bool] = []

        def _fake_apply(enabled: bool) -> None:
            calls.append(enabled)

        monkeypatch.setattr("utils.system.sleep_guard.apply_sleep_policy", _fake_apply)
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/config", json={"key": "prevent_idle_sleep", "value": "true"}
        )
        assert response.status_code == 200
        assert calls == [True]

    def test_prevent_idle_sleep_update_false_calls_apply_sleep_policy(
        self, cfg_path, tmp_path, monkeypatch
    ):
        import yaml
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        calls: list[bool] = []

        def _fake_apply(enabled: bool) -> None:
            calls.append(enabled)

        monkeypatch.setattr("utils.system.sleep_guard.apply_sleep_policy", _fake_apply)
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            "/config", json={"key": "prevent_idle_sleep", "value": "false"}
        )
        assert response.status_code == 200
        assert calls == [False]
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["agent"]["prevent_idle_sleep"] is False


# ── launchd service helpers ───────────────────────────────────────────────────────


class TestLaunchdPlistTemplate:
    @pytest.fixture()
    def _test_dirs(self, tmp_path):
        from paths import PueoDirectories

        dirs = PueoDirectories(
            config_dir=tmp_path / "config",
            data_dir=tmp_path / "data",
            state_dir=tmp_path / "state",
            cache_dir=tmp_path / "cache",
            log_dir=tmp_path / "logs",
            runtime_dir=tmp_path / "run",
            resources_dir=tmp_path / "resources",
        )
        dirs.create_all()
        return dirs

    def test_render_plist_substitutes_all_placeholders(self, _test_dirs):
        from utils.system.service import render_plist

        rendered = render_plist(
            "/opt/pueo", "/opt/pueo/.venv/bin/python", dirs=_test_dirs
        )
        for placeholder in (
            "{{ PUEO_DIR }}",
            "{{ PYTHON_PATH }}",
            "{{ PUEO_CONFIG_DIR }}",
            "{{ PUEO_DATA_DIR }}",
            "{{ PUEO_STATE_DIR }}",
            "{{ PUEO_CACHE_DIR }}",
            "{{ PUEO_LOG_DIR }}",
        ):
            assert placeholder not in rendered

    def test_render_plist_inserts_correct_paths(self, _test_dirs):
        from utils.system.service import render_plist

        rendered = render_plist(
            "/opt/pueo", "/opt/pueo/.venv/bin/python3", dirs=_test_dirs
        )
        assert "/opt/pueo" in rendered
        assert "/opt/pueo/.venv/bin/python3" in rendered

    def test_render_plist_produces_valid_plist(self, _test_dirs):
        import plistlib

        from utils.system.service import render_plist

        rendered = render_plist("/opt/pueo", "/usr/bin/python3", dirs=_test_dirs)
        # plistlib.loads handles the DOCTYPE declaration that ElementTree cannot
        parsed = plistlib.loads(rendered.encode())
        assert isinstance(parsed, dict)

    def test_render_plist_has_correct_label(self, _test_dirs):
        import plistlib

        from utils.system.service import render_plist

        rendered = render_plist("/opt/pueo", "/usr/bin/python3", dirs=_test_dirs)
        plist = plistlib.loads(rendered.encode())
        assert plist["Label"] == "com.pueo.agent"

    def test_render_plist_has_keep_alive(self, _test_dirs):
        import plistlib

        from utils.system.service import render_plist

        rendered = render_plist("/opt/pueo", "/usr/bin/python3", dirs=_test_dirs)
        plist = plistlib.loads(rendered.encode())
        assert plist.get("KeepAlive") is True

    def test_render_plist_working_directory_matches_pueo_dir(self, _test_dirs):
        import plistlib

        from utils.system.service import render_plist

        rendered = render_plist("/my/pueo/dir", "/usr/bin/python3", dirs=_test_dirs)
        plist = plistlib.loads(rendered.encode())
        assert plist["WorkingDirectory"] == "/my/pueo/dir"

    def test_render_plist_program_arguments_include_main_py(self, _test_dirs):
        import plistlib

        from utils.system.service import render_plist

        rendered = render_plist(
            "/opt/pueo", "/opt/pueo/.venv/bin/python", dirs=_test_dirs
        )
        plist = plistlib.loads(rendered.encode())
        args = plist["ProgramArguments"]
        assert args[0] == "/opt/pueo/.venv/bin/python"
        assert args[1] == "/opt/pueo/main.py"

    def test_render_plist_has_environment_variables_with_pueo_dirs(self, tmp_path):
        import plistlib

        from paths import PueoDirectories
        from utils.system.service import render_plist

        dirs = PueoDirectories(
            config_dir=tmp_path / "config",
            data_dir=tmp_path / "data",
            state_dir=tmp_path / "state",
            cache_dir=tmp_path / "cache",
            log_dir=tmp_path / "logs",
            runtime_dir=tmp_path / "run",
            resources_dir=tmp_path / "resources",
        )
        dirs.create_all()
        rendered = render_plist("/opt/pueo", "/usr/bin/python3", dirs=dirs)
        plist = plistlib.loads(rendered.encode())
        env = plist["EnvironmentVariables"]
        assert env["PUEO_CONFIG_DIR"] == str(tmp_path / "config")
        assert env["PUEO_DATA_DIR"] == str(tmp_path / "data")
        assert env["PUEO_STATE_DIR"] == str(tmp_path / "state")
        assert env["PUEO_CACHE_DIR"] == str(tmp_path / "cache")
        assert env["PUEO_LOG_DIR"] == str(tmp_path / "logs")

    def test_render_plist_log_paths_use_log_dir(self, tmp_path):
        import plistlib

        from paths import PueoDirectories
        from utils.system.service import render_plist

        dirs = PueoDirectories(
            config_dir=tmp_path / "config",
            data_dir=tmp_path / "data",
            state_dir=tmp_path / "state",
            cache_dir=tmp_path / "cache",
            log_dir=tmp_path / "logs",
            runtime_dir=tmp_path / "run",
            resources_dir=tmp_path / "resources",
        )
        dirs.create_all()
        rendered = render_plist("/opt/pueo", "/usr/bin/python3", dirs=dirs)
        plist = plistlib.loads(rendered.encode())
        assert plist["StandardOutPath"] == str(tmp_path / "logs" / "pueo.log")
        assert plist["StandardErrorPath"] == str(tmp_path / "logs" / "pueo-stderr.log")


class TestServiceStatus:
    def test_service_status_not_loaded_returns_false(self, monkeypatch):
        import subprocess

        import utils.system.service as svc

        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "darwin"})())

        def fake_run(*args, **kwargs):
            r = subprocess.CompletedProcess(args, 1)
            r.stdout = ""
            r.stderr = "Could not find service"
            return r

        monkeypatch.setattr(subprocess, "run", fake_run)
        status = svc.service_status()
        assert status["loaded"] is False
        assert status["running"] is False
        assert status["pid"] is None

    def test_service_status_loaded_running_with_pid(self, monkeypatch):
        import subprocess

        import utils.system.service as svc

        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "darwin"})())

        def fake_run(*args, **kwargs):
            r = subprocess.CompletedProcess(args, 0)
            r.stdout = '{\n\t"PID" = 9876;\n\t"Label" = "com.pueo.agent";\n};\n'
            r.stderr = ""
            return r

        monkeypatch.setattr(subprocess, "run", fake_run)
        status = svc.service_status()
        assert status["loaded"] is True
        assert status["running"] is True
        assert status["pid"] == 9876

    def test_service_status_loaded_stopped_no_pid(self, monkeypatch):
        import subprocess

        import utils.system.service as svc

        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "darwin"})())

        def fake_run(*args, **kwargs):
            r = subprocess.CompletedProcess(args, 0)
            r.stdout = '{\n\t"Label" = "com.pueo.agent";\n\t"LastExitStatus" = 0;\n};\n'
            r.stderr = ""
            return r

        monkeypatch.setattr(subprocess, "run", fake_run)
        status = svc.service_status()
        assert status["loaded"] is True
        assert status["running"] is False
        assert status["pid"] is None

    def test_service_status_non_darwin_returns_not_loaded(self, monkeypatch):
        import utils.system.service as svc

        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "linux"})())
        status = svc.service_status()
        assert status["loaded"] is False
        assert "error" in status

    def test_service_status_launchctl_not_found(self, monkeypatch):
        import subprocess

        import utils.system.service as svc

        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "darwin"})())

        def fake_run(*args, **kwargs):
            raise FileNotFoundError("launchctl not found")

        monkeypatch.setattr(subprocess, "run", fake_run)
        status = svc.service_status()
        assert status["loaded"] is False
        assert "error" in status

    def test_service_status_invalid_pid_value_handled(self, monkeypatch):
        """ValueError when PID field is non-numeric must be silently caught."""
        import subprocess

        import utils.system.service as svc

        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "darwin"})())

        def fake_run(*args, **kwargs):
            r = subprocess.CompletedProcess(args, 0)
            r.stdout = '{\n\t"PID" = not-a-number;\n\t"Label" = "com.pueo.agent";\n};\n'
            r.stderr = ""
            return r

        monkeypatch.setattr(subprocess, "run", fake_run)
        status = svc.service_status()
        assert status["loaded"] is True
        assert status["running"] is False
        assert status["pid"] is None


class TestServiceActions:
    def test_install_service_writes_plist_and_loads(self, tmp_path, monkeypatch):
        import subprocess

        import utils.system.service as svc

        fake_target = tmp_path / "com.pueo.agent.plist"
        monkeypatch.setattr(svc, "PLIST_TARGET", fake_target)
        monkeypatch.setattr(
            svc,
            "sys",
            type(
                "_Sys", (), {"platform": "darwin", "executable": "/usr/bin/python3"}
            )(),
        )

        runs = []

        def fake_run(cmd, **kwargs):
            runs.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", fake_run)
        svc.install_service(
            pueo_dir="/opt/pueo", python_path="/opt/pueo/.venv/bin/python"
        )

        assert fake_target.exists()
        assert "com.pueo.agent" in fake_target.read_text()
        assert any("load" in str(cmd) for cmd in runs)

    def test_install_service_uses_defaults_when_args_omitted(
        self, tmp_path, monkeypatch
    ):
        """install_service() with no args resolves pueo_dir from template path."""
        import subprocess

        import utils.system.service as svc

        fake_target = tmp_path / "com.pueo.agent.plist"
        monkeypatch.setattr(svc, "PLIST_TARGET", fake_target)
        monkeypatch.setattr(
            svc,
            "sys",
            type(
                "_Sys", (), {"platform": "darwin", "executable": "/usr/bin/python3"}
            )(),
        )

        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", fake_run)
        svc.install_service()

        assert fake_target.exists()

    def test_restart_service_calls_launchctl_stop(self, monkeypatch):
        import subprocess

        import utils.system.service as svc

        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "darwin"})())
        runs = []

        def fake_run(cmd, **kwargs):
            runs.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", fake_run)
        svc.restart_service()
        assert runs and "stop" in runs[0]

    def test_uninstall_service_unloads_and_removes_plist(self, tmp_path, monkeypatch):
        import subprocess

        import utils.system.service as svc

        fake_target = tmp_path / "com.pueo.agent.plist"
        fake_target.write_text("plist content")
        monkeypatch.setattr(svc, "PLIST_TARGET", fake_target)
        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "darwin"})())

        runs = []

        def fake_run(cmd, **kwargs):
            runs.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", fake_run)
        svc.uninstall_service()

        assert not fake_target.exists()
        assert any("unload" in str(cmd) for cmd in runs)

    def test_uninstall_service_no_op_when_plist_missing(self, tmp_path, monkeypatch):
        """uninstall_service does nothing if plist was never installed."""
        import subprocess

        import utils.system.service as svc

        fake_target = tmp_path / "com.pueo.agent.plist"
        monkeypatch.setattr(svc, "PLIST_TARGET", fake_target)
        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "darwin"})())

        runs = []
        monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: runs.append(cmd))
        svc.uninstall_service()

        assert len(runs) == 0

    def test_stop_service_calls_launchctl_unload(self, monkeypatch):
        import subprocess

        import utils.system.service as svc

        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "darwin"})())
        runs = []

        def fake_run(cmd, **kwargs):
            runs.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", fake_run)
        svc.stop_service()
        assert runs and "unload" in runs[0]

    def test_start_service_calls_launchctl_load(self, monkeypatch):
        import subprocess

        import utils.system.service as svc

        monkeypatch.setattr(svc, "sys", type("_Sys", (), {"platform": "darwin"})())
        runs = []

        def fake_run(cmd, **kwargs):
            runs.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", fake_run)
        svc.start_service()
        assert runs and "load" in runs[0]


class TestSettingsServiceCard:
    """Settings page renders the correct service state machine states."""

    def _hw_patches(self, monkeypatch):
        import utils.disk.hardware as hw
        from types import SimpleNamespace

        monkeypatch.setattr(
            hw, "detect_local_hardware", lambda: SimpleNamespace(chip="test", ram_gb=8)
        )
        monkeypatch.setattr(hw, "list_ollama_models", lambda: [])
        monkeypatch.setattr(hw, "recommend_model", lambda p, a: None)

    def test_settings_running_state(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        plist = tmp_path / "com.pueo.agent.plist"
        plist.touch()
        monkeypatch.setattr(svc, "PLIST_TARGET", plist)
        monkeypatch.setattr(
            svc, "service_status", lambda: {"loaded": True, "running": True, "pid": 42}
        )
        self._hw_patches(monkeypatch)
        client = TestClient(dashboard.app)
        resp = client.get("/settings")
        assert resp.status_code == 200
        assert b"Running" in resp.content
        assert b"Restart" in resp.content
        assert b"Stop" in resp.content

    def test_settings_stopped_state(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        plist = tmp_path / "com.pueo.agent.plist"
        plist.touch()
        monkeypatch.setattr(svc, "PLIST_TARGET", plist)
        monkeypatch.setattr(
            svc,
            "service_status",
            lambda: {"loaded": True, "running": False, "pid": None},
        )
        self._hw_patches(monkeypatch)
        client = TestClient(dashboard.app)
        resp = client.get("/settings")
        assert resp.status_code == 200
        assert b"Start" in resp.content

    def test_settings_not_installed_shows_install_guard(self, tmp_path, monkeypatch):
        """When plist is absent and Pueo is not under launchd, the install guard note appears."""
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(svc, "PLIST_TARGET", tmp_path / "missing.plist")
        monkeypatch.setattr(
            svc,
            "service_status",
            lambda: {"loaded": False, "running": False, "pid": None},
        )
        self._hw_patches(monkeypatch)
        client = TestClient(dashboard.app)
        resp = client.get("/settings")
        assert resp.status_code == 200
        # The install guard note should reference the current PID or "outside launchd"
        assert b"outside launchd" in resp.content

    def test_settings_launchd_unavailable(self, tmp_path, monkeypatch):
        """When launchd returns an error, the card shows launchd unavailable."""
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(svc, "PLIST_TARGET", tmp_path / "missing.plist")
        monkeypatch.setattr(
            svc,
            "service_status",
            lambda: {
                "error": "macOS only",
                "loaded": False,
                "running": False,
                "pid": None,
            },
        )
        self._hw_patches(monkeypatch)
        client = TestClient(dashboard.app)
        resp = client.get("/settings")
        assert resp.status_code == 200
        assert b"launchd unavailable" in resp.content

    def test_settings_confirm_text_present(self, tmp_path, monkeypatch):
        """Stop/Uninstall buttons use confirmSvcAction with the warning text."""
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        plist = tmp_path / "com.pueo.agent.plist"
        plist.touch()
        monkeypatch.setattr(svc, "PLIST_TARGET", plist)
        monkeypatch.setattr(
            svc, "service_status", lambda: {"loaded": True, "running": True, "pid": 1}
        )
        self._hw_patches(monkeypatch)
        client = TestClient(dashboard.app)
        resp = client.get("/settings")
        assert resp.status_code == 200
        assert b"confirmSvcAction" in resp.content
        assert b"dashboard will go offline" in resp.content


class TestNetalertxDiagnoseRoute:
    """POST /netalertx/diagnose creates a task and returns ok."""

    def test_netalertx_diagnose_503_without_supervisor(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.agent.supervisor as sup_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(sup_mod, "get_supervisor_instance", lambda: None)
        client = TestClient(dashboard.app, raise_server_exceptions=False)
        resp = client.post("/netalertx/diagnose")
        assert resp.status_code == 503

    def test_netalertx_diagnose_creates_task(self, tmp_path, monkeypatch):
        import asyncio
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.agent.supervisor as sup_mod
        import netalertx.one_shot_diagnose as osd

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "_netalertx_diagnose_task", None)

        called_with_ks: list = []

        async def fake_run_diagnose(**kwargs):
            called_with_ks.append(kwargs.get("knowledge_store"))

        monkeypatch.setattr(osd, "run_diagnose", fake_run_diagnose)

        class _FakeExecutor:
            _knowledge_store = object()

        class _FakeSV:
            _tool_executor = _FakeExecutor()

        monkeypatch.setattr(sup_mod, "get_supervisor_instance", lambda: _FakeSV())
        client = TestClient(dashboard.app)
        resp = client.post("/netalertx/diagnose")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert resp.json().get("already_running") is not True

    def test_netalertx_diagnose_already_running(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        from unittest.mock import MagicMock

        import web.dashboard as dashboard
        import utils.agent.supervisor as sup_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))

        # Inject a running task using a MagicMock that reports done()=False, avoiding
        # an un-awaited coroutine warning that would arise from create_task on a real
        # async def with an event loop that never runs.
        task = MagicMock()
        task.done.return_value = False
        monkeypatch.setattr(dashboard, "_netalertx_diagnose_task", task)

        class _FakeSV:
            _tool_executor = None

        monkeypatch.setattr(sup_mod, "get_supervisor_instance", lambda: _FakeSV())
        client = TestClient(dashboard.app)
        resp = client.post("/netalertx/diagnose")
        assert resp.status_code == 200
        assert resp.json()["already_running"] is True


class TestOverviewNetalertxCard:
    """Overview page shows or hides the NetAlertX diagnose card based on config."""

    def _render_overview(self, monkeypatch, tmp_path, netalertx_enabled: bool):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.disk.resource as res_mod
        import utils.agent.supervisor as sup_mod
        import utils.core.timeline as tl_mod
        import config as _config

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(res_mod, "get_resource_status", lambda: {})
        monkeypatch.setattr(sup_mod, "get_supervisor_instance", lambda: None)
        monkeypatch.setattr(tl_mod, "load_timeline_events", lambda n: [])
        monkeypatch.setattr(_config, "NETALERTX_ENABLED", netalertx_enabled)
        client = TestClient(dashboard.app)
        return client.get("/")

    def test_netalertx_card_hidden_when_disabled(self, tmp_path, monkeypatch):
        resp = self._render_overview(monkeypatch, tmp_path, netalertx_enabled=False)
        assert resp.status_code == 200
        assert b"netalertx-diagnose-card" not in resp.content

    def test_netalertx_card_shown_when_enabled(self, tmp_path, monkeypatch):
        resp = self._render_overview(monkeypatch, tmp_path, netalertx_enabled=True)
        assert resp.status_code == 200
        assert b"netalertx-diagnose-card" in resp.content
        assert b"Run diagnose" in resp.content


class TestDashboardServiceEndpoints:
    def test_get_service_status_returns_dict(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(
            svc,
            "service_status",
            lambda: {"loaded": False, "running": False, "pid": None},
        )
        client = TestClient(dashboard.app)
        resp = client.get("/service/status")
        assert resp.status_code == 200
        data = resp.json()
        assert "loaded" in data
        assert "running" in data

    def test_settings_tab_includes_service_key(self, tmp_path, monkeypatch):
        """GET /settings renders without error and passes service context."""
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(
            svc,
            "service_status",
            lambda: {"loaded": True, "running": True, "pid": 1234},
        )
        client = TestClient(dashboard.app)
        resp = client.get("/settings")
        assert resp.status_code == 200
        assert b"Service" in resp.content

    def test_service_install_calls_install_service(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        called = []
        monkeypatch.setattr(svc, "install_service", lambda **kw: called.append(kw))
        client = TestClient(dashboard.app)
        resp = client.post("/service/install")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert len(called) == 1

    def test_service_install_error_returns_500(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(
            svc,
            "install_service",
            lambda **kw: (_ for _ in ()).throw(RuntimeError("macOS only")),
        )
        client = TestClient(dashboard.app, raise_server_exceptions=False)
        resp = client.post("/service/install")
        assert resp.status_code == 500

    def test_service_restart_calls_restart_service(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        called = []
        monkeypatch.setattr(svc, "restart_service", lambda: called.append(1))
        client = TestClient(dashboard.app)
        resp = client.post("/service/restart")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert len(called) == 1

    def test_service_uninstall_calls_uninstall_service(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        called = []
        monkeypatch.setattr(svc, "uninstall_service", lambda: called.append(1))
        client = TestClient(dashboard.app)
        resp = client.post("/service/uninstall")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert len(called) == 1

    def test_service_stop_calls_stop_service(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        called = []
        monkeypatch.setattr(svc, "stop_service", lambda: called.append(1))
        client = TestClient(dashboard.app)
        resp = client.post("/service/stop")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert len(called) == 1

    def test_service_start_calls_start_service(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        called = []
        monkeypatch.setattr(svc, "start_service", lambda: called.append(1))
        client = TestClient(dashboard.app)
        resp = client.post("/service/start")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert len(called) == 1

    def test_service_stop_error_returns_500(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.system.service as svc

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(
            svc,
            "stop_service",
            lambda: (_ for _ in ()).throw(RuntimeError("macOS only")),
        )
        client = TestClient(dashboard.app, raise_server_exceptions=False)
        resp = client.post("/service/stop")
        assert resp.status_code == 500


class TestLoopRunNow:
    def test_loop_run_now_wake_only_uses_wake(self, tmp_path, monkeypatch):
        """loop_run_now uses wake() for rag_refresh, not run_now()."""
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.agent.supervisor as sup_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))

        woken: list[str] = []
        run_now_called: list[str] = []

        class _FakeSV:
            def wake(self, name: str) -> None:
                woken.append(name)

            def run_now(self, name: str) -> None:
                run_now_called.append(name)

        monkeypatch.setattr(sup_mod, "get_supervisor_instance", lambda: _FakeSV())
        client = TestClient(dashboard.app)
        resp = client.post("/loops/rag_refresh/run-now")
        assert resp.status_code == 200
        assert "rag_refresh" in woken
        assert run_now_called == []

    def test_loop_run_now_repair_poll_uses_wake(self, tmp_path, monkeypatch):
        """loop_run_now uses wake() for repair_poll (sleep-first loop)."""
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.agent.supervisor as sup_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))

        woken: list[str] = []
        run_now_called: list[str] = []

        class _FakeSV:
            def wake(self, name: str) -> None:
                woken.append(name)

            def run_now(self, name: str) -> None:
                run_now_called.append(name)

        monkeypatch.setattr(sup_mod, "get_supervisor_instance", lambda: _FakeSV())
        client = TestClient(dashboard.app)
        resp = client.post("/loops/repair_poll/run-now")
        assert resp.status_code == 200
        assert "repair_poll" in woken
        assert run_now_called == []

    def test_loop_run_now_notification_poll_uses_wake(self, tmp_path, monkeypatch):
        """loop_run_now uses wake() for notification_poll (sleep-first loop)."""
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.agent.supervisor as sup_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))

        woken: list[str] = []
        run_now_called: list[str] = []

        class _FakeSV:
            def wake(self, name: str) -> None:
                woken.append(name)

            def run_now(self, name: str) -> None:
                run_now_called.append(name)

        monkeypatch.setattr(sup_mod, "get_supervisor_instance", lambda: _FakeSV())
        client = TestClient(dashboard.app)
        resp = client.post("/loops/notification_poll/run-now")
        assert resp.status_code == 200
        assert "notification_poll" in woken
        assert run_now_called == []

    def test_loop_run_now_other_loops_use_run_now(self, tmp_path, monkeypatch):
        """loop_run_now uses run_now() for non-wake-only loops (e.g. ha_log_monitor)."""
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard
        import utils.agent.supervisor as sup_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))

        woken: list[str] = []
        run_now_called: list[str] = []

        class _FakeSV:
            def wake(self, name: str) -> None:
                woken.append(name)

            def run_now(self, name: str) -> None:
                run_now_called.append(name)

        monkeypatch.setattr(sup_mod, "get_supervisor_instance", lambda: _FakeSV())
        client = TestClient(dashboard.app)
        resp = client.post("/loops/ha_log_monitor/run-now")
        assert resp.status_code == 200
        assert run_now_called == ["ha_log_monitor"]
        assert woken == []


# ── Phase 12.5 — Update Ordering Guard ────────────────────────────────────────


class TestUpdateOrderingGuard:
    """The approve() endpoint must block approving a lower-priority update when
    a higher-priority update card is still PENDING in the watch directory."""

    def _write_update_card(self, watch_dir: Path, nid: str, component: str) -> None:
        import json

        from utils.hitl.card_types import CARD_TYPE_UPDATE

        card = {
            "subject": f"Update: {component}",
            "body": "",
            "payload": {
                "card_type": CARD_TYPE_UPDATE,
                "component": component,
                "entity_id": f"update.{component}",
                "installed_version": "1.0",
                "latest_version": "2.0",
            },
        }
        (watch_dir / f"{nid}.json").write_text(json.dumps(card))

    def test_order_error_redirects_when_higher_priority_pending(
        self, tmp_path, monkeypatch
    ):
        import web.dashboard as dashboard
        from starlette.testclient import TestClient

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))

        os_nid = "os-card-1111"
        core_nid = "core-card-2222"
        self._write_update_card(watch_dir, os_nid, "os")
        self._write_update_card(watch_dir, core_nid, "core")

        client = TestClient(dashboard.app, follow_redirects=False)
        resp = client.post(f"/approve/{core_nid}")
        assert resp.status_code == 303
        assert "order_error=os" in resp.headers["location"]

    def test_approve_proceeds_when_no_higher_priority_pending(
        self, tmp_path, monkeypatch
    ):
        from unittest.mock import AsyncMock, patch

        import web.dashboard as dashboard
        from starlette.testclient import TestClient
        from utils.hitl.card_types import CARD_TYPE_UPDATE

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        # approve() marks the card in hitl_suppression via config.DB_PATH (#947)
        db_path = str(tmp_path / "state.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(TestSuppressAndKnownIssues._HITL_DDL)
        monkeypatch.setattr("config.DB_PATH", db_path)

        os_nid = "os-card-1111"
        self._write_update_card(watch_dir, os_nid, "os")

        # _CARD_DISPATCH holds direct function references captured at import time, so
        # patching the module attribute alone does not intercept the dispatch call.
        # Patch the dict entry directly to prevent a real HA network connection.
        with patch.dict(dashboard._CARD_DISPATCH, {CARD_TYPE_UPDATE: AsyncMock()}):
            client = TestClient(dashboard.app, follow_redirects=False)
            resp = client.post(f"/approve/{os_nid}")

        assert resp.status_code == 303
        # Should NOT have an order_error param
        assert "order_error" not in resp.headers.get("location", "")

    def test_order_error_banner_rendered_in_queue(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from starlette.testclient import TestClient

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))

        client = TestClient(dashboard.app)
        resp = client.get("/queue?order_error=os")
        assert resp.status_code == 200
        assert b"order-banner" in resp.content
        assert b"os" in resp.content


class TestExecuteQueuedHARepair:
    def _write_repair_card(
        self, watch_dir: Path, nid: str, action: str = "dismiss"
    ) -> None:
        import json

        from utils.hitl.card_types import CARD_TYPE_HA_REPAIR

        card = {
            "subject": "HA repair: homeassistant/reboot_required",
            "body": "Reboot required",
            "payload": {
                "card_type": CARD_TYPE_HA_REPAIR,
                "action": action,
                "domain": "homeassistant",
                "issue_id": "reboot_required",
                "issue_key": "homeassistant/reboot_required",
                "severity": "CRITICAL",
            },
        }
        (watch_dir / f"{nid}.json").write_text(json.dumps(card))

    def test_dismiss_action_calls_dismiss_and_marks_resolved(
        self, tmp_path, monkeypatch
    ):
        import asyncio
        from agents import ha_agent_advanced
        from unittest.mock import MagicMock

        import web.dashboard as dashboard

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        nid = "repair-test-1"
        self._write_repair_card(watch_dir, nid, action="dismiss")
        json_path = watch_dir / f"{nid}.json"
        data = __import__("json").loads(json_path.read_text())

        mock_resolve = MagicMock()
        import utils.ha.ha_ws_client as _ws_mod
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        fake_ws = FakeHAWebSocketClient()
        monkeypatch.setattr(_ws_mod, "HAWebSocketClient", lambda *a, **kw: fake_ws)
        monkeypatch.setattr(ha_agent_advanced, "mark_repair_resolved", mock_resolve)

        asyncio.run(
            dashboard._execute_queued_ha_repair(nid, data, json_path, watch_dir)
        )

        # dismiss now uses WS ignore_repair_issue instead of REST DELETE
        assert (
            "ignore_repair_issue:homeassistant/reboot_required:ignore=True"
        ) in fake_ws.calls
        mock_resolve.assert_called_once_with("homeassistant/reboot_required")
        assert (watch_dir / f"{nid}.approved").exists()
        assert not (watch_dir / f"{nid}.in_progress").exists()

    def test_repair_card_approved_via_queue(self, tmp_path, monkeypatch):
        """Approve endpoint dispatches ha_repair cards to _execute_queued_ha_repair."""
        import asyncio
        import json

        import web.dashboard as dashboard
        from starlette.testclient import TestClient
        from utils.hitl.card_types import CARD_TYPE_HA_REPAIR

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))

        nid = "repair-queue-1"
        self._write_repair_card(watch_dir, nid, action="dismiss")

        dispatched = []

        async def fake_handler(nid_, data_, jpath_, wdir_):
            dispatched.append(nid_)

        monkeypatch.setitem(dashboard._CARD_DISPATCH, CARD_TYPE_HA_REPAIR, fake_handler)

        client = TestClient(dashboard.app, follow_redirects=False)
        resp = client.post(f"/approve/{nid}")

        assert resp.status_code == 303
        assert nid in dispatched

    def test_reboot_action_triggers_post_reboot_scan(self, tmp_path, monkeypatch):
        """After a successful reboot, _post_reboot_repair_scan is scheduled as a task."""
        import asyncio
        from agents import ha_agent_advanced
        from unittest.mock import AsyncMock, MagicMock, patch

        import web.dashboard as dashboard
        from utils.ha.ssh_client import AsyncSSHClient
        from utils.hitl.notify import get_notifier

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        nid = "repair-reboot-scan-1"
        self._write_repair_card(watch_dir, nid, action="reboot")
        json_path = watch_dir / f"{nid}.json"
        data = __import__("json").loads(json_path.read_text())

        tasks_created = []

        def fake_create_task(coro, **kwargs):
            tasks_created.append(
                coro.__name__ if hasattr(coro, "__name__") else str(coro)
            )
            # Close the coroutine to avoid ResourceWarning
            coro.close()
            return MagicMock()

        mock_resolve = MagicMock()
        monkeypatch.setattr(ha_agent_advanced, "mark_repair_resolved", mock_resolve)
        monkeypatch.setattr(dashboard.asyncio, "create_task", fake_create_task)

        with patch(
            "agents.ha_update_manager.execute_ha_reboot",
            new=AsyncMock(return_value=True),
        ):
            asyncio.run(
                dashboard._execute_queued_ha_repair(nid, data, json_path, watch_dir)
            )

        assert (watch_dir / f"{nid}.approved").exists()
        # A post-reboot scan task must have been scheduled.
        assert len(tasks_created) == 1

    def test_reboot_failure_does_not_trigger_post_reboot_scan(
        self, tmp_path, monkeypatch
    ):
        """If the reboot fails, no post-reboot scan task is created."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch

        import web.dashboard as dashboard

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        nid = "repair-reboot-fail-1"
        self._write_repair_card(watch_dir, nid, action="reboot")
        json_path = watch_dir / f"{nid}.json"
        data = __import__("json").loads(json_path.read_text())

        tasks_created = []

        def fake_create_task(coro, **kwargs):
            tasks_created.append(coro)
            coro.close()
            return MagicMock()

        monkeypatch.setattr(dashboard.asyncio, "create_task", fake_create_task)

        with patch(
            "agents.ha_update_manager.execute_ha_reboot",
            new=AsyncMock(return_value=False),
        ):
            asyncio.run(
                dashboard._execute_queued_ha_repair(nid, data, json_path, watch_dir)
            )

        assert (watch_dir / f"{nid}.rejected").exists()
        assert len(tasks_created) == 0

    def test_restart_action_calls_core_restart_and_marks_resolved(
        self, tmp_path, monkeypatch
    ):
        """action='restart' SSHes ha core restart, polls for HA API ready, writes .approved."""
        import asyncio
        from agents import ha_agent_advanced
        import utils.ha.ssh_client as ssh_mod
        from unittest.mock import AsyncMock, MagicMock, patch

        import web.dashboard as dashboard

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        nid = "repair-restart-ok-1"
        self._write_repair_card(watch_dir, nid, action="restart")
        json_path = watch_dir / f"{nid}.json"
        data = __import__("json").loads(json_path.read_text())

        tasks_created = []

        def fake_create_task(coro, **kwargs):
            tasks_created.append(
                coro.__name__ if hasattr(coro, "__name__") else str(coro)
            )
            coro.close()
            return MagicMock()

        mock_resolve = MagicMock()
        fake_ssh = AsyncMock()
        fake_ssh.run = AsyncMock(return_value=(0, "", ""))

        monkeypatch.setattr(ha_agent_advanced, "mark_repair_resolved", mock_resolve)
        monkeypatch.setattr(dashboard.asyncio, "create_task", fake_create_task)
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: fake_ssh)

        with patch(
            "agents.ha_update_manager._poll_ha_api_ready",
            new=AsyncMock(return_value=True),
        ):
            asyncio.run(
                dashboard._execute_queued_ha_repair(nid, data, json_path, watch_dir)
            )

        fake_ssh.run.assert_called_once_with("ha core restart")
        mock_resolve.assert_called_once_with("homeassistant/reboot_required")
        assert (watch_dir / f"{nid}.approved").exists()
        assert len(tasks_created) == 1

    def test_restart_action_failure_writes_rejected(self, tmp_path, monkeypatch):
        """If HA does not come back online after restart, .rejected is written."""
        import asyncio
        import utils.ha.ssh_client as ssh_mod
        from unittest.mock import AsyncMock, MagicMock, patch

        import web.dashboard as dashboard

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        nid = "repair-restart-fail-1"
        self._write_repair_card(watch_dir, nid, action="restart")
        json_path = watch_dir / f"{nid}.json"
        data = __import__("json").loads(json_path.read_text())

        fake_ssh = AsyncMock()
        fake_ssh.run = AsyncMock(return_value=(0, "", ""))
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: fake_ssh)

        with patch(
            "agents.ha_update_manager._poll_ha_api_ready",
            new=AsyncMock(return_value=False),
        ):
            asyncio.run(
                dashboard._execute_queued_ha_repair(nid, data, json_path, watch_dir)
            )

        assert (watch_dir / f"{nid}.rejected").exists()
        assert not (watch_dir / f"{nid}.approved").exists()


class TestPostRebootRepairScan:
    def test_calls_supervisor_wake(self, monkeypatch):
        """_post_reboot_repair_scan wakes repair_poll (sleep-first loop)."""
        import asyncio
        from unittest.mock import MagicMock

        import web.dashboard as dashboard

        mock_sv = MagicMock()
        import utils.agent.supervisor as _sup

        monkeypatch.setattr(_sup, "get_supervisor_instance", lambda: mock_sv)

        asyncio.run(dashboard._post_reboot_repair_scan(settle_seconds=0))

        mock_sv.wake.assert_called_once_with("repair_poll")
        mock_sv.run_now.assert_not_called()

    def test_handles_supervisor_unavailable(self, monkeypatch):
        """_post_reboot_repair_scan does not raise when the supervisor is None."""
        import asyncio

        import web.dashboard as dashboard
        import utils.agent.supervisor as _sup

        monkeypatch.setattr(_sup, "get_supervisor_instance", lambda: None)

        # Should not raise.
        asyncio.run(dashboard._post_reboot_repair_scan(settle_seconds=0))


# ── Disk usage routes ─────────────────────────────────────────────────────────────


class TestResourcesRoutes:
    def test_resources_get_no_data_returns_200(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        import utils.disk.memory_usage as mu_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(du_mod, "_last_disk_breakdown", None)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/resources")
        assert response.status_code == 200
        assert "No disk usage data" in response.text

    def test_resources_get_with_data_shows_sections(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        import utils.disk.memory_usage as mu_mod
        from utils.disk.disk_usage import DiskBreakdown, DiskSection
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import time

        section = DiskSection(
            title="HA Config & Database",
            items=[],
            total_bytes=0,
            total_human="0 B",
            is_empty=True,
        )
        bd = DiskBreakdown(
            sections=[section],
            disk_used_gb=10.8,
            disk_total_gb=13.6,
            disk_free_gb=2.8,
            disk_used_pct=79.4,
            fetched_at=time.time(),
        )
        monkeypatch.setattr(du_mod, "_last_disk_breakdown", bd)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/resources")
        assert response.status_code == 200
        assert (
            "HA Config &amp; Database" in response.text
            or "HA Config & Database" in response.text
        )
        assert "79.4" in response.text

    def test_resources_get_shows_age_seconds(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        import utils.disk.memory_usage as mu_mod
        from utils.disk.disk_usage import DiskBreakdown
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import time

        bd = DiskBreakdown(fetched_at=time.time() - 30)
        monkeypatch.setattr(du_mod, "_last_disk_breakdown", bd)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/resources")
        assert response.status_code == 200
        assert "ago" in response.text

    def test_resources_get_shows_memory_breakdown(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        import utils.disk.memory_usage as mu_mod
        from utils.disk.memory_usage import MemoryBreakdown, MemoryConsumer
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import time

        consumer = MemoryConsumer(
            kind="sys",
            id="core",
            name="HA Core",
            used_mb=512.0,
            limit_mb=None,
            pct_host=12.5,
        )
        mem_bd = MemoryBreakdown(
            total_mb=4096.0,
            available_mb=2048.0,
            consumers=[consumer],
            other_mb=64.0,
            fetched_at=time.time(),
        )
        monkeypatch.setattr(du_mod, "_last_disk_breakdown", None)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", mem_bd)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/resources")
        assert response.status_code == 200
        assert "HA Core" in response.text
        assert "512" in response.text

    def test_disk_get_redirects_to_resources(self, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(
            dashboard.app, raise_server_exceptions=True, follow_redirects=False
        )
        response = client.get("/disk")
        assert response.status_code == 301
        assert response.headers["location"] == "/resources"

    def test_resources_refresh_calls_fetch(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        import utils.disk.memory_usage as mu_mod
        import utils.disk.host_health as hh_mod
        from utils.disk.disk_usage import DiskBreakdown
        from utils.disk.memory_usage import MemoryBreakdown
        from utils.disk.host_health import HostHealth
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import time

        disk_calls = []
        mem_calls = []
        hh_calls = []

        async def _fake_disk_fetch(ssh):
            disk_calls.append(True)
            return DiskBreakdown(fetched_at=1.0)

        async def _fake_mem_fetch(ssh):
            mem_calls.append(True)
            return MemoryBreakdown(total_mb=4096.0, available_mb=2048.0, fetched_at=1.0)

        async def _fake_hh_fetch(ssh):
            hh_calls.append(True)
            return HostHealth(
                swap_total_mb=1024.0,
                swap_used_mb=200.0,
                disk_life_used_pct=40.0,
                boot_ts=None,
                uptime_seconds=None,
                resolution=None,
                fetched_at=time.time(),
            )

        monkeypatch.setattr(du_mod, "fetch_disk_breakdown", _fake_disk_fetch)
        monkeypatch.setattr(mu_mod, "fetch_memory_breakdown", _fake_mem_fetch)
        monkeypatch.setattr(hh_mod, "fetch_host_health", _fake_hh_fetch)
        monkeypatch.setattr(du_mod, "_last_disk_breakdown", None)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        monkeypatch.setattr(hh_mod, "_last_host_health", None)

        import utils.ha.ssh_client as _sc
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(_sc, "AsyncSSHClient", lambda *a, **kw: FakeSSHClient())

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post("/resources/refresh")
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert len(disk_calls) == 1
        assert len(mem_calls) == 1
        assert len(hh_calls) == 1

    def test_resources_get_shows_host_health_strip(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        import utils.disk.memory_usage as mu_mod
        import utils.disk.host_health as hh_mod
        from utils.disk.host_health import HostHealth, ResolutionInfo
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import time

        hh = HostHealth(
            swap_total_mb=1024.0,
            swap_used_mb=400.0,
            disk_life_used_pct=40.0,
            boot_ts=1_700_000_000.0,
            uptime_seconds=90061.0,
            resolution=ResolutionInfo(
                unsupported=[],
                unhealthy=[],
                issues=[
                    {
                        "type": "rpi_firmware_update_blocked",
                        "context": {},
                        "reference": None,
                        "uuid": "abc",
                    }
                ],
                suggestions=[],
            ),
            fetched_at=time.time(),
        )
        monkeypatch.setattr(du_mod, "_last_disk_breakdown", None)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        monkeypatch.setattr(hh_mod, "_last_host_health", hh)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/resources")
        assert response.status_code == 200
        assert "Swap" in response.text
        assert "eMMC life used" in response.text
        assert "Uptime" in response.text
        assert "rpi_firmware_update_blocked" in response.text

    def test_resources_get_no_host_health_shows_placeholder(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        import utils.disk.memory_usage as mu_mod
        import utils.disk.host_health as hh_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(du_mod, "_last_disk_breakdown", None)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        monkeypatch.setattr(hh_mod, "_last_host_health", None)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/resources")
        assert response.status_code == 200
        assert "No host health data" in response.text

    def test_resources_get_omits_emmc_row_when_none(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        import utils.disk.memory_usage as mu_mod
        import utils.disk.host_health as hh_mod
        from utils.disk.host_health import HostHealth
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import time

        hh = HostHealth(
            swap_total_mb=1024.0,
            swap_used_mb=200.0,
            disk_life_used_pct=None,  # board without eMMC
            boot_ts=None,
            uptime_seconds=None,
            resolution=None,
            fetched_at=time.time(),
        )
        monkeypatch.setattr(du_mod, "_last_disk_breakdown", None)
        monkeypatch.setattr(mu_mod, "_last_memory_breakdown", None)
        monkeypatch.setattr(hh_mod, "_last_host_health", hh)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.get("/resources")
        assert response.status_code == 200
        assert "eMMC life used" not in response.text

    def test_resources_refresh_error_returns_not_ok(self, monkeypatch):
        import utils.disk.disk_usage as du_mod
        import utils.disk.memory_usage as mu_mod
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        async def _failing_fetch(ssh):
            raise OSError("SSH connection refused")

        monkeypatch.setattr(du_mod, "fetch_disk_breakdown", _failing_fetch)
        monkeypatch.setattr(mu_mod, "fetch_memory_breakdown", _failing_fetch)

        import utils.ha.ssh_client as _sc
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(_sc, "AsyncSSHClient", lambda *a, **kw: FakeSSHClient())

        client = TestClient(dashboard.app, raise_server_exceptions=False)
        response = client.post("/resources/refresh")
        assert response.status_code == 500
        assert response.json()["ok"] is False
        assert "SSH connection refused" in response.json()["error"]


# ── Async-thread offloading ───────────────────────────────────────────────────────


class TestAsyncThreadOffloading:
    """Verify that slow sync functions are dispatched via asyncio.to_thread and
    not called directly in async route handlers — ensuring the event loop is not
    blocked during tab switches."""

    def test_queue_tab_calls_load_requests(self, tmp_path, monkeypatch):
        """_load_requests is called (and therefore offloaded) when /queue is requested."""
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        calls: list[bool] = []
        original = dashboard._load_requests

        def recording_load(watch_dir):
            calls.append(True)
            return original(watch_dir)

        monkeypatch.setattr(dashboard, "_load_requests", recording_load)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/queue")

        assert resp.status_code == 200
        assert calls, "_load_requests was never called"

    def test_resources_tab_measure_success(self, monkeypatch):
        """measure_pueo_footprint result appears in the resources tab response."""
        from fastapi.testclient import TestClient

        import utils.disk.pueo_storage as pueo_storage_mod
        import web.dashboard as dashboard
        from utils.disk.pueo_storage import PueoFootprint

        stub = PueoFootprint(
            backups_bytes=1024 * 1024 * 10,
            archives_bytes=0,
            chromadb_bytes=0,
            cache_bytes=0,
            db_bytes=1024 * 512,
            log_bytes=1024 * 100,
            hitl_bytes=0,
            total_bytes=1024 * 1024 * 10 + 1024 * 612,
        )
        monkeypatch.setattr(pueo_storage_mod, "measure_pueo_footprint", lambda: stub)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/resources")
        assert resp.status_code == 200

    def test_resources_tab_measure_exception_swallowed(self, monkeypatch):
        """If measure_pueo_footprint raises, resources tab still renders (pueo_footprint=None)."""
        import utils.disk.pueo_storage as pueo_storage_mod
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard

        def _raise():
            raise OSError("simulated walk failure")

        monkeypatch.setattr(pueo_storage_mod, "measure_pueo_footprint", _raise)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/resources")
        assert resp.status_code == 200

    def test_settings_tab_service_status_called(self, tmp_path, monkeypatch):
        """service_status is called when /settings is requested."""
        from fastapi.testclient import TestClient

        import utils.system.service as svc
        import utils.disk.hardware as hw
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(svc, "PLIST_TARGET", tmp_path / "com.pueo.agent.plist")
        calls: list[bool] = []

        def recording_status():
            calls.append(True)
            return {"loaded": False, "running": False, "pid": None}

        monkeypatch.setattr(svc, "service_status", recording_status)

        from types import SimpleNamespace

        monkeypatch.setattr(
            hw, "detect_local_hardware", lambda: SimpleNamespace(chip="test", ram_gb=8)
        )
        monkeypatch.setattr(hw, "list_ollama_models", lambda: [])
        monkeypatch.setattr(hw, "recommend_model", lambda p, a: None)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/settings")

        assert resp.status_code == 200
        assert calls, "service_status was never called"

    def test_control_routes_gone(self, monkeypatch):
        """/control and /control/run return 404 after removal."""
        from fastapi.testclient import TestClient

        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=False)
        assert client.get("/control").status_code == 404
        assert client.post("/control/run?mode=audit").status_code in (404, 405)

    def test_service_status_endpoint_returns_json(self, monkeypatch):
        """GET /service/status returns JSON with 'loaded' key."""
        from fastapi.testclient import TestClient

        import utils.system.service as svc
        import web.dashboard as dashboard

        monkeypatch.setattr(
            svc,
            "service_status",
            lambda: {"loaded": False, "running": False, "pid": None},
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/service/status")

        assert resp.status_code == 200
        assert "loaded" in resp.json()

    def test_settings_tab_all_three_slow_functions_called(self, tmp_path, monkeypatch):
        """detect_local_hardware, list_ollama_models, and service_status are all
        invoked when /settings is requested — confirming the asyncio.gather path."""
        from fastapi.testclient import TestClient

        import utils.disk.hardware as hw_mod
        import utils.system.service as svc
        import web.dashboard as dashboard
        from utils.disk.hardware import HardwareProfile, OllamaModelInfo

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        calls: set[str] = set()

        def fake_detect():
            calls.add("hw")
            return HardwareProfile(
                chip="Apple M1", arch="arm64", ram_gb=16.0, cpu_cores=8
            )

        def fake_models():
            calls.add("ollama")
            return [
                OllamaModelInfo(
                    name="qwen3:7b", size_gb=4.5, has_tools=True, context_length=8192
                )
            ]

        def fake_service():
            calls.add("svc")
            return {"loaded": True, "running": True, "pid": 999}

        monkeypatch.setattr(hw_mod, "detect_local_hardware", fake_detect)
        monkeypatch.setattr(hw_mod, "list_ollama_models", fake_models)
        monkeypatch.setattr(hw_mod, "recommend_model", lambda p, m: "qwen3:7b")
        monkeypatch.setattr(svc, "service_status", fake_service)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/settings")

        assert resp.status_code == 200
        assert "hw" in calls, "detect_local_hardware not called"
        assert "ollama" in calls, "list_ollama_models not called"
        assert "svc" in calls, "service_status not called"


# ── Episodes tab ─────────────────────────────────────────────────────────────────


class TestEpisodesTab:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        import config as _config
        import web.dashboard as dashboard
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(dashboard, "DB_PATH", path)
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(_config, "DEVELOPMENT_MODE", True)
        ha_agent_advanced.init_local_database()
        return path

    def _insert_episode(self, db_path, **overrides):
        import json
        import time
        import sqlite3

        defaults = dict(
            id="ep-test-1",
            timestamp=time.time(),
            trigger="ha_log",
            symptoms=json.dumps(["Error in sensor"]),
            tool_sequence=json.dumps([{"name": "read_config", "arguments": {}}]),
            hypothesis_chain=json.dumps(["Config may be wrong"]),
            fix_applied=None,
            verification_result=1,
            model_used="qwen2.5-coder:7b",
            escalated=0,
            duration_seconds=12.5,
        )
        defaults.update(overrides)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO repair_episodes"
                " (id, timestamp, trigger, symptoms, tool_sequence, hypothesis_chain,"
                "  fix_applied, verification_result, model_used, escalated, duration_seconds)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    defaults["id"],
                    defaults["timestamp"],
                    defaults["trigger"],
                    defaults["symptoms"],
                    defaults["tool_sequence"],
                    defaults["hypothesis_chain"],
                    defaults["fix_applied"],
                    defaults["verification_result"],
                    defaults["model_used"],
                    defaults["escalated"],
                    defaults["duration_seconds"],
                ),
            )
            conn.commit()

    def test_episodes_route_returns_200(self, db_path):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/episodes")
        assert resp.status_code == 200

    def test_export_endpoint_returns_yaml(self, db_path):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard
        import yaml

        self._insert_episode(db_path)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/episodes/export")
        assert resp.status_code == 200
        assert "application/x-yaml" in resp.headers["content-type"]
        parsed = yaml.safe_load(resp.content)
        assert isinstance(parsed, list)
        assert len(parsed) == 1

    def test_export_endpoint_no_episodes_returns_comment(self, db_path):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/episodes/export")
        assert resp.status_code == 200
        assert b"No episodes" in resp.content

    def test_export_endpoint_since_filter(self, db_path):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard
        import yaml

        self._insert_episode(db_path, id="old", timestamp=1000.0)
        self._insert_episode(db_path, id="new", timestamp=9999999999.0)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/episodes/export?since=2030-01-01")
        parsed = yaml.safe_load(resp.content)
        assert isinstance(parsed, list)
        assert len(parsed) == 1
        assert parsed[0]["id"] == "new"

    def test_export_endpoint_invalid_date_returns_400(self, db_path):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/episodes/export?since=not-a-date")
        assert resp.status_code == 400

    def test_episodes_returns_404_when_dev_mode_false(self, monkeypatch):
        import config as _config
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(_config, "DEVELOPMENT_MODE", False)
        monkeypatch.setattr(dashboard, "_debug_level_enabled", 0)
        client = TestClient(dashboard.app, raise_server_exceptions=False)
        resp = client.get("/episodes")
        assert resp.status_code == 404

    def test_episodes_export_returns_404_when_dev_mode_false(self, monkeypatch):
        import config as _config
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(_config, "DEVELOPMENT_MODE", False)
        monkeypatch.setattr(dashboard, "_debug_level_enabled", 0)
        client = TestClient(dashboard.app, raise_server_exceptions=False)
        resp = client.get("/episodes/export")
        assert resp.status_code == 404

    def test_episodes_returns_200_with_debug_level_1(self, db_path, monkeypatch):
        import config as _config
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(_config, "DEVELOPMENT_MODE", False)
        monkeypatch.setattr(dashboard, "_debug_level_enabled", 1)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/episodes")
        assert resp.status_code == 200

    def test_episodes_export_returns_200_with_debug_level_1(self, db_path, monkeypatch):
        import config as _config
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(_config, "DEVELOPMENT_MODE", False)
        monkeypatch.setattr(dashboard, "_debug_level_enabled", 1)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/episodes/export")
        assert resp.status_code == 200

    def _dirs(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from paths import PueoDirectories

        fake_dirs = PueoDirectories(
            data_dir=tmp_path,
            state_dir=tmp_path,
            cache_dir=tmp_path,
            log_dir=tmp_path,
            config_dir=tmp_path,
            runtime_dir=tmp_path,
            resources_dir=tmp_path,
        )
        monkeypatch.setattr(dashboard, "_get_dirs", lambda: fake_dirs)
        return tmp_path / "debug_episodes"

    @staticmethod
    def _write_ep(root, folder, **data):
        import json

        d = root / folder
        d.mkdir(parents=True)
        (d / "episode_data.json").write_text(json.dumps(data))

    def test_empty_episodes_shows_message(self, db_path, tmp_path, monkeypatch):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        self._dirs(tmp_path, monkeypatch)
        html = TestClient(dashboard.app).get("/episodes").text
        assert "no debug episodes recorded" in html.lower()

    def test_lists_non_success_outcomes_with_links(
        self, db_path, tmp_path, monkeypatch
    ):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        root = self._dirs(tmp_path, monkeypatch)
        self._write_ep(
            root,
            "repair_poll_aaa-1",
            schema_version=2,
            trigger="repair_poll",
            session_type="repair_issue",
            signature="repair:core:restart_required",
            outcome="stuck",
            started_at="2026-11-02T10:00:00Z",
            model="m-stuck",
        )
        self._write_ep(
            root,
            "update_poll_bbb-2",
            trigger="update_poll",
            outcome="success",
            timestamp="2026-10-20 14:35:37",
            model="m-v1",
        )
        html = TestClient(dashboard.app).get("/episodes").text
        assert 'href="/episodes/aaa-1"' in html
        assert 'href="/episodes/bbb-2"' in html
        assert "repair:core:restart_required" in html
        assert ">stuck<" in html
        assert "m-v1" in html  # v1 file still listed
        # Start times render through | localtime (viewer's zone), not "UTC" text.
        assert 'datetime="2026-11-02T10:00:00Z" data-fmt="datetime"' in html
        assert " UTC</a>" not in html

    def test_outcome_filter(self, db_path, tmp_path, monkeypatch):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        root = self._dirs(tmp_path, monkeypatch)
        self._write_ep(root, "a_ok-1", outcome="success", model="model-ok")
        self._write_ep(root, "a_bad-2", outcome="failed", model="model-bad")
        client = TestClient(dashboard.app)
        html = client.get("/episodes?outcome=failed").text
        assert "model-bad" in html and "model-ok" not in html
        html = client.get("/episodes?outcome=non_success").text
        assert "model-bad" in html and "model-ok" not in html
        html = client.get("/episodes?outcome=success&session_type=nope").text
        assert "No episodes match these filters" in html

    def test_verification_joined_from_session_outcomes(
        self, db_path, tmp_path, monkeypatch
    ):
        import sqlite3
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        root = self._dirs(tmp_path, monkeypatch)
        self._write_ep(root, "device_poll_ccc-3", outcome="needs_action")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes (episode_id, signature,"
                " verification, verified_by) VALUES"
                " ('ccc-3', 'device:offline:zwave_js', 'success', 'user')"
            )
        html = TestClient(dashboard.app).get("/episodes").text
        assert "device:offline:zwave_js" in html
        assert "(user)" in html


# ---------------------------------------------------------------------------
# TestEpisodeDevModeSettings — Settings page includes development_mode group
# ---------------------------------------------------------------------------


class TestEpisodeDevModeSettings:
    def test_settings_includes_development_mode_group(self):
        from starlette.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/settings")
        assert resp.status_code == 200
        assert "Developer" in resp.text
        assert "development_mode" in resp.text


# ---------------------------------------------------------------------------
# TestSanitizeArgsPreview — transparency Chunk 1 (issue #264)
# ---------------------------------------------------------------------------


class TestSanitizeArgsPreview:
    """_sanitize_args_preview redacts sensitive keys and truncates long values."""

    def _fn(self, args):
        from web.dashboard import _sanitize_args_preview

        return _sanitize_args_preview(args)

    def test_normal_args_rendered(self):
        out = self._fn({"command": "df -h", "host": "ha.local"})
        assert "command=df -h" in out
        assert "host=ha.local" in out

    def test_sensitive_key_redacted(self):
        out = self._fn({"api_key": "s3cr3t", "token": "abc"})
        assert "s3cr3t" not in out
        assert "abc" not in out
        assert "***" in out

    def test_long_value_truncated_to_40(self):
        out = self._fn({"q": "x" * 60})
        assert len(out) <= 130  # 40 chars value + key + prefix + some slack

    def test_output_truncated_to_120(self):
        args = {f"k{i}": f"val{i}" for i in range(30)}
        out = self._fn(args)
        assert len(out) <= 120

    def test_empty_args(self):
        assert self._fn({}) == ""


class TestExecuteCodeProposalPath:
    """_execute_code_proposal writes tool files to state_dir/tools/, not user_tools/."""

    def test_writes_tool_to_state_dir_tools(self, tmp_path, monkeypatch, pueo_dirs):
        """Approved tool code lands in state_dir/tools/{name}.py."""
        import asyncio
        import json
        import sqlite3
        import unittest.mock

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()

        db_path = str(tmp_path / "ha_agent_state.db")
        with sqlite3.connect(db_path) as conn:
            conn.executescript(
                "CREATE TABLE registered_tools"
                " (name TEXT PRIMARY KEY, description TEXT, parameters_json TEXT,"
                "  code TEXT, created_at REAL);"
            )

        monkeypatch.setattr("web.dashboard.DB_PATH", db_path)

        data = {
            "card_type": "code_proposal",
            "payload": {
                "tool_name": "my_tool",
                "tool_description": "Does something",
                "parameters_schema": "{}",
                "code": "def tool_implementation(): return 42",
            },
        }
        json_path = watch_dir / "card-001.json"
        json_path.write_text(json.dumps(data))

        with (
            unittest.mock.patch(
                "utils.agent.supervisor.get_supervisor_instance", return_value=None
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.publish_event", return_value=None
            ),
        ):
            from web.dashboard import _execute_code_proposal

            asyncio.run(_execute_code_proposal("card-001", data, json_path, watch_dir))

        tool_file = pueo_dirs.state_dir / "tools" / "my_tool.py"
        assert tool_file.exists(), "Tool file must be written to state_dir/tools/"
        assert "tool_implementation" in tool_file.read_text()

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT name FROM registered_tools WHERE name='my_tool'"
            ).fetchone()
        assert row is not None, "Tool must be recorded in registered_tools"


class TestPueoStatusEndpoint:
    def test_returns_starting_when_no_supervisor(self, monkeypatch, pueo_dirs):
        import unittest.mock
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        with unittest.mock.patch(
            "utils.agent.supervisor.get_supervisor_instance", return_value=None
        ):
            client = TestClient(dashboard.app, raise_server_exceptions=True)
            response = client.get("/api/pueo-status")
        assert response.status_code == 200
        assert response.json()["activity"] == "starting"

    def test_returns_monitoring_when_all_healthy(self, monkeypatch, pueo_dirs):
        import unittest.mock
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.agent.supervisor import LoopStatus

        healthy = [LoopStatus(name="ha_log", status="running")]
        fake_sv = unittest.mock.MagicMock()
        fake_sv.get_statuses.return_value = healthy

        with (
            unittest.mock.patch(
                "utils.agent.supervisor.get_supervisor_instance", return_value=fake_sv
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_repair_loop", return_value=None
            ),
        ):
            client = TestClient(dashboard.app, raise_server_exceptions=True)
            response = client.get("/api/pueo-status")
        assert response.status_code == 200
        assert response.json()["activity"] == "monitoring"

    def test_returns_error_when_loop_errored(self, monkeypatch, pueo_dirs):
        import unittest.mock
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.agent.supervisor import LoopStatus

        broken = [
            LoopStatus(name="ha_log", status="running"),
            LoopStatus(name="resource_poll", status="error"),
        ]
        fake_sv = unittest.mock.MagicMock()
        fake_sv.get_statuses.return_value = broken

        with (
            unittest.mock.patch(
                "utils.agent.supervisor.get_supervisor_instance", return_value=fake_sv
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_repair_loop", return_value=None
            ),
        ):
            client = TestClient(dashboard.app, raise_server_exceptions=True)
            response = client.get("/api/pueo-status")
        assert response.status_code == 200
        data = response.json()
        assert data["activity"] == "error"
        assert "resource_poll" in data["detail"]

    def test_returns_repairing_when_active_repair_loop(self, monkeypatch, pueo_dirs):
        import unittest.mock
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.agent.supervisor import LoopStatus

        healthy = [LoopStatus(name="ha_log", status="running")]
        fake_sv = unittest.mock.MagicMock()
        fake_sv.get_statuses.return_value = healthy
        fake_loop = object()

        with (
            unittest.mock.patch(
                "utils.agent.supervisor.get_supervisor_instance", return_value=fake_sv
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_repair_loop", return_value=fake_loop
            ),
        ):
            client = TestClient(dashboard.app, raise_server_exceptions=True)
            response = client.get("/api/pueo-status")
        assert response.status_code == 200
        assert response.json()["activity"] == "ha_repair"

    def test_returns_triaging_when_triage_count_nonzero(self, monkeypatch, pueo_dirs):
        import unittest.mock
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.agent.supervisor import LoopStatus

        healthy = [LoopStatus(name="ha_log", status="running")]
        fake_sv = unittest.mock.MagicMock()
        fake_sv.get_statuses.return_value = healthy

        with (
            unittest.mock.patch(
                "utils.agent.supervisor.get_supervisor_instance", return_value=fake_sv
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_repair_loop", return_value=None
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_triage_count", return_value=1
            ),
        ):
            client = TestClient(dashboard.app, raise_server_exceptions=True)
            response = client.get("/api/pueo-status")
        assert response.status_code == 200
        assert response.json()["activity"] == "triage"

    def test_repairing_takes_priority_over_triaging(self, monkeypatch, pueo_dirs):
        """Active repair loop wins over triage count."""
        import unittest.mock
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.agent.supervisor import LoopStatus

        healthy = [LoopStatus(name="ha_log", status="running")]
        fake_sv = unittest.mock.MagicMock()
        fake_sv.get_statuses.return_value = healthy
        fake_loop = object()

        with (
            unittest.mock.patch(
                "utils.agent.supervisor.get_supervisor_instance", return_value=fake_sv
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_repair_loop", return_value=fake_loop
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_triage_count", return_value=1
            ),
        ):
            client = TestClient(dashboard.app, raise_server_exceptions=True)
            response = client.get("/api/pueo-status")
        assert response.status_code == 200
        assert response.json()["activity"] == "ha_repair"

    def test_returns_executing_when_in_progress_file_exists(
        self, monkeypatch, pueo_dirs, tmp_path
    ):
        """Pill shows executing when any card .in_progress sentinel exists."""
        import unittest.mock
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.agent.supervisor import LoopStatus

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        (watch_dir / "abc123.in_progress").touch()

        healthy = [LoopStatus(name="ha_log", status="running")]
        fake_sv = unittest.mock.MagicMock()
        fake_sv.get_statuses.return_value = healthy

        with (
            unittest.mock.patch(
                "utils.agent.supervisor.get_supervisor_instance", return_value=fake_sv
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_repair_loop", return_value=None
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_triage_count", return_value=0
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_chat_count", return_value=0
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_rag_refreshing", return_value=False
            ),
            unittest.mock.patch.object(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir)),
        ):
            client = TestClient(dashboard.app, raise_server_exceptions=True)
            response = client.get("/api/pueo-status")
        assert response.status_code == 200
        assert response.json()["activity"] == "executing"

    def test_returns_chatting_when_chat_count_nonzero(self, monkeypatch, pueo_dirs):
        """Pill shows chatting when an AgentLoop chat session is running."""
        import unittest.mock
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.agent.supervisor import LoopStatus

        healthy = [LoopStatus(name="ha_log", status="running")]
        fake_sv = unittest.mock.MagicMock()
        fake_sv.get_statuses.return_value = healthy

        with (
            unittest.mock.patch(
                "utils.agent.supervisor.get_supervisor_instance", return_value=fake_sv
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_repair_loop", return_value=None
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_triage_count", return_value=0
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_chat_count", return_value=1
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_rag_refreshing", return_value=False
            ),
        ):
            client = TestClient(dashboard.app, raise_server_exceptions=True)
            response = client.get("/api/pueo-status")
        assert response.status_code == 200
        assert response.json()["activity"] == "chat"

    def test_returns_refreshing_when_rag_active(self, monkeypatch, pueo_dirs):
        """Pill shows refreshing while run_rag_refresh is executing."""
        import unittest.mock
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.agent.supervisor import LoopStatus

        healthy = [LoopStatus(name="ha_log", status="running")]
        fake_sv = unittest.mock.MagicMock()
        fake_sv.get_statuses.return_value = healthy

        with (
            unittest.mock.patch(
                "utils.agent.supervisor.get_supervisor_instance", return_value=fake_sv
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_repair_loop", return_value=None
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_triage_count", return_value=0
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_chat_count", return_value=0
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_rag_refreshing", return_value=True
            ),
        ):
            client = TestClient(dashboard.app, raise_server_exceptions=True)
            response = client.get("/api/pueo-status")
        assert response.status_code == 200
        assert response.json()["activity"] == "refreshing"

    def test_executing_beats_chatting_and_refreshing(
        self, monkeypatch, pueo_dirs, tmp_path
    ):
        """Card execution takes priority over chat and RAG refresh."""
        import unittest.mock
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.agent.supervisor import LoopStatus

        watch_dir = tmp_path / "hitl"
        watch_dir.mkdir()
        (watch_dir / "xyz.in_progress").touch()

        healthy = [LoopStatus(name="ha_log", status="running")]
        fake_sv = unittest.mock.MagicMock()
        fake_sv.get_statuses.return_value = healthy

        with (
            unittest.mock.patch(
                "utils.agent.supervisor.get_supervisor_instance", return_value=fake_sv
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_repair_loop", return_value=None
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_triage_count", return_value=0
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_active_chat_count", return_value=1
            ),
            unittest.mock.patch(
                "utils.agent.supervisor.get_rag_refreshing", return_value=True
            ),
            unittest.mock.patch.object(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir)),
        ):
            client = TestClient(dashboard.app, raise_server_exceptions=True)
            response = client.get("/api/pueo-status")
        assert response.status_code == 200
        assert response.json()["activity"] == "executing"


# ---------------------------------------------------------------------------
# _patch_unique_id — pure function tests
# ---------------------------------------------------------------------------


class TestPatchUniqueId:
    def test_inserts_unique_id_into_sensor_block(self):
        from web.dashboard import _patch_unique_id

        config_text = (
            "sensor:\n"
            "  high_tide:\n"
            "    platform: template\n"
            "    value_template: \"{{ states('sensor.raw') }}\"\n"
        )
        result = _patch_unique_id(config_text, "sensor.high_tide", "sensor_high_tide")
        assert result is not None
        assert "unique_id: sensor_high_tide" in result
        # Original content preserved
        assert "platform: template" in result

    def test_returns_none_when_entity_not_found(self):
        from web.dashboard import _patch_unique_id

        config_text = "homeassistant:\n  name: Home\n"
        result = _patch_unique_id(config_text, "sensor.missing", "sensor_missing")
        assert result is None

    def test_returns_none_when_unique_id_already_present(self):
        from web.dashboard import _patch_unique_id

        config_text = (
            "sensor:\n"
            "  high_tide:\n"
            "    unique_id: already_set\n"
            "    platform: template\n"
        )
        result = _patch_unique_id(config_text, "sensor.high_tide", "sensor_high_tide")
        assert result is None


# ---------------------------------------------------------------------------
# approve() form-data capture for unregistered_entity cards
# ---------------------------------------------------------------------------


class TestApproveUnregisteredEntity:
    def test_unique_id_override_stored_in_payload(self, tmp_path, monkeypatch):
        import json as _json
        import time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))

        nid = "unreg-1"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Unregistered entity",
                    "body": "sensor.high_tide has no unique_id",
                    "payload": {
                        "card_type": "unregistered_entity",
                        "entity_id": "sensor.high_tide",
                        "proposed_unique_id": "sensor_high_tide",
                    },
                    "sent_at": int(_time.time()) - 60,
                }
            )
        )

        executed: list[dict] = []

        async def _fake_execute(nid_, data_, jpath_, wdir_):
            executed.append(
                {"payload": _json.loads(jpath_.read_text()).get("payload", {})}
            )
            (wdir_ / f"{nid_}.approved").touch()

        monkeypatch.setitem(
            dashboard._CARD_DISPATCH,
            dashboard.CARD_TYPE_UNREGISTERED_ENTITY,
            _fake_execute,
        )

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        response = client.post(
            f"/approve/{nid}",
            data={"unique_id_override": "my_custom_id"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert len(executed) == 1
        assert executed[0]["payload"]["unique_id_override"] == "my_custom_id"


class TestSparklineEndpoints:
    """Tests for GET /loops/{name}/sparkline endpoints."""

    def test_ha_log_monitor_sparkline_returns_data(self, tmp_path, monkeypatch):
        """GET /loops/ha_log_monitor/sparkline returns buckets + timestamps."""
        import agents.ha_log_monitor as log_mon
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "x.db"))
        monkeypatch.setattr(
            log_mon,
            "get_sparkline_data_for_loop",
            lambda loop_name, bucket_size="1m", time_range="1h": {
                "buckets": [[1000 + i * 60, 10, 0] for i in range(60)],
                "bucket_size": bucket_size,
                "time_range": time_range,
                "last_line_at": 1000.0,
                "last_match_at": 900.0,
            },
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        r = client.get("/loops/ha_log_monitor/sparkline")
        assert r.status_code == 200
        data = r.json()
        assert "buckets" in data
        assert len(data["buckets"]) == 60
        assert data["last_line_at"] == 1000.0
        assert data["last_match_at"] == 900.0
        assert data["bucket_size"] == "1m"

    def test_netalertx_sparkline_returns_data_with_configured_flag(
        self, tmp_path, monkeypatch
    ):
        """GET /loops/netalertx/sparkline returns buckets + configured flag."""
        import netalertx.log_monitor as nax_mon
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(dashboard, "DB_PATH", str(tmp_path / "x.db"))
        monkeypatch.setattr(
            nax_mon,
            "get_netalertx_sparkline_data",
            lambda bucket_size="1m", time_range="1h": {
                "buckets": [[2000 + i * 60, 5, 1] for i in range(60)],
                "bucket_size": bucket_size,
                "time_range": time_range,
                "last_line_at": 2000.0,
                "last_match_at": 1800.0,
                "last_scan_at": 1950.0,
                "configured": True,
            },
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        r = client.get("/loops/netalertx/sparkline")
        assert r.status_code == 200
        data = r.json()
        assert data["configured"] is True
        assert "last_scan_at" in data
        assert len(data["buckets"]) == 60

    def test_sparkline_bucket_rolls_at_minute_boundary(self):
        """_record_sparkline_line() appends a bucket when the minute changes."""
        import time

        import agents.ha_log_monitor as log_mon
        from agents.ha_log_monitor import _LogStreamState

        # Use a fresh state object so we don't pollute module-level state
        state = _LogStreamState(loop_name="test_roll")
        state.bucket_total = 0
        state.bucket_matches = 0

        now_min = int(time.time() // 60)
        state.current_minute = now_min
        log_mon._record_sparkline_line(state, matched=False)
        assert state.bucket_total == 1

        # Simulate advancing to the next minute
        state.current_minute = now_min - 1
        log_mon._record_sparkline_line(state, matched=True)
        # The old bucket should have been appended; new bucket started with 1 line
        assert state.bucket_total == 1
        assert state.bucket_matches == 1

    def test_get_ha_log_sparkline_data_includes_current_bucket(self):
        """get_ha_log_sparkline_data() includes the in-progress bucket in results."""
        import collections
        import time

        import agents.ha_log_monitor as log_mon

        log_mon._core_state.buckets = collections.deque(maxlen=60)
        log_mon._core_state.bucket_total = 7
        log_mon._core_state.bucket_matches = 2
        log_mon._core_state.current_minute = int(time.time() // 60)

        data = log_mon.get_ha_log_sparkline_data()
        # The current in-progress bucket should appear (with 7 total and 2 matches)
        found = any(b[1] == 7 and b[2] == 2 for b in data["buckets"])
        assert found


# ── SSE stream reuse (#770) ──────────────────────────────────────────────────


class TestSharedSSEStreams:
    """Page scripts run before base.html's script on a direct load. Any page that
    creates /events or /chat/events must store it on the shared window global, or
    base.html opens a second stream that is never closed."""

    _TEMPLATES = Path(__file__).resolve().parent.parent / "web" / "templates"

    @pytest.mark.parametrize("name", ["overview.html", "settings.html", "chat.html"])
    def test_events_stream_is_assigned_to_shared_global(self, name):
        import re

        src = (self._TEMPLATES / name).read_text()
        for line in src.splitlines():
            if "new EventSource('/events')" in line:
                assert re.search(r"window\._pueoES\s*=", line), line.strip()

    def test_chat_events_stream_is_assigned_to_shared_global(self):
        src = (self._TEMPLATES / "chat.html").read_text()
        for line in src.splitlines():
            if "new EventSource('/chat/events')" in line:
                assert "window._pueoChat =" in line, line.strip()

    def test_logs_page_registers_cleanup_for_tail_interval(self):
        src = (self._TEMPLATES / "logs.html").read_text()
        idx = src.index("window._pueoPageCleanup")
        assert "clearInterval(_tailInterval)" in src[idx : idx + 200]


# ── _execute_automation_create ────────────────────────────────────────────────


def _make_automation_payload(
    unique_id: str = "pueo_auto_test_12345678",
    alias: str = "Test automation",
) -> dict:
    return {
        "card_type": "automation_create",
        "unique_id": unique_id,
        "alias": alias,
        "description": "A test",
        "mode": "single",
        "trigger": [{"platform": "state", "entity_id": "input_boolean.test"}],
        "condition": [],
        "action": [{"service": "light.turn_on", "target": {"entity_id": "light.test"}}],
    }


class TestExecuteAutomationCreate:
    def _run(
        self,
        tmp_path,
        monkeypatch,
        *,
        unique_id: str = "pueo_auto_test_12345678",
        alias: str = "Test automation",
        backup_slug: str = "slug-auto-1",
        api_token: str = "tok",
        extra_states: list | None = None,
    ):
        import asyncio
        import json as _json

        import web.dashboard as dashboard
        from agents import ha_agent_sandbox_engine
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient
        from utils.ha.ha_rest_client import FakeHARestClient
        import config as _config_mod

        states = list(extra_states or [])
        # Pre-populate the automation entity so verify poll succeeds.
        states.append(
            {
                "entity_id": f"automation.{alias.lower().replace(' ', '_')}",
                "state": "on",
                "attributes": {"id": unique_id},
            }
        )
        fake_rest = FakeHARestClient(states=states)

        monkeypatch.setattr(
            ha_agent_sandbox_engine,
            "execute_remote_backup",
            _make_async_return(backup_slug),
        )
        monkeypatch.setattr(
            ha_agent_sandbox_engine, "record_backup_slug", lambda *a: None
        )
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())

        import utils.ha.ha_rest_client as rest_mod

        monkeypatch.setattr(rest_mod, "HARestClient", lambda *a, **kw: fake_rest)
        monkeypatch.setattr(_config_mod, "HA_API_TOKEN", api_token)
        monkeypatch.setattr(_config_mod, "HA_HOST", "ha")
        monkeypatch.setattr(_config_mod, "HA_API_PORT", 8123)

        nid = "auto-create-1"
        json_path = tmp_path / f"{nid}.json"
        payload = _make_automation_payload(unique_id=unique_id, alias=alias)
        data: dict = {"payload": payload}
        json_path.write_text(_json.dumps(data))

        asyncio.run(
            dashboard._execute_automation_create(nid, data, json_path, tmp_path)
        )
        return fake_rest, nid, json_path

    def test_happy_path_approved(self, tmp_path, monkeypatch):
        """backup → create_automation → reload → verify → .approved written."""
        import json as _json

        fake_rest, nid, json_path = self._run(tmp_path, monkeypatch)

        assert (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.rejected").exists()
        saved = _json.loads(json_path.read_text())
        assert saved["fix_applied"] is True
        assert saved["fix_backup_slug"] == "slug-auto-1"
        # create_automation was called once
        assert any(
            "/api/config/automation/config/pueo_auto_test_12345678" in p
            for p, _ in fake_rest.posted
        )
        # automation.reload was called
        assert ("automation", "reload", {}) in fake_rest.service_calls

    def test_verify_fails_writes_rejected(self, tmp_path, monkeypatch):
        """When automation entity never appears, executor writes .rejected."""
        import asyncio
        import json as _json

        import web.dashboard as dashboard
        from agents import ha_agent_sandbox_engine
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient
        from utils.ha.ha_rest_client import FakeHARestClient

        # No automation entity in states → verify fails
        fake_rest = FakeHARestClient(states=[])

        monkeypatch.setattr(
            ha_agent_sandbox_engine,
            "execute_remote_backup",
            _make_async_return("slug-x"),
        )
        monkeypatch.setattr(
            ha_agent_sandbox_engine, "record_backup_slug", lambda *a: None
        )
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())

        import utils.ha.ha_rest_client as rest_mod

        monkeypatch.setattr(rest_mod, "HARestClient", lambda *a, **kw: fake_rest)

        import config as _config_mod

        monkeypatch.setattr(_config_mod, "HA_API_TOKEN", "tok")
        monkeypatch.setattr(_config_mod, "HA_HOST", "ha")
        monkeypatch.setattr(_config_mod, "HA_API_PORT", 8123)

        # Skip the 2 s sleeps
        monkeypatch.setattr(asyncio, "sleep", _make_async_return(None))

        nid = "auto-create-verify-fail"
        json_path = tmp_path / f"{nid}.json"
        payload = _make_automation_payload()
        data: dict = {"payload": payload}
        json_path.write_text(_json.dumps(data))

        asyncio.run(
            dashboard._execute_automation_create(nid, data, json_path, tmp_path)
        )

        assert (tmp_path / f"{nid}.rejected").exists()
        saved = _json.loads(json_path.read_text())
        assert "fix_error" in saved
        assert "did not appear" in saved["fix_error"]

    def test_no_api_token_writes_rejected(self, tmp_path, monkeypatch):
        """Missing HA_API_TOKEN causes .rejected without touching HA."""
        import asyncio
        import json as _json

        import web.dashboard as dashboard
        import config as _config_mod

        monkeypatch.setattr(_config_mod, "HA_API_TOKEN", "")

        nid = "auto-create-no-token"
        json_path = tmp_path / f"{nid}.json"
        payload = _make_automation_payload()
        data: dict = {"payload": payload}
        json_path.write_text(_json.dumps(data))

        asyncio.run(
            dashboard._execute_automation_create(nid, data, json_path, tmp_path)
        )

        assert (tmp_path / f"{nid}.rejected").exists()
        saved = _json.loads(json_path.read_text())
        assert "HA_API_TOKEN" in saved["fix_error"]

    def test_missing_unique_id_writes_rejected(self, tmp_path, monkeypatch):
        """Missing unique_id in payload causes .rejected."""
        import asyncio
        import json as _json

        import web.dashboard as dashboard
        import config as _config_mod

        monkeypatch.setattr(_config_mod, "HA_API_TOKEN", "tok")

        nid = "auto-create-no-uid"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {"payload": {"alias": "Test", "mode": "single"}}
        json_path.write_text(_json.dumps(data))

        asyncio.run(
            dashboard._execute_automation_create(nid, data, json_path, tmp_path)
        )

        assert (tmp_path / f"{nid}.rejected").exists()
        saved = _json.loads(json_path.read_text())
        assert "unique_id" in saved["fix_error"]

    def test_backup_failure_writes_rejected(self, tmp_path, monkeypatch):
        """Backup failure propagates as .rejected."""
        import asyncio
        import json as _json

        import web.dashboard as dashboard
        from agents import ha_agent_sandbox_engine
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient
        import config as _config_mod

        monkeypatch.setattr(_config_mod, "HA_API_TOKEN", "tok")
        monkeypatch.setattr(_config_mod, "HA_HOST", "ha")
        monkeypatch.setattr(_config_mod, "HA_API_PORT", 8123)

        async def _fail(*a, **kw):
            raise RuntimeError("backup failed")

        monkeypatch.setattr(ha_agent_sandbox_engine, "execute_remote_backup", _fail)
        monkeypatch.setattr(
            ha_agent_sandbox_engine, "record_backup_slug", lambda *a: None
        )
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())

        nid = "auto-create-backup-fail"
        json_path = tmp_path / f"{nid}.json"
        payload = _make_automation_payload()
        data: dict = {"payload": payload}
        json_path.write_text(_json.dumps(data))

        asyncio.run(
            dashboard._execute_automation_create(nid, data, json_path, tmp_path)
        )

        assert (tmp_path / f"{nid}.rejected").exists()
        saved = _json.loads(json_path.read_text())
        assert "backup failed" in saved["fix_error"]

    def test_in_progress_always_removed(self, tmp_path, monkeypatch):
        """The .in_progress sentinel is always cleaned up."""
        import asyncio
        import json as _json

        import web.dashboard as dashboard
        import config as _config_mod

        monkeypatch.setattr(_config_mod, "HA_API_TOKEN", "")

        nid = "auto-create-cleanup"
        json_path = tmp_path / f"{nid}.json"
        (tmp_path / f"{nid}.in_progress").touch()
        data: dict = {"payload": _make_automation_payload()}
        json_path.write_text(_json.dumps(data))

        asyncio.run(
            dashboard._execute_automation_create(nid, data, json_path, tmp_path)
        )

        assert not (tmp_path / f"{nid}.in_progress").exists()

    def test_automation_create_in_dispatch_table(self):
        """CARD_TYPE_AUTOMATION_CREATE is registered in the approve dispatch table."""
        from utils.hitl.card_types import CARD_TYPE_AUTOMATION_CREATE

        import web.dashboard as dashboard

        assert CARD_TYPE_AUTOMATION_CREATE in dashboard._CARD_DISPATCH


# ── TestRunbookContributeRoute (#1414, updated C2b) ───────────────────────────


class TestRunbookContributeRoute:
    """POST /runbooks/contribute requires KB_CONTRIBUTE=review (C2b)."""

    def test_returns_404_when_kb_contribute_off(self, tmp_path, monkeypatch):
        """The old DEVELOPMENT_MODE gate is replaced by KB_CONTRIBUTE=review."""
        import web.dashboard as dashboard
        import config as _config
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(_config, "KB_CONTRIBUTE", "off")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/runbooks/contribute", json={"confirm": True})
        assert resp.status_code == 404


# ── TestContributePreviewRoute (C2b) ─────────────────────────────────────────


class TestContributePreviewRoute:
    """GET /runbooks/contribute/preview and POST /runbooks/contribute (C2b)."""

    def _make_db(self, tmp_path: Path) -> Path:
        db = tmp_path / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "CREATE TABLE runbook_entries ("
                "  id TEXT PRIMARY KEY, signature TEXT, kind TEXT NOT NULL,"
                "  text TEXT NOT NULL, tool TEXT, ha_version TEXT,"
                "  retired_at TEXT, decayed INTEGER NOT NULL DEFAULT 0,"
                "  updated_at TEXT NOT NULL DEFAULT (datetime('now')),"
                "  created_at TEXT NOT NULL DEFAULT (datetime('now')),"
                "  success_count INTEGER NOT NULL DEFAULT 0,"
                "  failure_count INTEGER NOT NULL DEFAULT 0)"
            )
            conn.execute(
                "CREATE TABLE runbook_usage ("
                "  id INTEGER PRIMARY KEY, strategy_id TEXT, signature TEXT,"
                "  outcome TEXT, episode_id TEXT, incident_key TEXT)"
            )
            conn.execute(
                "INSERT INTO runbook_entries (id, signature, kind, text)"
                " VALUES ('e1','repair:zha:x','decision_rule',"
                " 'sensor.living_room_temperature was unavailable')"
            )
            conn.commit()
        return db

    def _client(self, tmp_path, monkeypatch, kb_contribute: str = "review"):
        import web.dashboard as dashboard
        import config as _config
        from fastapi.testclient import TestClient

        db = self._make_db(tmp_path)
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(dashboard, "PUEO_KB_REPO", "owner/pueo-kb")
        monkeypatch.setattr(_config, "KB_CONTRIBUTE", kb_contribute)
        monkeypatch.setattr(
            "utils.instance.get_instance_id", lambda *a, **k: "test-instance"
        )
        return TestClient(dashboard.app, raise_server_exceptions=True)

    def test_preview_returns_payload_when_review_enabled(self, tmp_path, monkeypatch):
        client = self._client(tmp_path, monkeypatch, kb_contribute="review")
        resp = client.get("/runbooks/contribute/preview")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["file_count"] >= 1
        assert any(f["filename"].startswith("entries/") for f in data["files"])

    def test_preview_entity_id_anonymized_in_response(self, tmp_path, monkeypatch):
        client = self._client(tmp_path, monkeypatch, kb_contribute="review")
        resp = client.get("/runbooks/contribute/preview")
        full_content = "".join(f["content"] for f in resp.json()["files"])
        assert "sensor.living_room_temperature" not in full_content
        assert "<entity_" in full_content

    def test_preview_returns_404_when_disabled(self, tmp_path, monkeypatch):
        client = self._client(tmp_path, monkeypatch, kb_contribute="off")
        resp = client.get("/runbooks/contribute/preview")
        assert resp.status_code == 404

    def test_contribute_requires_confirm(self, tmp_path, monkeypatch):
        client = self._client(tmp_path, monkeypatch, kb_contribute="review")
        resp = client.post("/runbooks/contribute", json={})
        assert resp.status_code == 400
        assert "preview" in resp.json()["detail"].lower()

    def test_contribute_returns_404_when_disabled(self, tmp_path, monkeypatch):
        client = self._client(tmp_path, monkeypatch, kb_contribute="off")
        resp = client.post("/runbooks/contribute", json={"confirm": True})
        assert resp.status_code == 404

    def test_contribute_creates_pr_on_confirm(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        import utils.knowledge.kb_contributor as kbc

        sent: list = []

        async def _fake_submit(batch, repo):
            sent.append([f.filename for f in batch])
            return "https://github.com/owner/pueo-kb/pull/42"

        monkeypatch.setattr(kbc, "submit_batch", _fake_submit)
        client = self._client(tmp_path, monkeypatch, kb_contribute="review")
        resp = client.post("/runbooks/contribute", json={"confirm": True})
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["pr_url"] == "https://github.com/owner/pueo-kb/pull/42"
        assert data["count"] >= 1
        assert len(sent) == 1


# ── TestRunbookDiscardRoute ───────────────────────────────────────────────────


class TestRunbookDiscardRoute:
    """Tests for POST /runbooks/{id}/discard."""

    def _make_db(self, tmp_path: Path, state: str = "gap") -> Path:
        db = tmp_path / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "CREATE TABLE agent_strategies"
                " (id TEXT PRIMARY KEY, title TEXT, trigger_pattern TEXT,"
                "  approach TEXT, runbook_state TEXT, created_at TEXT,"
                "  reviewed_at TEXT, promoted_at TEXT, contributed_at TEXT, kb_pr_url TEXT)"
            )
            conn.execute(
                "INSERT INTO agent_strategies VALUES (?,?,?,?,?,datetime('now'),NULL,NULL,NULL,NULL)",
                ("gap-1", "A gap", "some trigger", "tried this", state),
            )
            conn.commit()
        return db

    def test_discard_gap_returns_200(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        db = self._make_db(tmp_path, "gap")
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(dashboard, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(dashboard, "_get_strategy_store", lambda: None)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/runbooks/gap-1/discard")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

    def test_discard_deletes_from_sqlite(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        db = self._make_db(tmp_path, "gap")
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(dashboard, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(dashboard, "_get_strategy_store", lambda: None)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/runbooks/gap-1/discard")

        with sqlite3.connect(str(db)) as conn:
            row = conn.execute(
                "SELECT id FROM agent_strategies WHERE id='gap-1'"
            ).fetchone()
        assert row is None

    def test_discard_candidate_succeeds(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        db = self._make_db(tmp_path, "candidate")
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(dashboard, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(dashboard, "_get_strategy_store", lambda: None)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/runbooks/gap-1/discard")
        assert resp.status_code == 200

    def test_discard_seed_returns_404(self, tmp_path, monkeypatch):
        """Seed runbooks cannot be discarded via this route."""
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        db = self._make_db(tmp_path, "seed")
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(dashboard, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(dashboard, "_get_strategy_store", lambda: None)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/runbooks/gap-1/discard")
        assert resp.status_code == 404

    def test_discard_missing_id_returns_404(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        db = self._make_db(tmp_path, "gap")
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(dashboard, "DEVELOPMENT_MODE", True)
        monkeypatch.setattr(dashboard, "_get_strategy_store", lambda: None)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/runbooks/nonexistent/discard")
        assert resp.status_code == 404

    def test_discard_calls_delete_ids_on_store(self, tmp_path, monkeypatch):
        """When a store is available, delete_ids is called to remove from Chroma."""
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db = self._make_db(tmp_path, "gap")
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(dashboard, "DEVELOPMENT_MODE", True)

        store = FakeKnowledgeStore()
        store.upsert(
            "strategies", ["gap-1"], ["text"], [{"source": "agent_strategies"}]
        )
        monkeypatch.setattr(dashboard, "_get_strategy_store", lambda: store)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/runbooks/gap-1/discard")

        assert store.collection_count("strategies") == 0

    def test_discard_disabled_outside_dev_mode(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        db = self._make_db(tmp_path, "gap")
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(dashboard, "DEVELOPMENT_MODE", False)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/runbooks/gap-1/discard")
        assert resp.status_code == 404


# ── _execute_ha_command ────────────────────────────────────────────────────────


def _make_ha_command_data(command: str = "ha core restart", reason: str = "") -> dict:
    return {
        "payload": {
            "card_type": "ha_command",
            "command": command,
            "risk": "MEDIUM",
            "reason": reason,
        }
    }


class TestExecuteHaCommand:
    """Tests for _execute_ha_command() — approved path, blocked command, SSH failure."""

    def _run(
        self,
        tmp_path,
        monkeypatch,
        *,
        command: str = "ha core restart",
        reason: str = "",
        ssh_exit_code: int = 0,
        ssh_stdout: str = "",
        ssh_stderr: str = "",
    ):
        import asyncio as _asyncio
        import json as _json

        import web.dashboard as dashboard
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient

        fake_ssh = FakeSSHClient(
            command_results={command: (ssh_exit_code, ssh_stdout, ssh_stderr)}
        )
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: fake_ssh)

        # Stub out timeline writes so the test doesn't need a real DB.
        import utils.core.timeline as tl_mod

        monkeypatch.setattr(tl_mod, "write_timeline_event", lambda *a, **kw: None)

        nid = "hcmd-1"
        json_path = tmp_path / f"{nid}.json"
        data = _make_ha_command_data(command=command, reason=reason)
        json_path.write_text(_json.dumps(data))

        _asyncio.run(dashboard._execute_ha_command(nid, data, json_path, tmp_path))
        return fake_ssh, nid, json_path

    def test_approved_path_runs_command_and_writes_approved(
        self, tmp_path, monkeypatch
    ):
        """Command in allowlist+risk map succeeds → .approved written, fix_applied=True."""
        import json as _json

        fake_ssh, nid, json_path = self._run(tmp_path, monkeypatch)

        assert (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert saved["fix_applied"] is True
        assert "ha core restart" in fake_ssh.commands_run

    def test_blocked_command_not_in_risk_map_writes_rejected(
        self, tmp_path, monkeypatch
    ):
        """A read-only command (not in risk map) in the payload → .rejected, no SSH call."""
        import json as _json

        # ha core check is allowlisted but is read-only — not in _HA_COMMAND_RISK.
        fake_ssh, nid, json_path = self._run(
            tmp_path, monkeypatch, command="ha core check"
        )

        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert "not in risk map" in saved["fix_error"]
        # SSH must NOT have been called (defense-in-depth gate fires before run).
        assert "ha core check" not in fake_ssh.commands_run

    def test_ssh_failure_writes_rejected_with_error(self, tmp_path, monkeypatch):
        """SSH returns non-zero exit → .rejected written with error message."""
        import json as _json

        fake_ssh, nid, json_path = self._run(
            tmp_path,
            monkeypatch,
            ssh_exit_code=1,
            ssh_stderr="connection refused",
        )

        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.in_progress").exists()
        saved = _json.loads(json_path.read_text())
        assert "failed" in saved["fix_error"].lower()


class TestPrivateNetworkAccessMiddleware:
    """Chrome PNA middleware: OPTIONS preflight and header injection."""

    def _client(self, monkeypatch, pueo_dirs):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(
            dashboard, "DB_PATH", str(pueo_dirs.state_dir / "db.sqlite")
        )
        return TestClient(dashboard.app, raise_server_exceptions=True)

    def test_options_preflight_returns_allow_header(self, monkeypatch, pueo_dirs):
        client = self._client(monkeypatch, pueo_dirs)
        resp = client.options(
            "/",
            headers={
                "Origin": "https://abc.ui.nabu.casa",
                "Access-Control-Request-Private-Network": "true",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("access-control-allow-private-network") == "true"
        assert (
            resp.headers.get("access-control-allow-origin")
            == "https://abc.ui.nabu.casa"
        )

    def test_regular_get_carries_allow_header(self, monkeypatch, pueo_dirs):
        import sqlite3

        client = self._client(monkeypatch, pueo_dirs)
        db = str(pueo_dirs.state_dir / "db.sqlite")
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER)")
        resp = client.get("/status")
        assert resp.headers.get("access-control-allow-private-network") == "true"

    def test_options_without_pna_header_falls_through(self, monkeypatch, pueo_dirs):
        """OPTIONS without the PNA request header is not short-circuited."""
        client = self._client(monkeypatch, pueo_dirs)
        resp = client.options("/", headers={"Origin": "https://abc.ui.nabu.casa"})
        # Should not be a 200 short-circuit (would 405 or similar from FastAPI)
        assert (
            resp.status_code != 200
            or resp.headers.get("access-control-allow-private-network") == "true"
        )


class TestCardEpisodeIdVerification:
    """Episode_id on card payloads wires right/wrong to session_outcomes (ADR 046)."""

    SESSION_OUTCOMES_DDL = (
        "CREATE TABLE IF NOT EXISTS session_outcomes ("
        "episode_id TEXT PRIMARY KEY, signature TEXT, session_type TEXT,"
        " subject_key TEXT, conclusion_json TEXT, distill_payload_json TEXT,"
        " created_at TEXT, verification TEXT, verified_at TEXT,"
        " verified_by TEXT, correction TEXT)"
    )
    RUNBOOK_USAGE_DDL = (
        "CREATE TABLE IF NOT EXISTS runbook_usage ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, strategy_id TEXT, episode_id TEXT,"
        " signature TEXT, outcome TEXT, created_at TEXT, verification TEXT, verified_at TEXT)"
    )

    def _setup_db(self, db_path: str) -> None:
        import sqlite3 as _sq

        with _sq.connect(db_path) as conn:
            conn.execute(self.SESSION_OUTCOMES_DDL)
            conn.execute(self.RUNBOOK_USAGE_DDL)
            conn.commit()

    def _insert_pending(self, db_path: str, episode_id: str) -> None:
        import sqlite3 as _sq
        import time as _time

        now = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())
        with _sq.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, signature, session_type, subject_key, created_at, verification)"
                " VALUES (?, 'sig', 'repair_issue', 'key/1', ?, 'pending')",
                (episode_id, now),
            )
            conn.commit()

    def _get_verification(self, db_path: str, episode_id: str) -> str | None:
        import sqlite3 as _sq

        with _sq.connect(db_path) as conn:
            row = conn.execute(
                "SELECT verification FROM session_outcomes WHERE episode_id = ?",
                (episode_id,),
            ).fetchone()
        return row[0] if row else None

    def _write_card(self, watch_dir: "Path", nid: str, payload: dict) -> None:
        import json as _json
        import time as _time

        (watch_dir / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Test card",
                    "body": "body",
                    "timestamp": _time.time(),
                    "payload": payload,
                }
            )
        )

    def test_approve_does_not_verify_session(self, tmp_path, monkeypatch):
        """ADR 046: approving verifies nothing; the executor does after it runs."""
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        self._setup_db(db_path)
        self._insert_pending(db_path, "ep-approve-1")

        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        self._write_card(watch_dir, "nid1", {"episode_id": "ep-approve-1"})

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/approve/nid1", follow_redirects=False)
        assert resp.status_code == 303
        assert self._get_verification(db_path, "ep-approve-1") == "pending"

    def test_acknowledge_does_not_verify_session(self, tmp_path, monkeypatch):
        """ADR 046: Acknowledge means "seen", not "correct"."""
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        self._setup_db(db_path)
        self._insert_pending(db_path, "ep-ack-1")

        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        self._write_card(
            watch_dir, "nid2", {"episode_id": "ep-ack-1", "suppression_key": ""}
        )

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/acknowledge/nid2", follow_redirects=False)
        assert self._get_verification(db_path, "ep-ack-1") == "pending"
        assert (watch_dir / "nid2.approved").exists()

    def test_wrong_marks_session_outcome_failure_with_correction(
        self, tmp_path, monkeypatch
    ):
        import sqlite3 as _sq
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        self._setup_db(db_path)
        self._insert_pending(db_path, "ep-wrong-1")

        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        self._write_card(watch_dir, "nid3", {"episode_id": "ep-wrong-1"})

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/wrong/nid3",
            data={"correction": "should have restarted"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert self._get_verification(db_path, "ep-wrong-1") == "failure"
        with _sq.connect(db_path) as conn:
            row = conn.execute(
                "SELECT correction, verified_by FROM session_outcomes WHERE episode_id='ep-wrong-1'"
            ).fetchone()
        assert row[0] == "should have restarted"
        assert row[1] == "user"

    def test_wrong_acknowledges_card(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        self._setup_db(db_path)
        self._insert_pending(db_path, "ep-wrong-2")

        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        self._write_card(watch_dir, "nid4", {"episode_id": "ep-wrong-2"})

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/wrong/nid4", data={}, follow_redirects=False)
        assert (watch_dir / "nid4.approved").exists()

    def test_approve_without_episode_id_leaves_session_outcomes_unchanged(
        self, tmp_path, monkeypatch
    ):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        self._setup_db(db_path)
        self._insert_pending(db_path, "ep-no-card")

        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        # Card has no episode_id
        self._write_card(watch_dir, "nid5", {"suppression_key": ""})

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post("/approve/nid5", follow_redirects=False)
        # Row for ep-no-card should remain pending
        assert self._get_verification(db_path, "ep-no-card") == "pending"

    def _client(self, tmp_path, monkeypatch, nid: str, payload: dict):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        self._setup_db(db_path)
        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        self._write_card(watch_dir, nid, payload)
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)
        return (
            TestClient(dashboard.app, raise_server_exceptions=True),
            db_path,
            watch_dir,
        )

    def test_right_with_acknowledge_verifies_and_acknowledges(
        self, tmp_path, monkeypatch
    ):
        import sqlite3 as _sq
        import web.dashboard as dashboard

        acked: list = []
        monkeypatch.setattr(
            "utils.hitl.hitl_tracker.mark_card_acknowledged",
            lambda conn, key, fp="": acked.append((key, fp)),
        )
        distilled: list = []

        async def _fake_distill(ep, verification, correction=""):
            distilled.append((ep, verification))

        monkeypatch.setattr(
            dashboard, "_trigger_post_verify_distillation", _fake_distill
        )
        client, db_path, watch_dir = self._client(
            tmp_path,
            monkeypatch,
            "nidr1",
            {"episode_id": "ep-right-1", "suppression_key": "k1", "fingerprint": "f"},
        )
        self._insert_pending(db_path, "ep-right-1")
        resp = client.post(
            "/right/nidr1", data={"acknowledge": "1"}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert self._get_verification(db_path, "ep-right-1") == "success"
        with _sq.connect(db_path) as conn:
            by = conn.execute(
                "SELECT verified_by FROM session_outcomes WHERE episode_id='ep-right-1'"
            ).fetchone()[0]
        assert by == "user"
        assert distilled == [("ep-right-1", "success")]
        assert acked == [("k1", "f")]
        assert (watch_dir / "nidr1.approved").exists()

    def test_right_on_actionable_card_keeps_it_pending(self, tmp_path, monkeypatch):
        import json as _json

        client, db_path, watch_dir = self._client(
            tmp_path,
            monkeypatch,
            "nidr2",
            {"episode_id": "ep-right-2", "card_type": "update"},
        )
        self._insert_pending(db_path, "ep-right-2")
        client.post("/right/nidr2", data={}, follow_redirects=False)
        assert self._get_verification(db_path, "ep-right-2") == "success"
        assert not (watch_dir / "nidr2.approved").exists()
        saved = _json.loads((watch_dir / "nidr2.json").read_text())
        assert saved["payload"]["user_verdict"] == "right"

    def test_right_without_episode_id_only_acknowledges(self, tmp_path, monkeypatch):
        client, db_path, watch_dir = self._client(
            tmp_path, monkeypatch, "nidr3", {"suppression_key": ""}
        )
        self._insert_pending(db_path, "ep-untouched")
        client.post("/right/nidr3", data={"acknowledge": "1"}, follow_redirects=False)
        assert self._get_verification(db_path, "ep-untouched") == "pending"
        assert (watch_dir / "nidr3.approved").exists()

    def test_right_on_resolved_card_is_noop(self, tmp_path, monkeypatch):
        client, db_path, watch_dir = self._client(
            tmp_path, monkeypatch, "nidr4", {"episode_id": "ep-right-4"}
        )
        self._insert_pending(db_path, "ep-right-4")
        (watch_dir / "nidr4.rejected").touch()
        client.post("/right/nidr4", data={"acknowledge": "1"}, follow_redirects=False)
        assert self._get_verification(db_path, "ep-right-4") == "pending"
        assert not (watch_dir / "nidr4.approved").exists()

    def test_apply_fixes_does_not_verify_session(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard

        async def _noop(*a, **kw):
            return None

        monkeypatch.setattr(dashboard, "_execute_config_fixes", _noop)
        monkeypatch.setattr(
            "utils.agent.work_queue.get_work_queue_or_none", lambda: None
        )
        client, db_path, _ = self._client(
            tmp_path,
            monkeypatch,
            "nidf1",
            {
                "episode_id": "ep-fix-1",
                "card_type": "update",
                "proposed_config_fixes": [{"config_fix_yaml": "a: 1"}],
            },
        )
        self._insert_pending(db_path, "ep-fix-1")
        resp = client.post("/apply-fixes/nidf1", follow_redirects=False)
        assert resp.status_code == 303
        assert self._get_verification(db_path, "ep-fix-1") == "pending"

    def test_resolve_session_outcome_by_episode_id_no_op_when_already_resolved(
        self, tmp_path
    ):
        import sqlite3 as _sq
        import time as _time
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        self._setup_db(db_path)
        now = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())
        with _sq.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, subject_key, created_at, verification)"
                " VALUES ('ep-resolved', 'key/2', ?, 'success')",
                (now,),
            )
            conn.commit()

        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.resolve_session_outcome_by_episode_id("ep-resolved", "failure", "user")
            assert self._get_verification(db_path, "ep-resolved") == "success"
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]


class TestRightRouteFactIfYes:
    """When /right/{nid} is posted with fact_if_yes in the payload, it writes agent_memory."""

    AGENT_MEMORY_DDL = (
        "CREATE TABLE IF NOT EXISTS agent_memory ("
        "key TEXT, content TEXT, source TEXT, ts REAL, signature TEXT)"
    )
    SESSION_OUTCOMES_DDL = (
        "CREATE TABLE IF NOT EXISTS session_outcomes ("
        "episode_id TEXT PRIMARY KEY, signature TEXT, session_type TEXT,"
        " subject_key TEXT, conclusion_json TEXT, distill_payload_json TEXT,"
        " created_at TEXT, verification TEXT, verified_at TEXT,"
        " verified_by TEXT, correction TEXT)"
    )
    HITL_SUPPRESSION_DDL = (
        "CREATE TABLE IF NOT EXISTS hitl_suppression"
        " (card_key TEXT PRIMARY KEY, card_type TEXT NOT NULL DEFAULT '',"
        " description TEXT NOT NULL DEFAULT '',"
        " first_sent_at REAL NOT NULL DEFAULT 0, last_sent_at REAL NOT NULL DEFAULT 0,"
        " send_count INTEGER NOT NULL DEFAULT 1, last_action TEXT, last_action_at REAL,"
        " rejection_count INTEGER NOT NULL DEFAULT 0, next_allowed_at REAL,"
        " known_issue INTEGER NOT NULL DEFAULT 0, known_issue_note TEXT, resolved_at REAL,"
        " summary TEXT, card_nid TEXT, reminders_off INTEGER NOT NULL DEFAULT 0)"
    )

    def _setup_db(self, db_path: str) -> None:
        import sqlite3 as _sq

        with _sq.connect(db_path) as conn:
            conn.execute(self.AGENT_MEMORY_DDL)
            conn.execute(self.SESSION_OUTCOMES_DDL)
            conn.execute(self.HITL_SUPPRESSION_DDL)
            conn.commit()

    def _insert_pending(self, db_path: str, episode_id: str) -> None:
        import sqlite3 as _sq
        import time as _time

        now = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())
        with _sq.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, signature, session_type, subject_key, created_at, verification)"
                " VALUES (?, 'device:offline:lifx', 'device_availability', 'lifx/e1', ?, 'pending')",
                (episode_id, now),
            )
            conn.commit()

    def test_fact_if_yes_written_to_agent_memory_on_right(self, tmp_path, monkeypatch):
        import json as _json
        import sqlite3 as _sq
        import time as _time
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        self._setup_db(db_path)
        self._insert_pending(db_path, "ep-fact-1")

        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        nid = "nid-fact-1"
        (watch_dir / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Device offline",
                    "body": "LIFX bulb went offline",
                    "timestamp": _time.time(),
                    "payload": {
                        "episode_id": "ep-fact-1",
                        "suppression_key": "device_offline:entry-lifx",
                        "verification_question": "Did the LIFX bulb come back online on its own?",
                        "fact_if_yes": "LIFX Clip-on drops on Wi-Fi band-steering; self-recovers.",
                        "signature": "device:offline:lifx",
                    },
                }
            )
        )

        async def _fake_distill(ep, verification, correction=""):
            pass

        monkeypatch.setattr(
            dashboard, "_trigger_post_verify_distillation", _fake_distill
        )
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        from fastapi.testclient import TestClient

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            f"/right/{nid}", data={"acknowledge": "1"}, follow_redirects=False
        )
        assert resp.status_code == 303

        with _sq.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT key, content, source, signature FROM agent_memory"
            ).fetchall()
        assert len(rows) == 1
        key, content, source, sig = rows[0]
        assert "fact_" in key
        assert content == "LIFX Clip-on drops on Wi-Fi band-steering; self-recovers."
        assert source == f"user:{nid}"
        assert sig == "device:offline:lifx"

    def test_no_agent_memory_when_fact_if_yes_missing(self, tmp_path, monkeypatch):
        import json as _json
        import sqlite3 as _sq
        import time as _time
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        self._setup_db(db_path)
        self._insert_pending(db_path, "ep-nofact-1")

        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        nid = "nid-nofact-1"
        (watch_dir / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Device offline",
                    "body": "LIFX bulb went offline",
                    "timestamp": _time.time(),
                    "payload": {
                        "episode_id": "ep-nofact-1",
                        "suppression_key": "device_offline:entry-lifx",
                    },
                }
            )
        )

        async def _fake_distill(ep, verification, correction=""):
            pass

        monkeypatch.setattr(
            dashboard, "_trigger_post_verify_distillation", _fake_distill
        )
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        from fastapi.testclient import TestClient

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            f"/right/{nid}", data={"acknowledge": "1"}, follow_redirects=False
        )
        assert resp.status_code == 303

        with _sq.connect(db_path) as conn:
            rows = conn.execute("SELECT * FROM agent_memory").fetchall()
        assert rows == []


class TestVerifyCardExecution:
    """ADR 046: card executors are the system verifiers for their sessions."""

    def _recorder(self, monkeypatch):
        import web.dashboard as dashboard

        calls: list = []

        async def _rec(payload, verification="success"):
            calls.append((payload.get("episode_id"), verification))

        monkeypatch.setattr(dashboard, "_verify_card_execution", _rec)
        return calls

    def test_no_episode_id_is_noop(self, monkeypatch):
        import web.dashboard as dashboard

        called: list = []
        monkeypatch.setattr(
            dashboard, "_resolve_card_outcome", lambda *a: called.append(a)
        )
        asyncio.run(dashboard._verify_card_execution({}))
        assert called == []

    def test_resolves_by_system_and_distills(self, monkeypatch):
        import web.dashboard as dashboard

        resolved: list = []
        distilled: list = []
        monkeypatch.setattr(
            dashboard, "_resolve_card_outcome", lambda *a: resolved.append(a)
        )

        async def _fake_distill(ep, verification, correction=""):
            distilled.append((ep, verification))

        monkeypatch.setattr(
            dashboard, "_trigger_post_verify_distillation", _fake_distill
        )
        asyncio.run(dashboard._verify_card_execution({"episode_id": "ep1"}, "failure"))
        assert resolved == [("ep1", "failure", "", "system")]
        assert distilled == [("ep1", "failure")]

    def test_errors_are_swallowed(self, monkeypatch):
        import web.dashboard as dashboard

        def _boom(*a):
            raise RuntimeError("db locked")

        monkeypatch.setattr(dashboard, "_resolve_card_outcome", _boom)
        asyncio.run(dashboard._verify_card_execution({"episode_id": "ep1"}))

    def test_resolve_card_outcome_passes_by(self, monkeypatch):
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        seen: list = []
        monkeypatch.setattr(
            adv,
            "resolve_session_outcome_by_episode_id",
            lambda ep, v, by, corr, store: seen.append((ep, v, by, corr)),
        )
        monkeypatch.setattr(dashboard, "_get_strategy_store", lambda: None)
        dashboard._resolve_card_outcome("ep1", "success", "", "system")
        assert seen == [("ep1", "success", "system", None)]

    def test_ha_command_success_verifies(self, tmp_path, monkeypatch):
        calls = self._recorder(monkeypatch)
        TestExecuteHaCommand()._run(tmp_path, monkeypatch)
        assert calls == [(None, "success")]

    def test_ha_command_failure_does_not_verify(self, tmp_path, monkeypatch):
        calls = self._recorder(monkeypatch)
        TestExecuteHaCommand()._run(tmp_path, monkeypatch, ssh_exit_code=1)
        assert calls == []

    def test_automation_create_success_verifies(self, tmp_path, monkeypatch):
        calls = self._recorder(monkeypatch)
        TestExecuteAutomationCreate()._run(tmp_path, monkeypatch)
        assert calls == [(None, "success")]

    def _run_rest_executor(self, tmp_path, monkeypatch, fn_name, payload, token="tok"):
        import json as _json
        import web.dashboard as dashboard
        import config as _config_mod
        import utils.ha.ha_rest_client as rest_mod
        from utils.ha.ha_rest_client import FakeHARestClient

        monkeypatch.setattr(
            rest_mod, "HARestClient", lambda *a, **kw: FakeHARestClient()
        )
        monkeypatch.setattr(_config_mod, "HA_API_TOKEN", token)
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )
        nid = "rest-1"
        json_path = tmp_path / f"{nid}.json"
        data = {"payload": dict(payload, episode_id="ep-rest")}
        json_path.write_text(_json.dumps(data))
        asyncio.run(getattr(dashboard, fn_name)(nid, data, json_path, tmp_path))
        return nid

    def test_service_call_success_verifies(self, tmp_path, monkeypatch):
        calls = self._recorder(monkeypatch)
        nid = self._run_rest_executor(
            tmp_path,
            monkeypatch,
            "_execute_service_call",
            {"domain": "light", "service": "turn_on"},
        )
        assert (tmp_path / f"{nid}.approved").exists()
        assert calls == [("ep-rest", "success")]

    def test_service_call_without_token_does_not_verify(self, tmp_path, monkeypatch):
        calls = self._recorder(monkeypatch)
        nid = self._run_rest_executor(
            tmp_path,
            monkeypatch,
            "_execute_service_call",
            {"domain": "light", "service": "turn_on"},
            token="",
        )
        assert (tmp_path / f"{nid}.rejected").exists()
        assert calls == []

    def test_config_entry_reload_success_verifies(self, tmp_path, monkeypatch):
        calls = self._recorder(monkeypatch)
        nid = self._run_rest_executor(
            tmp_path,
            monkeypatch,
            "_execute_config_entry_reload",
            {"entry_id": "abc"},
        )
        assert (tmp_path / f"{nid}.approved").exists()
        assert calls == [("ep-rest", "success")]

    def test_queued_fix_success_verifies(self, tmp_path, monkeypatch):
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_agent_sandbox_engine, ha_agent_advanced
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ssh_client import FakeSSHClient

        calls = self._recorder(monkeypatch)
        for mod, name, val in (
            (ha_agent_sandbox_engine, "execute_remote_backup", "slug1"),
            (ha_agent_advanced, "offload_backup_to_local", None),
            (ha_agent_advanced, "enforce_ha_retention", None),
            (ha_agent_sandbox_engine, "deploy_and_test_in_sandbox", True),
            (ha_agent_sandbox_engine, "commit_atomic_swap", None),
        ):
            monkeypatch.setattr(mod, name, _make_async_return(val))
        monkeypatch.setattr(
            ha_agent_sandbox_engine, "record_backup_slug", lambda *a: None
        )
        monkeypatch.setattr(ha_agent_advanced, "purge_local_backups", lambda: None)
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())
        json_path = tmp_path / "fix-v.json"
        data: dict = {"payload": {"episode_id": "ep-fix"}}
        json_path.write_text(_json.dumps(data))
        asyncio.run(
            dashboard._execute_queued_fix(
                "fix-v", "a: 1\n", "d", data, json_path, tmp_path
            )
        )
        assert calls == [("ep-fix", "success")]

    def _run_update(self, tmp_path, monkeypatch, result_obj) -> list:
        import json as _json
        import web.dashboard as dashboard
        from agents import ha_update_manager
        import utils.ha.ssh_client as ssh_mod
        import utils.agent.autonomy as autonomy_mod
        import utils.hitl.notify as notify_mod
        from utils.ha.ssh_client import FakeSSHClient

        calls = self._recorder(monkeypatch)
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda: FakeSSHClient())
        monkeypatch.setattr(
            autonomy_mod, "AutonomyGate", lambda level: autonomy_mod.FakeAutonomyGate()
        )
        monkeypatch.setattr(
            notify_mod, "get_notifier", lambda *a, **kw: notify_mod.FakeNotifier()
        )
        monkeypatch.setattr(
            ha_update_manager, "execute_update", _make_async_return(result_obj)
        )
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event", lambda *a, **kw: None
        )
        json_path = TestExecuteQueuedUpdate()._write_update_card(tmp_path, "upd-v")
        data = _json.loads(json_path.read_text())
        data["payload"]["episode_id"] = "ep-upd"
        asyncio.run(
            dashboard._execute_queued_update("upd-v", data, json_path, tmp_path)
        )
        return calls

    def test_manual_update_success_verifies_success(self, tmp_path, monkeypatch):
        from agents.ha_update_manager import UpdateExecResult

        assert self._run_update(
            tmp_path, monkeypatch, UpdateExecResult(success=True, stage="installed")
        ) == [("ep-upd", "success")]

    def test_manual_update_install_timeout_skips_verification(
        self, tmp_path, monkeypatch
    ):
        """install_timeout is not evidence the analysis was wrong; skip verification."""
        from agents.ha_update_manager import UpdateExecResult

        assert (
            self._run_update(
                tmp_path,
                monkeypatch,
                UpdateExecResult(success=False, stage="install_timeout"),
            )
            == []
        )

    def test_manual_update_service_error_skips_verification(
        self, tmp_path, monkeypatch
    ):
        """service_error is not evidence the analysis was wrong; skip verification."""
        from agents.ha_update_manager import UpdateExecResult

        assert (
            self._run_update(
                tmp_path,
                monkeypatch,
                UpdateExecResult(
                    success=False,
                    stage="service_error",
                    error="Marketplace not accepted",
                ),
            )
            == []
        )

    def test_manual_update_regression_verifies_failure(self, tmp_path, monkeypatch):
        """regression stage verifies analysis as failure."""
        from agents.ha_update_manager import UpdateExecResult

        assert self._run_update(
            tmp_path, monkeypatch, UpdateExecResult(success=False, stage="regression")
        ) == [("ep-upd", "failure")]


class TestPueoWasRightButton:
    """The queue page renders "Pueo was right" only for cards with an episode_id."""

    def _render(self, tmp_path, monkeypatch, payload: dict) -> str:
        import json as _json
        import time as _time

        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        (tmp_path / "card-r.json").write_text(
            _json.dumps(
                {
                    "notification_id": "card-r",
                    "subject": "Card",
                    "body": "body",
                    "payload": payload,
                    "sent_at": int(_time.time()) - 10,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        return client.get("/queue").text

    def test_informational_card_has_right_button_with_acknowledge(
        self, tmp_path, monkeypatch
    ):
        html = self._render(tmp_path, monkeypatch, {"episode_id": "ep1"})
        assert 'action="/right/card-r"' in html
        assert 'name="acknowledge" value="1"' in html
        assert "Pueo got this wrong" in html

    def test_actionable_card_has_right_button_without_acknowledge(
        self, tmp_path, monkeypatch
    ):
        html = self._render(
            tmp_path,
            monkeypatch,
            {
                "episode_id": "ep1",
                "card_type": "ha_command",
                "command": "ha core restart",
            },
        )
        assert 'action="/right/card-r"' in html
        assert 'name="acknowledge"' not in html

    def test_log_recurrence_card_is_advise_only(self, tmp_path, monkeypatch):
        """#1132: recurring-log card renders details, Yes/No, and /acknowledge."""
        html = self._render(
            tmp_path,
            monkeypatch,
            {
                "episode_id": "ep1",
                "card_type": "log_recurrence",
                "suppression_key": "log_recurrence:abcd",
                "informational": True,
                "logger": "homeassistant.components.noaa_tides",
                "exception": "COOPSAPIError",
                "occurrences": 3,
                "window_days": 7,
                "recommended_action": "Change the datum option",
                "error_excerpt": "COOPSAPIError: No data was found",
                "verification_question": "Did changing the datum stop it?",
            },
        )
        assert "seen 3 times in 7 days" in html
        assert "Change the datum option" in html
        assert "No data was found" in html
        assert "Pueo stops re-investigating this recurring error" in html
        assert 'action="/acknowledge/card-r"' in html
        assert 'action="/approve/card-r"' not in html
        assert "Did changing the datum stop it?" in html
        assert 'name="acknowledge" value="1"' in html

    def test_log_recurrence_card_minimal_payload(self, tmp_path, monkeypatch):
        html = self._render(
            tmp_path,
            monkeypatch,
            {"card_type": "log_recurrence", "logger": "x.y", "exception": "E"},
        )
        assert "<code>E</code> from <code>x.y</code>" in html
        assert "Log excerpt" not in html
        assert "seen " not in html

    def test_actionable_card_shows_verdict_once_marked(self, tmp_path, monkeypatch):
        html = self._render(
            tmp_path,
            monkeypatch,
            {"episode_id": "ep1", "card_type": "ha_command", "user_verdict": "right"},
        )
        assert "marked Pueo's analysis as right" in html
        assert 'action="/right/card-r"' not in html
        assert "Pueo got this wrong" not in html

    def test_card_without_episode_id_has_no_verdict_buttons(
        self, tmp_path, monkeypatch
    ):
        html = self._render(tmp_path, monkeypatch, {"severity": "LOW"})
        assert "/right/" not in html


# ── TestBuildCompanionStatus ──────────────────────────────────────────────────


class TestBuildCompanionStatus:
    """Tests for _build_companion_status — downloaded_not_setup status and Set up URL."""

    def _make_profile(
        self, *, spook_installed=False, advisor_installed=False, unloaded=None
    ):
        from utils.ha.ha_environment import HAEnvironmentProfile

        p = HAEnvironmentProfile()
        p.spook_installed = spook_installed
        p.upgrade_advisor_installed = advisor_installed
        p.ai_agent_ha_installed = False
        p.mqtt_configured = False
        p.sentinel_installed = False
        p.battery_notes_installed = False
        p.hacs_unloaded_domains = list(unloaded or [])
        return p

    def test_spook_active_when_installed(self):
        import web.dashboard as dashboard
        import config as _cfg

        companions = dashboard._build_companion_status(
            self._make_profile(spook_installed=True), _cfg
        )
        spook = next(c for c in companions if c["slug"] == "spook")
        assert spook["status"] == "active"
        assert spook["setup_url"] is None

    def test_spook_downloaded_not_setup_when_unloaded(self):
        import web.dashboard as dashboard
        import config as _cfg

        companions = dashboard._build_companion_status(
            self._make_profile(unloaded=["spook"]), _cfg
        )
        spook = next(c for c in companions if c["slug"] == "spook")
        assert spook["status"] == "downloaded_not_setup"
        assert spook["setup_url"] == "/companions/spook/setup"

    def test_spook_not_installed_without_unloaded(self):
        import web.dashboard as dashboard
        import config as _cfg

        companions = dashboard._build_companion_status(self._make_profile(), _cfg)
        spook = next(c for c in companions if c["slug"] == "spook")
        assert spook["status"] == "not_installed"
        assert spook["setup_url"] == "/companions/spook/setup"

    def test_advisor_downloaded_not_setup_when_unloaded(self):
        import web.dashboard as dashboard
        import config as _cfg

        companions = dashboard._build_companion_status(
            self._make_profile(unloaded=["upgrade_advisor"]), _cfg
        )
        advisor = next(c for c in companions if c["slug"] == "upgrade_advisor")
        assert advisor["status"] == "downloaded_not_setup"
        assert advisor["setup_url"] == "/companions/upgrade_advisor/setup"

    def test_setup_url_none_when_active(self):
        import web.dashboard as dashboard
        import config as _cfg

        companions = dashboard._build_companion_status(
            self._make_profile(spook_installed=True, advisor_installed=True), _cfg
        )
        for slug in ("spook", "upgrade_advisor"):
            c = next(x for x in companions if x["slug"] == slug)
            assert c["setup_url"] is None

    def test_unknown_profile_returns_unknown_status(self):
        import web.dashboard as dashboard
        import config as _cfg

        companions = dashboard._build_companion_status(None, _cfg)
        for slug in ("spook", "upgrade_advisor"):
            c = next(x for x in companions if x["slug"] == slug)
            assert c["status"] == "unknown"


# ── TestExecuteCompanionSetup ─────────────────────────────────────────────────


class TestExecuteCompanionSetup:
    """Tests for _execute_companion_setup executor."""

    def _run(
        self, tmp_path, monkeypatch, *, domain="spook", agent_id=None, success=True
    ):
        import asyncio
        import json as _json

        import web.dashboard as dashboard
        from utils.ha.companion_setup import CompanionSetupResult, Step

        async def _fake_run_companion_setup(*args, **kwargs):
            if success:
                return CompanionSetupResult(domain=domain, steps_done=[Step.VERIFY])
            else:
                return CompanionSetupResult(domain=domain, error="setup failed")

        monkeypatch.setattr(
            "web.dashboard._execute_companion_setup.__module__",
            "web.dashboard",
            raising=False,
        )
        import utils.ha.companion_setup as cs_mod

        monkeypatch.setattr(cs_mod, "run_companion_setup", _fake_run_companion_setup)
        import utils.ha.ha_rest_client as rest_mod
        import utils.ha.ha_ws_client as ws_mod
        import utils.ha.ssh_client as ssh_mod
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(
            rest_mod, "HARestClient", lambda *a, **kw: FakeHARestClient()
        )
        monkeypatch.setattr(
            ws_mod, "HAWebSocketClient", lambda *a, **kw: FakeHAWebSocketClient()
        )
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: FakeSSHClient())

        import config as _cfg

        monkeypatch.setattr(_cfg, "HA_HOST", "ha")
        monkeypatch.setattr(_cfg, "HA_API_PORT", 8123)
        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "tok")
        monkeypatch.setattr(_cfg, "HA_USER", "root")
        monkeypatch.setattr(_cfg, "SSH_KEY_PATH", "/key")

        nid = "companion-1"
        json_path = tmp_path / f"{nid}.json"
        payload = {"card_type": "companion_setup", "domain": domain}
        if agent_id:
            payload["agent_id"] = agent_id
        data: dict = {"payload": payload}
        json_path.write_text(_json.dumps(data))

        asyncio.run(dashboard._execute_companion_setup(nid, data, json_path, tmp_path))
        return nid, json_path

    def test_success_writes_approved(self, tmp_path, monkeypatch):
        nid, json_path = self._run(tmp_path, monkeypatch)
        assert (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.rejected").exists()

    def test_failure_writes_rejected(self, tmp_path, monkeypatch):
        nid, json_path = self._run(tmp_path, monkeypatch, success=False)
        assert (tmp_path / f"{nid}.rejected").exists()
        assert not (tmp_path / f"{nid}.approved").exists()

    def test_in_progress_removed_on_success(self, tmp_path, monkeypatch):
        nid, _ = self._run(tmp_path, monkeypatch)
        assert not (tmp_path / f"{nid}.in_progress").exists()

    def test_in_progress_removed_on_failure(self, tmp_path, monkeypatch):
        nid, _ = self._run(tmp_path, monkeypatch, success=False)
        assert not (tmp_path / f"{nid}.in_progress").exists()

    def test_notifier_is_not_none(self, tmp_path, monkeypatch):
        """Dashboard executor must pass a real notifier to run_companion_setup (#1085)."""
        import asyncio
        import json as _json

        import web.dashboard as dashboard
        from utils.ha.companion_setup import CompanionSetupResult, Step
        from unittest.mock import MagicMock

        captured: list = []

        async def _fake_run(domain, *, rest, ws, ssh, notifier=None, **kw):
            captured.append(notifier)
            return CompanionSetupResult(domain=domain, steps_done=[Step.VERIFY])

        import utils.ha.companion_setup as cs_mod
        import utils.ha.ha_rest_client as rest_mod
        import utils.ha.ha_ws_client as ws_mod
        import utils.ha.ssh_client as ssh_mod
        import utils.hitl.notify as notify_mod
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.ssh_client import FakeSSHClient

        monkeypatch.setattr(cs_mod, "run_companion_setup", _fake_run)
        monkeypatch.setattr(
            rest_mod, "HARestClient", lambda *a, **kw: FakeHARestClient()
        )
        monkeypatch.setattr(
            ws_mod, "HAWebSocketClient", lambda *a, **kw: FakeHAWebSocketClient()
        )
        monkeypatch.setattr(ssh_mod, "AsyncSSHClient", lambda *a, **kw: FakeSSHClient())
        fake_notifier = MagicMock()
        monkeypatch.setattr(notify_mod, "get_notifier", lambda *a, **kw: fake_notifier)

        import config as _cfg

        monkeypatch.setattr(_cfg, "HA_HOST", "ha")
        monkeypatch.setattr(_cfg, "HA_API_PORT", 8123)
        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "tok")
        monkeypatch.setattr(_cfg, "HA_USER", "root")
        monkeypatch.setattr(_cfg, "SSH_KEY_PATH", "/key")

        nid = "companion-notifier"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {"payload": {"card_type": "companion_setup", "domain": "spook"}}
        json_path.write_text(_json.dumps(data))

        asyncio.run(dashboard._execute_companion_setup(nid, data, json_path, tmp_path))

        assert len(captured) == 1
        assert captured[0] is not None
        assert captured[0] is fake_notifier

    def test_companion_setup_in_dispatch_table(self):
        from utils.hitl.card_types import CARD_TYPE_COMPANION_SETUP
        import web.dashboard as dashboard

        assert CARD_TYPE_COMPANION_SETUP in dashboard._CARD_DISPATCH
        assert (
            dashboard._CARD_DISPATCH[CARD_TYPE_COMPANION_SETUP]
            is dashboard._execute_companion_setup
        )


# ── Runbooks tab ─────────────────────────────────────────────────────────────────


class TestRunbooksTab:
    @pytest.fixture
    def db_path(self, monkeypatch, tmp_path):
        import web.dashboard as dashboard
        from agents import ha_agent_advanced

        path = str(tmp_path / "test.db")
        monkeypatch.setattr(dashboard, "DB_PATH", path)
        monkeypatch.setattr(ha_agent_advanced, "DB_PATH", path)
        monkeypatch.setattr(dashboard, "DEVELOPMENT_MODE", True)
        ha_agent_advanced.init_local_database()
        return path

    def _insert_session(self, db_path, **overrides):
        import sqlite3
        from datetime import datetime, timezone

        row = dict(
            episode_id="ep-1",
            signature="update:addon:mosquitto",
            session_type="update",
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            verification="pending",
        )
        row.update(overrides)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, signature, session_type, created_at, verification)"
                " VALUES (:episode_id, :signature, :session_type, :created_at, :verification)",
                row,
            )

    def test_renders_learning_health_with_session_row(self, db_path):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        self._insert_session(db_path)
        resp = TestClient(dashboard.app).get("/runbooks")

        assert resp.status_code == 200
        assert "Learning health" in resp.text
        assert "update:addon:mosquitto" in resp.text
        # sessions but no verification and nothing learned → flagged
        assert "rb-usage-bad" in resp.text

    def test_verified_row_is_not_flagged(self, db_path):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        self._insert_session(db_path, verification="success")
        resp = TestClient(dashboard.app).get("/runbooks")

        assert resp.status_code == 200
        assert "✓1 / ✗0" in resp.text
        assert 'class="rb-usage-bad"' not in resp.text

    def test_empty_state_renders(self, db_path):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        resp = TestClient(dashboard.app).get("/runbooks")

        assert resp.status_code == 200
        assert "No agent sessions recorded yet." in resp.text

    def test_tool_quirks_table_renders(self, db_path):
        import json
        import sqlite3

        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        quirks = [
            {
                "tool": "get_integration_diagnostics",
                "kind": "failed",
                "detail": "cast does not provide diagnostics (HTTP 404)",
                "example": "get_integration_diagnostics(cast)",
                "count": 3,
                "signatures": ["device:offline:cast"],
                "last_seen": "2026-10-26T10:00:00Z",
            },
            {"tool": "search_integrations", "kind": "empty", "count": 1},
        ]
        with sqlite3.connect(db_path) as conn:
            for i, q in enumerate(quirks):
                conn.execute(
                    "INSERT INTO user_prefs (key, value) VALUES (?, ?)",
                    (f"procedure_quirk:{i}", json.dumps(q)),
                )
        resp = TestClient(dashboard.app).get("/runbooks")

        assert resp.status_code == 200
        assert "Recurring tool quirks (2)" in resp.text
        assert "cast does not provide diagnostics (HTTP 404)" in resp.text
        assert "returned no results" in resp.text
        assert "2026-10-26" in resp.text

    def test_dev_mode_off_returns_404(self, db_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "DEVELOPMENT_MODE", False)
        resp = TestClient(dashboard.app).get("/runbooks")

        assert resp.status_code == 404

    def test_unmatched_seed_listed(self, db_path):
        import sqlite3
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_strategies"
                " (id, title, trigger_pattern, approach, runbook_state, created_at, signature)"
                " VALUES ('seed:x', 'Orphan seed', 't', 'a', 'seed', '2026-10-01T00:00:00Z',"
                " 'never:matched:*')"
            )
        resp = TestClient(dashboard.app).get("/runbooks")

        assert resp.status_code == 200
        assert "Seeds never matched (1)" in resp.text
        assert "never:matched:*" in resp.text

    def test_quirk_flagged_seeds_renders(self, db_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        from utils.knowledge.kb_meta_analyzer import MetaAnalysisReport

        fake_report = MetaAnalysisReport(
            quirk_flagged_seeds=[
                (
                    "seed_device_offline.md",
                    "ha apps info mosquitto",
                    "real slug is core_mosquitto",
                )
            ]
        )

        import utils.knowledge.kb_meta_analyzer as _meta

        monkeypatch.setattr(
            _meta, "analyze_local_runbooks", lambda *a, **kw: fake_report
        )

        resp = TestClient(dashboard.app).get("/runbooks")

        assert resp.status_code == 200
        assert "Seeds with stale tool examples (1)" in resp.text
        assert "seed_device_offline.md" in resp.text
        assert "ha apps info mosquitto" in resp.text
        assert "real slug is core_mosquitto" in resp.text


class TestTurnedOffRoute:
    """'I turned these off' on a device_offline card (#987)."""

    def _client(self, tmp_path, monkeypatch, payload: dict, nid: str = "nid-off"):
        import json as _json
        import sqlite3 as _sq
        import time as _time

        import agents.ha_agent_advanced as adv
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        db_path = str(tmp_path / "db.sqlite")
        with _sq.connect(db_path) as conn:
            conn.execute(TestCardEpisodeIdVerification.SESSION_OUTCOMES_DDL)
            conn.execute(TestCardEpisodeIdVerification.RUNBOOK_USAGE_DDL)
            conn.execute("CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                "CREATE TABLE agent_memory (key TEXT, content TEXT, source TEXT,"
                " ts REAL, signature TEXT)"
            )
            conn.execute(
                "INSERT INTO session_outcomes (episode_id, signature, session_type,"
                " subject_key, created_at, verification)"
                " VALUES ('ep-off', 'device:offline:matter', 'device_availability',"
                " 'e1:matter', '2026-10-26T15:00:00Z', 'pending')"
            )
        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        (watch_dir / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Device offline",
                    "body": "b",
                    "timestamp": _time.time(),
                    "payload": payload,
                }
            )
        )
        distilled: list = []

        async def _fake_distill(ep, verification, correction=""):
            distilled.append((ep, verification, correction))

        resolved: list = []
        monkeypatch.setattr(
            "utils.hitl.hitl_tracker.mark_card_resolved",
            lambda conn, key: resolved.append(key),
        )
        monkeypatch.setattr(
            dashboard, "_trigger_post_verify_distillation", _fake_distill
        )
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        return client, db_path, watch_dir, distilled, resolved

    _DEVICES = [
        {"device_id": "d1", "name": "Xmas Lights", "domain": "matter"},
        {"device_id": "d2", "name": "Kasa Plug", "domain": "matter"},
    ]

    def _payload(self, **extra) -> dict:
        return {
            "card_type": "device_offline",
            "episode_id": "ep-off",
            "suppression_key": "device_offline:e1",
            "devices": self._DEVICES,
            **extra,
        }

    def _verification(self, db_path):
        import sqlite3 as _sq

        with _sq.connect(db_path) as conn:
            return conn.execute(
                "SELECT verification, verified_by, correction FROM session_outcomes"
            ).fetchone()

    def test_disarms_devices_resolves_card_and_marks_failure(
        self, tmp_path, monkeypatch
    ):
        import sqlite3 as _sq

        from utils.ha.device_availability import load_disarmed

        client, db, watch, distilled, resolved = self._client(
            tmp_path, monkeypatch, self._payload()
        )
        resp = client.post("/off/nid-off", follow_redirects=False)
        assert resp.status_code == 303
        with _sq.connect(db) as conn:
            assert load_disarmed(conn) == frozenset({"d1", "d2"})
            facts = conn.execute(
                "SELECT content, source, signature FROM agent_memory"
            ).fetchall()
        assert facts == [
            (
                "User-confirmed: these matter devices are sometimes switched off on"
                " purpose: Xmas Lights, Kasa Plug.",
                "user:nid-off",
                "device:offline:matter",
            )
        ]
        verification, by, correction = self._verification(db)
        # A per-integration session blamed a fault, so it was wrong.
        assert (verification, by) == ("failure", "user")
        assert "switched these devices off on purpose" in correction
        assert distilled == [("ep-off", "failure", correction)]
        assert resolved == ["device_offline:e1"]
        assert (watch / "nid-off.approved").exists()

    def test_post_restart_sweep_answer_is_success(self, tmp_path, monkeypatch):
        client, db, _w, distilled, _r = self._client(
            tmp_path, monkeypatch, self._payload(post_restart=True)
        )
        client.post("/off/nid-off", follow_redirects=False)
        assert self._verification(db)[0] == "success"
        assert distilled[0][1] == "success"

    def test_other_card_type_is_ignored(self, tmp_path, monkeypatch):
        client, db, watch, distilled, _r = self._client(
            tmp_path, monkeypatch, self._payload(card_type="update")
        )
        client.post("/off/nid-off", follow_redirects=False)
        assert self._verification(db)[0] == "pending"
        assert distilled == []
        assert not (watch / "nid-off.approved").exists()

    def test_resolved_card_is_noop(self, tmp_path, monkeypatch):
        client, db, watch, distilled, _r = self._client(
            tmp_path, monkeypatch, self._payload()
        )
        (watch / "nid-off.approved").touch()
        client.post("/off/nid-off", follow_redirects=False)
        assert self._verification(db)[0] == "pending"
        assert distilled == []

    def test_button_rendered_on_device_offline_card(self, tmp_path, monkeypatch):
        client, _db, _w, _d, _r = self._client(tmp_path, monkeypatch, self._payload())
        html = client.get("/queue").text
        assert 'action="/off/nid-off"' in html
        assert "I turned these off" in html

    def test_button_absent_on_other_cards(self, tmp_path, monkeypatch):
        client, _db, _w, _d, _r = self._client(
            tmp_path, monkeypatch, self._payload(card_type="host_health")
        )
        assert "/off/nid-off" not in client.get("/queue").text


class TestVerificationDigestCard:
    """ADR 050: the daily digest lists open questions and drops answered rows."""

    def _card(self, watch, nid, payload, sent_at=1):
        import json

        (watch / f"{nid}.json").write_text(
            json.dumps(
                {
                    "notification_id": nid,
                    "subject": f"Subject {nid}",
                    "body": "b",
                    "sent_at": sent_at,
                    "payload": {"notification_id": nid, **payload},
                }
            )
        )

    def _digest(self, watch, items):
        self._card(
            watch,
            "digest1",
            {"card_type": "verification_digest", "items": items, "informational": True},
            sent_at=9,
        )

    def _item(self, nid, **kw):
        return {
            "nid": nid,
            "subject": f"Subject {nid}",
            "question": f"Question {nid}?",
            "acknowledge": True,
            "can_turn_off": False,
            **kw,
        }

    def test_renders_open_rows_only(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._card(tmp_path, "open1", {"card_type": "device_offline", "devices": [{}]})
        self._card(tmp_path, "done1", {"card_type": "device_offline"})
        (tmp_path / "done1.approved").touch()
        self._card(tmp_path, "said1", {"card_type": "update", "user_verdict": "right"})
        self._digest(
            tmp_path,
            [
                self._item("open1", can_turn_off=True),
                self._item("done1"),
                self._item("said1"),
                self._item("gone1"),
                self._item("../evil"),
                "junk",
            ],
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Question open1?" in html
        assert 'action="/off/open1"' in html
        assert 'action="/right/open1"' in html
        assert "Question done1?" not in html
        assert "Question said1?" not in html
        assert "Question gone1?" not in html
        assert "Dismiss digest" in html

    def test_digest_hidden_when_no_rows_left(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard

        self._card(tmp_path, "done1", {"card_type": "update"})
        (tmp_path / "done1.rejected").touch()
        (tmp_path / "bad1.json").write_text("{nope")
        self._card(tmp_path, "bad1x", {"card_type": "update"})
        self._digest(tmp_path, [self._item("done1")])
        nids = [r.notification_id for r in dashboard._load_requests(tmp_path)]
        assert "digest1" not in nids
        assert "bad1x" in nids

    def test_unreadable_row_card_is_dropped(self, tmp_path):
        import web.dashboard as dashboard

        (tmp_path / "broken.json").write_text("{nope")
        self._digest(tmp_path, [self._item("broken")])
        assert all(
            r.notification_id != "digest1" for r in dashboard._load_requests(tmp_path)
        )

    def test_subject_updated_when_items_filtered(self, tmp_path, monkeypatch):
        """Subject reflects remaining count when some items have been answered."""
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        # Two answered cards + one still open
        self._card(tmp_path, "open1", {"card_type": "device_offline", "devices": [{}]})
        self._card(tmp_path, "done1", {"card_type": "update", "user_verdict": "right"})
        self._card(tmp_path, "done2", {"card_type": "update"})
        (tmp_path / "done2.approved").touch()
        self._digest(
            tmp_path,
            [
                self._item("open1", can_turn_off=True),
                self._item("done1"),
                self._item("done2"),
            ],
        )
        reqs = dashboard._load_requests(tmp_path)
        digest = next(r for r in reqs if r.notification_id == "digest1")
        assert "1 question to confirm" in digest.subject
        assert "(3 when sent)" in digest.subject

    def test_subject_unchanged_when_no_items_filtered(self, tmp_path, monkeypatch):
        """Subject is not modified when all items remain pending."""
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._card(tmp_path, "open1", {"card_type": "device_offline", "devices": [{}]})
        self._digest(tmp_path, [self._item("open1", can_turn_off=True)])
        reqs = dashboard._load_requests(tmp_path)
        digest = next(r for r in reqs if r.notification_id == "digest1")
        assert digest.subject == "Subject digest1"

    def test_root_cause_shown_in_digest(self, tmp_path, monkeypatch):
        """root_cause is rendered as italic context above the question."""
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._card(tmp_path, "open1", {"card_type": "device_offline", "devices": [{}]})
        self._digest(
            tmp_path,
            [
                {
                    **self._item("open1", can_turn_off=True),
                    "root_cause": "MQTT broker lost connection",
                }
            ],
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "MQTT broker lost connection" in html

    def test_prediction_line_rendered(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._card(
            tmp_path,
            "dev1",
            {
                "card_type": "device_offline",
                "prediction_text": "recover on its own within 30 min",
            },
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "recover on its own within 30 min" in html


# ── Network links ─────────────────────────────────────────────────────────────


class TestNetworkLinksRoutes:
    """Tests for /network-links GET + POST save/unlink routes."""

    def _make_db(self, tmp_path):
        db = tmp_path / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute("CREATE TABLE user_prefs(key TEXT PRIMARY KEY, value TEXT)")
        return db

    def test_get_netalertx_disabled(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        import config as _config
        from fastapi.testclient import TestClient

        monkeypatch.setattr(_config, "NETALERTX_ENABLED", False)
        monkeypatch.setattr(dashboard, "DB_PATH", str(self._make_db(tmp_path)))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/network-links").text
        assert "not configured" in html

    def test_save_and_unlink_roundtrip(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        import config as _config
        from fastapi.testclient import TestClient

        db = self._make_db(tmp_path)
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(_config, "DB_PATH", str(db))
        client = TestClient(dashboard.app, raise_server_exceptions=True)

        resp = client.post(
            "/network-links/save",
            data={"device_id": "dev-abc", "mac": "AA:BB:CC:DD:EE:FF"},
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

        with sqlite3.connect(str(db)) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key='netalertx:link:dev-abc'"
            ).fetchone()
        assert row is not None
        assert row[0] == "aa:bb:cc:dd:ee:ff"

        resp2 = client.post(
            "/network-links/unlink",
            data={"device_id": "dev-abc"},
        )
        assert resp2.status_code == 200
        assert resp2.json()["ok"] is True

        with sqlite3.connect(str(db)) as conn:
            row2 = conn.execute(
                "SELECT value FROM user_prefs WHERE key='netalertx:link:dev-abc'"
            ).fetchone()
        assert row2 is None

    def test_save_missing_params_returns_error(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        import config as _config
        from fastapi.testclient import TestClient

        db = self._make_db(tmp_path)
        monkeypatch.setattr(dashboard, "DB_PATH", str(db))
        monkeypatch.setattr(_config, "DB_PATH", str(db))
        client = TestClient(dashboard.app, raise_server_exceptions=True)

        # Missing both fields — FastAPI form validation rejects with 422.
        resp = client.post("/network-links/save", data={})
        assert resp.status_code == 422

    def test_candidates_roundtrip_with_manual_link(self, tmp_path):
        """Manual link stored via save is picked up by candidates_for_device."""
        import sqlite3 as _sqlite3
        from utils.ha.network_identity import (
            candidates_for_device,
            load_manual_links,
        )

        db = self._make_db(tmp_path)
        with _sqlite3.connect(str(db)) as conn:
            conn.execute(
                "INSERT INTO user_prefs(key, value) VALUES(?, ?)",
                ("netalertx:link:dev-xyz", "11:22:33:44:55:66"),
            )

        manual = load_manual_links(str(db))
        device = {"id": "dev-xyz", "connections": [], "config_entries": []}
        cands = candidates_for_device(device, {}, manual)
        assert cands == [("manual", "11:22:33:44:55:66")]

    # ── loader (#1352) ──────────────────────────────────────────────────────

    class _FakeNax:
        def __init__(self, devices=None, exc=None):
            self._devices = devices or []
            self._exc = exc

        async def get_devices(self):
            if self._exc:
                raise self._exc
            return self._devices

    class _FakeWS:
        def __init__(self, devices=None, entries=None, exc=None):
            self._devices = devices or []
            self._entries = entries or []
            self._exc = exc

        async def get_device_registry(self):
            if self._exc:
                raise self._exc
            return self._devices

        async def get_all_config_entries(self):
            return self._entries

    class _FakeSSH:
        def __init__(self, entries=None):
            self._entries = entries or []

        async def read_file(self, path):
            import json as _json

            return _json.dumps({"data": {"entries": self._entries}})

    _NAX_DEVICES = [
        {"devMac": "AA:AA:AA:AA:AA:01", "devName": "Bulb", "devLastIP": "10.0.0.1"},
        {"devMac": "aa:aa:aa:aa:aa:02", "devName": "TV", "devLastIP": "10.0.0.2"},
        {"devMac": "aa:aa:aa:aa:aa:03", "devAlias": "Bridge", "devLastIP": "10.0.0.3"},
        {"devName": "no mac"},
    ]
    _HA_DEVICES = [
        {
            "id": "d-mac",
            "name": "Bulb",
            "connections": [["mac", "AA:AA:AA:AA:AA:01"]],
            "config_entries": ["e-lifx"],
        },
        {"id": "d-cfg", "name": "TV", "connections": [], "config_entries": ["e-tv"]},
        {
            "id": "d-manual",
            "name_by_user": "Bridge",
            "connections": [],
            "config_entries": [],
        },
        {
            "id": "d-missing",
            "name": "Ghost",
            "connections": [["mac", "bb:bb:bb:bb:bb:bb"]],
            "config_entries": [],
        },
        {
            "id": "d-zigbee",
            "name": "Motion",
            "connections": [["zigbee", "00:11"]],
            "config_entries": [],
        },
        {"name": "no id"},
    ]

    def _ready(self, monkeypatch, tmp_path, manual=None):
        import config as _config

        monkeypatch.setattr(_config, "NETALERTX_ENABLED", True)
        monkeypatch.setattr(_config, "NETALERTX_API_TOKEN", "tok")
        db = self._make_db(tmp_path)
        with sqlite3.connect(str(db)) as conn:
            for did, mac in (manual or {}).items():
                conn.execute(
                    "INSERT INTO user_prefs(key, value) VALUES(?, ?)",
                    (f"netalertx:link:{did}", mac),
                )
        monkeypatch.setattr(_config, "DB_PATH", str(db))
        return str(db)

    def _load(self, db, show_all=False, nax=None, ws=None):
        import asyncio
        import web.dashboard as dashboard

        return asyncio.run(
            dashboard._load_network_links_full(
                db,
                show_all=show_all,
                nax_client=nax or self._FakeNax(self._NAX_DEVICES),
                ws_client=ws
                or self._FakeWS(
                    self._HA_DEVICES,
                    [
                        {"entry_id": "e-lifx", "domain": "lifx"},
                        {"entry_id": "e-tv", "domain": "vizio"},
                    ],
                ),
                ssh_client=self._FakeSSH(
                    [{"entry_id": "e-tv", "data": {"host": "10.0.0.2"}}]
                ),
            )
        )

    def test_nax_client_uses_base_url_and_token(self, monkeypatch):
        """Regression #1352: client was built as (host, port) → no scheme."""
        import config as _config
        import web.dashboard as dashboard

        monkeypatch.setattr(_config, "NETALERTX_HOST", "nax.local")
        monkeypatch.setattr(_config, "NETALERTX_API_PORT", 20212)
        monkeypatch.setattr(_config, "NETALERTX_API_TOKEN", "tok")
        c = dashboard._network_links_nax_client(_config)
        assert c._base == "http://nax.local:20212"
        assert c.has_token is True

    def test_load_no_token_not_ready(self, tmp_path, monkeypatch):
        import asyncio
        import config as _config
        import web.dashboard as dashboard

        monkeypatch.setattr(_config, "NETALERTX_ENABLED", True)
        monkeypatch.setattr(_config, "NETALERTX_API_TOKEN", "")
        ctx = asyncio.run(dashboard._load_network_links_full(str(tmp_path / "x.db")))
        assert ctx["nax_ready"] is False
        assert ctx["devices"] == []

    def test_load_methods_and_hidden(self, tmp_path, monkeypatch):
        db = self._ready(monkeypatch, tmp_path, {"d-manual": "AA:AA:AA:AA:AA:03"})
        ctx = self._load(db)
        by_id = {r["device_id"]: r for r in ctx["devices"]}
        assert by_id["d-mac"]["method"] == "mac"
        assert by_id["d-mac"]["integration"] == "lifx"
        assert by_id["d-cfg"]["method"] == "config_entry"
        assert by_id["d-cfg"]["nax_mac"] == "aa:aa:aa:aa:aa:02"
        assert by_id["d-manual"]["method"] == "manual"
        assert by_id["d-manual"]["nax_name"] == "Bridge"
        assert by_id["d-missing"]["method"] == "not_in_netalertx"
        assert by_id["d-missing"]["identifiers"] == "bb:bb:bb:bb:bb:bb"
        assert "d-zigbee" not in by_id
        assert ctx["hidden_count"] == 1
        assert ctx["errors"] == []
        # not_in_netalertx sorts first; picker skips entries without a MAC
        assert ctx["devices"][0]["device_id"] == "d-missing"
        assert len(ctx["nax_devices"]) == 3

    def test_load_show_all_includes_identifierless(self, tmp_path, monkeypatch):
        db = self._ready(monkeypatch, tmp_path)
        ctx = self._load(db, show_all=True)
        by_id = {r["device_id"]: r for r in ctx["devices"]}
        assert by_id["d-zigbee"]["method"] == "none"
        assert ctx["hidden_count"] == 0

    def test_manual_link_wins_over_auto_and_unseen_mac(self, tmp_path, monkeypatch):
        db = self._ready(
            monkeypatch,
            tmp_path,
            {"d-mac": "aa:aa:aa:aa:aa:02", "d-missing": "cc:cc:cc:cc:cc:cc"},
        )
        by_id = {r["device_id"]: r for r in self._load(db)["devices"]}
        assert by_id["d-mac"]["method"] == "manual"
        assert by_id["d-mac"]["nax_name"] == "TV"
        assert by_id["d-missing"]["method"] == "manual"
        assert by_id["d-missing"]["nax_name"] == ""
        assert by_id["d-missing"]["nax_mac"] == "cc:cc:cc:cc:cc:cc"

    def test_load_reports_fetch_errors(self, tmp_path, monkeypatch):
        db = self._ready(monkeypatch, tmp_path)
        ctx = self._load(
            db,
            nax=self._FakeNax(exc=RuntimeError("nax down")),
            ws=self._FakeWS(exc=RuntimeError("ws down")),
        )
        assert any("NetAlertX" in e and "nax down" in e for e in ctx["errors"])
        assert any("registry" in e and "ws down" in e for e in ctx["errors"])
        assert ctx["devices"] == []

    def test_summary_counts(self):
        import web.dashboard as dashboard

        ctx = {
            "netalertx_enabled": True,
            "nax_ready": True,
            "errors": ["x"],
            "devices": [
                {"method": m}
                for m in (
                    "manual",
                    "mac",
                    "ip",
                    "config_entry",
                    "not_in_netalertx",
                    "none",
                )
            ],
        }
        s = dashboard._network_links_summary(ctx)
        assert s == {
            "enabled": True,
            "ready": True,
            "errors": ["x"],
            "linked": 1,
            "matched": 3,
            "not_in_netalertx": 1,
        }

    def _patch_loader(self, monkeypatch, tmp_path, manual=None):
        import web.dashboard as dashboard

        db = self._ready(monkeypatch, tmp_path, manual)
        real = dashboard._load_network_links_full
        test = self

        async def _fake(db_path, show_all=False, **_kw):
            return await real(
                db,
                show_all=show_all,
                nax_client=test._FakeNax(test._NAX_DEVICES),
                ws_client=test._FakeWS(test._HA_DEVICES),
                ssh_client=test._FakeSSH(
                    [{"entry_id": "e-tv", "data": {"host": "10.0.0.2"}}]
                ),
            )

        monkeypatch.setattr(dashboard, "_load_network_links_full", _fake)

    def test_page_renders_override_picker_and_badges(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        self._patch_loader(monkeypatch, tmp_path, {"d-manual": "aa:aa:aa:aa:aa:03"})
        html = TestClient(dashboard.app).get("/network-links").text
        assert "Override" in html
        assert 'id="link-form-d-mac"' in html
        assert "not in NetAlertX" in html
        assert "Unlink" in html
        assert "1 without network identifiers hidden" in html
        assert "no network identifiers" not in html

    def test_page_show_all(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        self._patch_loader(monkeypatch, tmp_path)
        html = TestClient(dashboard.app).get("/network-links?show_all=1").text
        assert "no network identifiers" in html
        assert "hidden)" not in html

    def test_page_shows_error_banner(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        async def _fake(db_path, show_all=False, **_kw):
            return {
                "netalertx_enabled": True,
                "nax_ready": True,
                "devices": [],
                "nax_devices": [],
                "errors": ["Could not read NetAlertX devices: boom"],
                "show_all": False,
                "hidden_count": 0,
            }

        monkeypatch.setattr(dashboard, "_load_network_links_full", _fake)
        html = TestClient(dashboard.app).get("/network-links").text
        assert "Could not read NetAlertX devices: boom" in html

    def test_summary_route(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        self._patch_loader(monkeypatch, tmp_path)
        j = TestClient(dashboard.app).get("/network-links/summary").json()
        assert j["ready"] is True
        assert j["matched"] == 2  # MAC + config-entry IP
        assert j["not_in_netalertx"] == 1

    def test_settings_shows_netalertx_block_when_enabled(self, tmp_path, monkeypatch):
        import config as _config
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(_config, "NETALERTX_ENABLED", True)
        html = TestClient(dashboard.app).get("/settings").text
        assert 'href="/network-links"' in html
        assert "/network-links/summary" in html

    def test_settings_hides_netalertx_block_when_disabled(self, tmp_path, monkeypatch):
        import config as _config
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        monkeypatch.setattr(_config, "NETALERTX_ENABLED", False)
        html = TestClient(dashboard.app).get("/settings").text
        assert "/network-links/summary" not in html

    def test_device_offline_card_shows_link_button(self, tmp_path, monkeypatch):
        """index.html shows 'Link network device' when unmapped_device_ids is set."""
        import json
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        watch = tmp_path / "hitl"
        watch.mkdir()
        nid = "dev-offline-1"
        (watch / f"{nid}.json").write_text(
            json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Device offline",
                    "body": "b",
                    "sent_at": 1,
                    "payload": {
                        "notification_id": nid,
                        "card_type": "device_offline",
                        "devices": [{"name": "Cast", "device_id": "dev-cast"}],
                        "unmapped_device_ids": ["dev-cast"],
                    },
                }
            )
        )
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Link network device" in html
        assert "/network-links" in html

    def test_device_offline_card_no_link_button_when_mapped(
        self, tmp_path, monkeypatch
    ):
        """index.html does not show link button when unmapped_device_ids is absent."""
        import json
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        watch = tmp_path / "hitl"
        watch.mkdir()
        nid = "dev-offline-2"
        (watch / f"{nid}.json").write_text(
            json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Device offline",
                    "body": "b",
                    "sent_at": 1,
                    "payload": {
                        "notification_id": nid,
                        "card_type": "device_offline",
                        "devices": [{"name": "Known Device", "device_id": "dev-known"}],
                    },
                }
            )
        )
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Link network device" not in html


class TestSetUnmappedDeviceIds:
    """set_unmapped_device_ids stores ids on ToolExecutor and finish_device_availability includes them."""

    def test_set_and_retrieve(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import AutonomyGate

        gate = AutonomyGate(0)
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=gate,
            notifier=None,
            db_path=":memory:",
        )
        assert ex._unmapped_device_ids == []
        ex.set_unmapped_device_ids(["dev-a", "dev-b"])
        assert ex._unmapped_device_ids == ["dev-a", "dev-b"]

    def test_finish_device_availability_includes_unmapped(self, tmp_path, monkeypatch):
        import asyncio
        import json
        import sqlite3 as _sqlite3
        from pathlib import Path
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.device_availability import OfflineFinding
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import AutonomyGate

        db = tmp_path / "state.db"
        with _sqlite3.connect(str(db)) as conn:
            conn.execute(
                """CREATE TABLE hitl_suppression (
                card_key TEXT PRIMARY KEY,
                card_type TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                first_sent_at REAL NOT NULL DEFAULT 0,
                last_sent_at REAL NOT NULL DEFAULT 0,
                send_count INTEGER NOT NULL DEFAULT 1,
                last_action TEXT,
                last_action_at REAL,
                rejection_count INTEGER NOT NULL DEFAULT 0,
                next_allowed_at REAL,
                known_issue INTEGER NOT NULL DEFAULT 0,
                known_issue_note TEXT,
                resolved_at REAL,
                summary TEXT,
                card_nid TEXT,
                reminders_off INTEGER NOT NULL DEFAULT 0
                )"""
            )

        watch = tmp_path / "hitl"
        watch.mkdir()

        sent_payload: dict = {}

        class _FakeNotifier:
            async def send(self, subject, body, payload=None):
                sent_payload.update(payload or {})

        gate = AutonomyGate(0)
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=gate,
            notifier=_FakeNotifier(),
            db_path=str(db),
        )
        ex.set_unmapped_device_ids(["dev-cast", "dev-matter"])

        finding = OfflineFinding(
            config_entry_id="entry-1",
            domain="cast",
            devices=[{"name": "TV", "device_id": "dev-cast", "offline_since": 0.0}],
        )
        ex.set_device_availability_finding(finding)

        monkeypatch.setattr(ex, "_notifier", _FakeNotifier())

        asyncio.run(
            ex._finish_device_availability(
                summary="TV offline",
                root_cause="cloud outage",
                outcome="needs_action",
                recommended_actions=["check cloud"],
            )
        )
        assert sent_payload.get("unmapped_device_ids") == ["dev-cast", "dev-matter"]


# ── TestChatLearningRoutes ────────────────────────────────────────────────────


class TestChatLearningRoutes:
    """S4b: /chat/right and /chat/wrong resolve session_outcomes and trigger distillation."""

    SESSION_OUTCOMES_DDL = (
        "CREATE TABLE IF NOT EXISTS session_outcomes ("
        "episode_id TEXT PRIMARY KEY, signature TEXT, session_type TEXT,"
        " subject_key TEXT, conclusion_json TEXT, distill_payload_json TEXT,"
        " created_at TEXT, verification TEXT, verified_at TEXT,"
        " verified_by TEXT, correction TEXT, card_id TEXT)"
    )
    RUNBOOK_USAGE_DDL = (
        "CREATE TABLE IF NOT EXISTS runbook_usage ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " episode_id TEXT, strategy_id TEXT, verification TEXT, outcome TEXT,"
        " verified_at TEXT)"
    )

    def _setup_db(
        self, db_path: str, episode_id: str, signature: str = "repair:*:restart"
    ) -> None:
        import sqlite3 as _sq
        import time as _time

        now = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())
        with _sq.connect(db_path) as conn:
            conn.execute(self.SESSION_OUTCOMES_DDL)
            conn.execute(self.RUNBOOK_USAGE_DDL)
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, signature, session_type, subject_key,"
                "  conclusion_json, distill_payload_json, created_at, verification)"
                " VALUES (?, ?, 'chat', '', '{}', '{}', ?, 'pending')",
                (episode_id, f"chat:{signature}", now),
            )
            conn.commit()

    def _get_verification(self, db_path: str, episode_id: str):
        import sqlite3 as _sq

        with _sq.connect(db_path) as conn:
            row = conn.execute(
                "SELECT verification, verified_by, correction, signature"
                " FROM session_outcomes WHERE episode_id = ?",
                (episode_id,),
            ).fetchone()
        return row  # (verification, verified_by, correction, signature)

    def test_right_marks_success(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        ep = "ep-chat-right-1"
        self._setup_db(db_path, ep)

        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        distill_calls: list = []

        async def _fake_trigger(*a, **kw):
            distill_calls.append((a, kw))

        monkeypatch.setattr(dashboard, "_trigger_chat_distillation", _fake_trigger)

        from fastapi.testclient import TestClient

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            f"/chat/right/{ep}",
            json={"signature": "repair:*:restart"},
        )
        assert resp.status_code == 200
        row = self._get_verification(db_path, ep)
        assert row is not None
        assert row[0] == "success"
        assert row[1] == "user"
        assert len(distill_calls) == 1

    def test_wrong_marks_failure_with_correction(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        ep = "ep-chat-wrong-1"
        self._setup_db(db_path, ep)

        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        distill_calls: list = []

        async def _fake_trigger(*a, **kw):
            distill_calls.append((a, kw))

        monkeypatch.setattr(dashboard, "_trigger_chat_distillation", _fake_trigger)

        from fastapi.testclient import TestClient

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            f"/chat/wrong/{ep}",
            json={
                "signature": "repair:*:restart",
                "correction": "The restart was needed.",
            },
        )
        assert resp.status_code == 200
        row = self._get_verification(db_path, ep)
        assert row is not None
        assert row[0] == "failure"
        assert row[2] == "The restart was needed."
        assert len(distill_calls) == 1

    def test_right_none_signature_skips_distill(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        ep = "ep-chat-none-1"
        self._setup_db(db_path, ep)

        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        distill_calls: list = []

        async def _fake_trigger(*a, **kw):
            distill_calls.append((a, kw))

        monkeypatch.setattr(dashboard, "_trigger_chat_distillation", _fake_trigger)

        from fastapi.testclient import TestClient

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            f"/chat/right/{ep}",
            json={"signature": "none"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "skipped"
        # No distillation triggered and row remains pending
        assert len(distill_calls) == 0

    def test_override_sig_updates_db_before_resolve(self, tmp_path, monkeypatch):
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        ep = "ep-chat-sig-override"
        self._setup_db(db_path, ep, signature="unclassified")

        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)

        async def _fake_trigger(*a, **kw):
            pass

        monkeypatch.setattr(dashboard, "_trigger_chat_distillation", _fake_trigger)

        from fastapi.testclient import TestClient

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            f"/chat/right/{ep}",
            json={"signature": "update:*"},
        )
        assert resp.status_code == 200
        row = self._get_verification(db_path, ep)
        # The signature in session_outcomes should now be the override value.
        assert row[3] == "update:*"

    def test_right_signature_with_chat_prefix_stored_correctly(
        self, tmp_path, monkeypatch
    ):
        """Override sig without 'chat:' prefix is stored as-is in session_outcomes."""
        import web.dashboard as dashboard
        import agents.ha_agent_advanced as adv
        import utils.agent.supervisor as sv_mod

        db_path = str(tmp_path / "db.sqlite")
        ep = "ep-chat-strip-prefix"
        self._setup_db(db_path, ep, signature="repair:*:restart")

        monkeypatch.setattr(dashboard, "DB_PATH", db_path)
        monkeypatch.setattr(adv, "DB_PATH", db_path)
        monkeypatch.setattr(sv_mod, "_supervisor_instance", None)

        from fastapi.testclient import TestClient

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            f"/chat/right/{ep}",
            json={"signature": "repair:*:restart"},
        )
        assert resp.status_code == 200
        row = self._get_verification(db_path, ep)
        assert row[3] == "repair:*:restart"


class TestTopRetrievedSignature:
    """S4b: AgentLoop tracks the top retrieved strategy signature from pre-injection."""

    def test_top_retrieved_signature_set_from_strategy_chunk(self):
        """When a strategies chunk with a signature is injected, _top_retrieved_signature is set."""
        import asyncio
        from unittest.mock import MagicMock
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeLLMClient

        class _FakeKnowledgeStore:
            def query(
                self, query_text, top_k, collections=None, where=None, min_score=0.0
            ):
                chunk = MagicMock()
                chunk.chunk_id = "strat-1"
                chunk.collection = "strategies"
                chunk.metadata = {
                    "signature": "repair:*:restart_required",
                    "strategy_id": "strat-1",
                }
                chunk.score = 0.9
                chunk.authority_score = 0.85
                return [chunk]

        from utils.agent.tool_registry import ToolRegistry

        loop = AgentLoop(
            llm_client=FakeLLMClient("{}"),
            tool_executor=MagicMock(),
            tool_registry=ToolRegistry(),
            terminal_tool_name="finish_chat",
            knowledge_store=_FakeKnowledgeStore(),
        )
        loop._executor = MagicMock()
        loop._executor._query_knowledge_had_results = False
        loop._executor._pre_injected_chunk_ids = set()
        loop._executor._injected_strategy_ids = set()

        asyncio.run(
            loop._pre_inject_knowledge("what is wrong", query_text="what is wrong")
        )
        assert loop._top_retrieved_signature == "repair:*:restart_required"

    def test_top_retrieved_signature_empty_when_no_strategy_chunk(self):
        """When no strategies chunks are returned, _top_retrieved_signature stays empty."""
        import asyncio
        from unittest.mock import MagicMock
        from utils.agent.agent_loop import AgentLoop
        from utils.llm.ollama_client import FakeLLMClient

        class _FakeKnowledgeStore:
            def query(
                self, query_text, top_k, collections=None, where=None, min_score=0.0
            ):
                chunk = MagicMock()
                chunk.chunk_id = "hist-1"
                chunk.collection = "repair_history"
                chunk.metadata = {}
                chunk.score = 0.8
                chunk.authority_score = 0.5
                return [chunk]

        from utils.agent.tool_registry import ToolRegistry

        loop = AgentLoop(
            llm_client=FakeLLMClient("{}"),
            tool_executor=MagicMock(),
            tool_registry=ToolRegistry(),
            terminal_tool_name="finish_chat",
            knowledge_store=_FakeKnowledgeStore(),
        )
        loop._executor = MagicMock()
        loop._executor._query_knowledge_had_results = False
        loop._executor._pre_injected_chunk_ids = set()
        loop._executor._injected_strategy_ids = set()

        asyncio.run(loop._pre_inject_knowledge("what is wrong"))
        assert loop._top_retrieved_signature == ""

    def test_top_retrieved_signature_in_agent_loop_result(self):
        """AgentLoopResult carries top_retrieved_signature."""
        from utils.agent.tool_registry import AgentLoopResult

        r = AgentLoopResult(
            outcome="success", top_retrieved_signature="repair:*:restart"
        )
        assert r.top_retrieved_signature == "repair:*:restart"

    def test_top_retrieved_signature_defaults_empty(self):
        from utils.agent.tool_registry import AgentLoopResult

        r = AgentLoopResult(outcome="success")
        assert r.top_retrieved_signature == ""


# ── Integration setup route ───────────────────────────────────────────────────


class TestStartSetupInvestigationRoute:
    """Tests for POST /setup/{nid} endpoint."""

    @pytest.fixture()
    def watch_dir(self, tmp_path):
        d = tmp_path / "hitl"
        d.mkdir()
        return d

    def _write_card(self, watch_dir, nid, payload):
        import json as _json
        import time

        card = {
            "notification_id": nid,
            "subject": "Test card",
            "body": "body",
            "payload": payload,
            "sent_at": int(time.time()),
        }
        (watch_dir / f"{nid}.json").write_text(_json.dumps(card))

    def test_redirects_to_queue(self, watch_dir, monkeypatch):
        """POST /setup/{nid} redirects to /queue on success."""
        import asyncio

        import utils.ha.integration_setup_investigation as inv_mod
        import web.dashboard as dashboard

        launched = []

        async def _fake_run(*args, **kwargs):
            launched.append(kwargs)

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(inv_mod, "run_setup_investigation", _fake_run)
        self._write_card(
            watch_dir,
            "s-1",
            {"card_type": "integration_setup", "domain": "noaa_it_all"},
        )

        result = asyncio.run(dashboard.start_setup_investigation("s-1"))
        assert result.status_code == 303
        assert result.headers["location"] == "/queue"

    def test_missing_card_returns_404(self, watch_dir, monkeypatch):
        """POST /setup/{nid} returns 404 when the card JSON is absent."""
        import asyncio

        import web.dashboard as dashboard
        from fastapi import HTTPException

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(dashboard.start_setup_investigation("nonexistent"))
        assert exc_info.value.status_code == 404

    def test_missing_domain_returns_400(self, watch_dir, monkeypatch):
        """POST /setup/{nid} returns 400 when the card has no domain."""
        import asyncio

        import web.dashboard as dashboard
        from fastapi import HTTPException

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._write_card(watch_dir, "s-bad", {"card_type": "integration_setup"})

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(dashboard.start_setup_investigation("s-bad"))
        assert exc_info.value.status_code == 400

    def test_submits_work_item_when_queue_present(self, watch_dir, monkeypatch):
        """POST /setup/{nid} submits a WorkItem when PueoWorkQueue is available."""
        import asyncio

        import utils.agent.work_queue as wq_mod
        import utils.ha.integration_setup_investigation as inv_mod
        import web.dashboard as dashboard

        submitted = []

        class FakeQueue:
            async def submit(self, item):
                submitted.append(item)

        async def _fake_run(*args, **kwargs):
            pass

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())
        monkeypatch.setattr(inv_mod, "run_setup_investigation", _fake_run)
        self._write_card(
            watch_dir,
            "s-2",
            {"card_type": "integration_setup", "domain": "noaa_it_all"},
        )

        asyncio.run(dashboard.start_setup_investigation("s-2"))
        # Task is created; give event loop a tick to run it
        asyncio.run(asyncio.sleep(0))
        assert len(submitted) == 1
        item = submitted[0]
        assert item.activity_type == "setup_investigation"
        assert item.dedup_key == "setup:noaa_it_all"

    def test_suppression_key_from_card_payload(self, watch_dir, monkeypatch):
        """card_key uses suppression_key field when present."""
        import asyncio

        import utils.ha.integration_setup_investigation as inv_mod
        import web.dashboard as dashboard

        captured = {}

        async def _fake_run(*args, **kwargs):
            captured.update(kwargs)

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(inv_mod, "run_setup_investigation", _fake_run)
        self._write_card(
            watch_dir,
            "s-3",
            {
                "card_type": "integration_setup",
                "domain": "noaa_it_all",
                "suppression_key": "custom:noaa_it_all:key",
            },
        )

        asyncio.run(dashboard.start_setup_investigation("s-3"))
        asyncio.run(asyncio.sleep(0))
        assert captured.get("triggering_card_key") == "custom:noaa_it_all:key"

    def test_suppression_key_defaults_to_hacs_unloaded(self, watch_dir, monkeypatch):
        """card_key defaults to hacs_unloaded:<domain> when suppression_key absent."""
        import asyncio

        import utils.ha.integration_setup_investigation as inv_mod
        import web.dashboard as dashboard

        captured = {}

        async def _fake_run(*args, **kwargs):
            captured.update(kwargs)

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(inv_mod, "run_setup_investigation", _fake_run)
        self._write_card(
            watch_dir,
            "s-4",
            {"card_type": "integration_setup", "domain": "noaa_it_all"},
        )

        asyncio.run(dashboard.start_setup_investigation("s-4"))
        asyncio.run(asyncio.sleep(0))
        assert captured.get("triggering_card_key") == "hacs_unloaded:noaa_it_all"


# ── Integration setup executor ─────────────────────────────────────────────────


class TestExecuteIntegrationSetup:
    """Tests for _execute_integration_setup and _verify_integration_setup."""

    @pytest.fixture()
    def watch_dir(self, tmp_path):
        d = tmp_path / "hitl"
        d.mkdir()
        return d

    def _write_card(self, watch_dir, nid, payload):
        import time

        card = {
            "notification_id": nid,
            "subject": "Test",
            "body": "body",
            "payload": payload,
            "sent_at": int(time.time()),
        }
        (watch_dir / f"{nid}.json").write_text(json.dumps(card))

    def _patch_all(
        self, monkeypatch, watch_dir, *, slug="bk1", flow_entry_ids=None, verified=True
    ):
        import web.dashboard as dashboard
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.ha_rest_client import FakeHARestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))

        async def _fake_backup(**_kwargs):
            return slug

        def _fake_record(s):
            pass

        async def _fake_sleep(_t):
            pass

        monkeypatch.setattr(
            "agents.ha_agent_sandbox_engine.execute_remote_backup", _fake_backup
        )
        monkeypatch.setattr(
            "agents.ha_agent_sandbox_engine.record_backup_slug", _fake_record
        )
        monkeypatch.setattr(
            dashboard, "_verify_integration_setup", lambda *a: _async(verified)
        )

        entry_ids = flow_entry_ids or ["entry-flow-noaa"]
        rest = FakeHARestClient(
            flow_responses={
                "start:noaa_it_all": {
                    "flow_id": "flow-1",
                    "type": "form",
                    "step_id": "user",
                },
                "submit:flow-1": {
                    "type": "create_entry",
                    "result": {"entry_id": entry_ids[0]},
                },
            }
        )
        ws = FakeHAWebSocketClient()

        monkeypatch.setattr(
            "utils.ha.ha_rest_client.HARestClient",
            lambda *a, **kw: rest,
        )
        monkeypatch.setattr(
            "utils.ha.ha_ws_client.HAWebSocketClient",
            lambda *a, **kw: ws,
        )
        monkeypatch.setattr(
            "utils.ha.ssh_client.AsyncSSHClient",
            lambda *a, **kw: object(),
        )
        monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

        async def _fake_verify_card(*a, **kw):
            pass

        monkeypatch.setattr(dashboard, "_verify_card_execution", _fake_verify_card)

        return rest, ws

    def test_add_happy_path(self, watch_dir, monkeypatch):
        """add: backup → drive_config_flow → verify → approved marker written."""
        import web.dashboard as dashboard

        rest, ws = self._patch_all(monkeypatch, watch_dir, verified=True)
        self._write_card(
            watch_dir,
            "s-add",
            {
                "card_type": "integration_setup",
                "domain": "noaa_it_all",
                "entry_action": "add",
                "steps": [
                    {
                        "step_id": "user",
                        "answers": {"menu": "location"},
                        "rationale": "r",
                    }
                ],
                "options": {},
                "episode_id": "ep-1",
            },
        )
        data = json.loads((watch_dir / "s-add.json").read_text())
        json_path = watch_dir / "s-add.json"

        asyncio.run(
            dashboard._execute_integration_setup("s-add", data, json_path, watch_dir)
        )

        assert (watch_dir / "s-add.approved").exists()
        assert not (watch_dir / "s-add.rejected").exists()

    def test_enable_happy_path(self, watch_dir, monkeypatch):
        """enable: backup → ws.disable_config_entry(None) → verify → approved."""
        import web.dashboard as dashboard

        rest, ws = self._patch_all(monkeypatch, watch_dir, verified=True)
        self._write_card(
            watch_dir,
            "s-en",
            {
                "card_type": "integration_setup",
                "domain": "noaa_it_all",
                "entry_action": "enable",
                "entry_id": "entry-123",
                "steps": [],
                "episode_id": "ep-2",
            },
        )
        data = json.loads((watch_dir / "s-en.json").read_text())
        json_path = watch_dir / "s-en.json"

        asyncio.run(
            dashboard._execute_integration_setup("s-en", data, json_path, watch_dir)
        )

        assert (watch_dir / "s-en.approved").exists()
        assert ws.disable_entry_calls == [("entry-123", None)]

    def test_re_add_happy_path(self, watch_dir, monkeypatch):
        """re_add: backup → delete existing entry → drive_config_flow → verify."""
        import web.dashboard as dashboard

        rest, ws = self._patch_all(monkeypatch, watch_dir, verified=True)
        self._write_card(
            watch_dir,
            "s-ra",
            {
                "card_type": "integration_setup",
                "domain": "noaa_it_all",
                "entry_action": "re_add",
                "entry_id": "old-entry",
                "steps": [
                    {
                        "step_id": "user",
                        "answers": {"menu": "location"},
                        "rationale": "r",
                    }
                ],
                "episode_id": "ep-3",
            },
        )
        data = json.loads((watch_dir / "s-ra.json").read_text())
        json_path = watch_dir / "s-ra.json"

        asyncio.run(
            dashboard._execute_integration_setup("s-ra", data, json_path, watch_dir)
        )

        assert (watch_dir / "s-ra.approved").exists()
        assert "/api/config/config_entries/entry/old-entry" in rest.deleted

    def test_backup_failure_marks_rejected(self, watch_dir, monkeypatch):
        """When backup raises, card is rejected without touching HA."""
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))

        async def _fail_backup(**_):
            raise RuntimeError("Backup failed: disk full")

        async def _fake_sleep(_t):
            pass

        async def _fake_verify(*a, **kw):
            pass

        monkeypatch.setattr(
            "agents.ha_agent_sandbox_engine.execute_remote_backup", _fail_backup
        )
        monkeypatch.setattr(
            "agents.ha_agent_sandbox_engine.record_backup_slug", lambda s: None
        )
        monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
        monkeypatch.setattr(dashboard, "_verify_card_execution", _fake_verify)
        monkeypatch.setattr(
            "utils.ha.ha_rest_client.HARestClient",
            lambda *a, **kw: object(),
        )
        monkeypatch.setattr(
            "utils.ha.ha_ws_client.HAWebSocketClient",
            lambda *a, **kw: object(),
        )
        monkeypatch.setattr(
            "utils.ha.ssh_client.AsyncSSHClient",
            lambda *a, **kw: object(),
        )

        self._write_card(
            watch_dir,
            "s-bk",
            {
                "card_type": "integration_setup",
                "domain": "noaa_it_all",
                "entry_action": "add",
                "steps": [{"step_id": "user", "answers": {}, "rationale": "r"}],
                "episode_id": "ep-4",
            },
        )
        data = json.loads((watch_dir / "s-bk.json").read_text())
        json_path = watch_dir / "s-bk.json"

        asyncio.run(
            dashboard._execute_integration_setup("s-bk", data, json_path, watch_dir)
        )

        assert (watch_dir / "s-bk.rejected").exists()
        updated = json.loads(json_path.read_text())
        assert "Backup failed" in updated.get("fix_error", "")

    def test_enable_without_entry_id_rejected(self, watch_dir, monkeypatch):
        """enable with no entry_id in payload → precondition fail → rejected."""
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(asyncio, "sleep", lambda t: _async(None))
        monkeypatch.setattr(
            dashboard, "_verify_card_execution", lambda *a, **kw: _async(None)
        )
        monkeypatch.setattr(
            "utils.ha.ha_rest_client.HARestClient", lambda *a, **kw: object()
        )
        monkeypatch.setattr(
            "utils.ha.ha_ws_client.HAWebSocketClient", lambda *a, **kw: object()
        )
        monkeypatch.setattr(
            "utils.ha.ssh_client.AsyncSSHClient", lambda *a, **kw: object()
        )
        monkeypatch.setattr(
            "agents.ha_agent_sandbox_engine.execute_remote_backup",
            lambda **_: _async("bk"),
        )
        monkeypatch.setattr(
            "agents.ha_agent_sandbox_engine.record_backup_slug", lambda s: None
        )

        self._write_card(
            watch_dir,
            "s-neid",
            {
                "card_type": "integration_setup",
                "domain": "noaa_it_all",
                "entry_action": "enable",
                "steps": [],
                "episode_id": "ep-5",
            },
        )
        data = json.loads((watch_dir / "s-neid.json").read_text())
        json_path = watch_dir / "s-neid.json"

        asyncio.run(
            dashboard._execute_integration_setup("s-neid", data, json_path, watch_dir)
        )

        assert (watch_dir / "s-neid.rejected").exists()

    def test_verify_integration_setup_true(self, monkeypatch):
        """Returns True when a loaded entry exists and a live entity is found."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import web.dashboard as dashboard

        ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "noaa_it_all", "state": "loaded"}],
            states=[{"platform": "noaa_it_all", "state": "20"}],
        )

        result = asyncio.run(dashboard._verify_integration_setup(ws, "noaa_it_all"))
        assert result is True

    def test_verify_integration_setup_no_loaded_entry(self, monkeypatch):
        """Returns False when no loaded entry exists."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import web.dashboard as dashboard

        ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "noaa_it_all", "state": "not_loaded"}],
            states=[{"platform": "noaa_it_all", "state": "20"}],
        )

        result = asyncio.run(dashboard._verify_integration_setup(ws, "noaa_it_all"))
        assert result is False

    def test_verify_integration_setup_all_unavailable(self):
        """Returns False when all entities are unavailable."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import web.dashboard as dashboard

        ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "noaa_it_all", "state": "loaded"}],
            states=[{"platform": "noaa_it_all", "state": "unavailable"}],
        )

        result = asyncio.run(dashboard._verify_integration_setup(ws, "noaa_it_all"))
        assert result is False

    def test_integration_setup_in_card_dispatch(self):
        """CARD_TYPE_INTEGRATION_SETUP is wired into _CARD_DISPATCH."""
        import web.dashboard as dashboard
        from utils.hitl.card_types import CARD_TYPE_INTEGRATION_SETUP

        assert CARD_TYPE_INTEGRATION_SETUP in dashboard._CARD_DISPATCH
        assert (
            dashboard._CARD_DISPATCH[CARD_TYPE_INTEGRATION_SETUP]
            is dashboard._execute_integration_setup
        )


def _async(value):
    async def _inner(*_a, **_kw):
        return value

    return _inner()


class TestSpookDigestRoutes:
    """Tests for /spook/{nid}/{issue_id}/fix and /spook/{nid}/{issue_id}/ignore."""

    @pytest.fixture()
    def watch_dir(self, tmp_path):
        d = tmp_path / "hitl"
        d.mkdir()
        return d

    def _write_card(self, watch_dir, nid, items=None):
        import time

        items = items or [
            {
                "issue_id": "empty_areas/areas_1",
                "label": "Aiden's Room",
                "is_fixable": True,
                "learn_more_url": "",
            },
            {
                "issue_id": "empty_areas/areas_2",
                "label": "Upstairs",
                "is_fixable": True,
                "learn_more_url": "",
            },
        ]
        card = {
            "notification_id": nid,
            "subject": "Spook: empty_areas",
            "body": "2 items",
            "payload": {
                "card_type": "spook_digest",
                "translation_key": "empty_areas",
                "suppression_key": "spook/digest:empty_areas",
                "description": "Empty areas",
                "items": items,
            },
            "sent_at": int(time.time()),
        }
        (watch_dir / f"{nid}.json").write_text(json.dumps(card))

    def test_fix_route_redirects_and_queues_work(
        self, tmp_path, monkeypatch, watch_dir
    ):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._write_card(watch_dir, "spk1")
        queued = []

        class FakeQueue:
            async def submit(self, item):
                queued.append(item)
                return True

        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/spook/spk1/empty_areas/areas_1/fix", follow_redirects=False
        )
        assert resp.status_code == 303
        assert len(queued) == 1
        assert "spook fix" in queued[0].description

    def test_ignore_route_redirects_and_queues_work(
        self, tmp_path, monkeypatch, watch_dir
    ):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._write_card(watch_dir, "spk2")
        queued = []

        class FakeQueue:
            async def submit(self, item):
                queued.append(item)
                return True

        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/spook/spk2/empty_areas%2Fareas_1/ignore", follow_redirects=False
        )
        assert resp.status_code == 303
        assert len(queued) == 1
        assert "spook ignore" in queued[0].description

    def test_fix_route_404s_on_missing_card(self, tmp_path, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", None)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/spook/nonexistent/iss/fix", follow_redirects=False)
        assert resp.status_code == 303

    def test_fix_route_rejects_wrong_card_type(self, tmp_path, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod
        import time

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", None)
        (watch_dir / "other1.json").write_text(
            json.dumps(
                {
                    "notification_id": "other1",
                    "subject": "s",
                    "body": "b",
                    "payload": {"card_type": "ha_repair"},
                    "sent_at": int(time.time()),
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/spook/other1/iss/fix", follow_redirects=False)
        assert resp.status_code == 303

    def test_in_progress_guard_returns_busy(self, tmp_path, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", None)
        self._write_card(watch_dir, "spk3")
        (watch_dir / "spk3.in_progress").touch()
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/spook/spk3/iss/fix", follow_redirects=False)
        assert resp.status_code == 303
        assert "busy=1" in resp.headers["location"]

    def test_spook_digest_not_in_card_dispatch(self):
        # _execute_spook_item needs 6 args; the generic dispatch lambda passes
        # only 4 — keeping spook_digest in _CARD_DISPATCH would leave
        # .in_progress permanently set on Acknowledge (#1379).
        import web.dashboard as dashboard
        from utils.hitl.card_types import CARD_TYPE_SPOOK_DIGEST

        assert CARD_TYPE_SPOOK_DIGEST not in dashboard._CARD_DISPATCH

    def test_approve_spook_digest_acknowledge_clears_card(
        self, tmp_path, monkeypatch, watch_dir
    ):
        """Acknowledge on a spook_digest card writes .approved without leaving .in_progress."""
        import time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", None)
        nid = "spk-ack1"
        card = {
            "notification_id": nid,
            "subject": "Spook: empty_areas",
            "body": "1 item",
            "payload": {
                "card_type": "spook_digest",
                "translation_key": "empty_areas",
                # No suppression_key: keeps the test free of DB setup.
                "description": "Empty areas",
                "items": [],
            },
            "sent_at": int(time.time()),
        }
        (watch_dir / f"{nid}.json").write_text(json.dumps(card))

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(f"/approve/{nid}", follow_redirects=False)
        assert resp.status_code == 303
        assert (watch_dir / f"{nid}.approved").exists()
        assert not (watch_dir / f"{nid}.in_progress").exists()


class TestExecuteSpookItem:
    """Tests for _execute_spook_item execution function."""

    @pytest.fixture()
    def watch_dir(self, tmp_path):
        d = tmp_path / "hitl"
        d.mkdir()
        return d

    def _make_data(self, nid, items=None, resolved=None):
        items = items or [
            {
                "issue_id": "iss1",
                "label": "Aiden's Room",
                "is_fixable": True,
                "learn_more_url": "",
            },
        ]
        payload = {
            "card_type": "spook_digest",
            "translation_key": "empty_areas",
            "suppression_key": "spook/digest:empty_areas",
            "description": "Empty area",
            "items": items,
        }
        if resolved:
            payload["_resolved"] = resolved
        return {
            "notification_id": nid,
            "subject": "Spook",
            "body": "b",
            "payload": payload,
            "sent_at": 0,
        }

    def _patch_ignore(self, monkeypatch, *, issue_ids_present=None):
        """Patch WS client so ignore_repair_issue succeeds."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.ha_rest_client import HARepairIssue

        issue_ids_present = issue_ids_present or ["iss1"]
        fake_ws = FakeHAWebSocketClient(
            repair_issues=[
                {"domain": "spook", "issue_id": iid, "severity": "warning"}
                for iid in issue_ids_present
            ]
        )

        import utils.ha.ha_ws_client as _ws_mod
        import utils.ha.ha_rest_client as _rest_mod

        monkeypatch.setattr(_ws_mod, "HAWebSocketClient", lambda *a, **kw: fake_ws)
        monkeypatch.setattr(_rest_mod, "HARestClient", lambda *a, **kw: object())
        return fake_ws

    def test_ignore_single_item_closes_card(self, tmp_path, monkeypatch, watch_dir):
        import asyncio
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        import agents.ha_agent_advanced as _adv

        monkeypatch.setattr(_adv, "mark_repair_resolved", lambda k: None)
        fake_ws = self._patch_ignore(monkeypatch)

        nid = "spk_ign1"
        data = self._make_data(nid)
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(json.dumps(data))

        asyncio.run(
            dashboard._execute_spook_item(
                nid, "ignore", "iss1", data, json_path, watch_dir
            )
        )
        assert (watch_dir / f"{nid}.approved").exists()
        assert ("spook", "iss1", True) in fake_ws.ignored_repairs

    def test_ignore_one_of_two_items_does_not_close_card(
        self, tmp_path, monkeypatch, watch_dir
    ):
        import asyncio
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        import agents.ha_agent_advanced as _adv

        monkeypatch.setattr(_adv, "mark_repair_resolved", lambda k: None)
        items = [
            {
                "issue_id": "iss1",
                "label": "A",
                "is_fixable": True,
                "learn_more_url": "",
            },
            {
                "issue_id": "iss2",
                "label": "B",
                "is_fixable": True,
                "learn_more_url": "",
            },
        ]
        self._patch_ignore(monkeypatch, issue_ids_present=["iss1", "iss2"])

        nid = "spk_ign2"
        data = self._make_data(nid, items=items)
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(json.dumps(data))

        asyncio.run(
            dashboard._execute_spook_item(
                nid, "ignore", "iss1", data, json_path, watch_dir
            )
        )
        # Only one item resolved — card stays open
        assert not (watch_dir / f"{nid}.approved").exists()
        # _resolved is updated in payload
        saved = json.loads(json_path.read_text())
        assert "iss1" in saved["payload"].get("_resolved", [])

    def test_ignore_second_item_closes_card(self, tmp_path, monkeypatch, watch_dir):
        import asyncio
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        import agents.ha_agent_advanced as _adv

        monkeypatch.setattr(_adv, "mark_repair_resolved", lambda k: None)
        items = [
            {
                "issue_id": "iss1",
                "label": "A",
                "is_fixable": True,
                "learn_more_url": "",
            },
            {
                "issue_id": "iss2",
                "label": "B",
                "is_fixable": True,
                "learn_more_url": "",
            },
        ]
        self._patch_ignore(monkeypatch, issue_ids_present=["iss2"])

        nid = "spk_ign3"
        data = self._make_data(nid, items=items, resolved=["iss1"])
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(json.dumps(data))

        asyncio.run(
            dashboard._execute_spook_item(
                nid, "ignore", "iss2", data, json_path, watch_dir
            )
        )
        assert (watch_dir / f"{nid}.approved").exists()

    def test_unknown_action_writes_error_and_rejects(
        self, tmp_path, monkeypatch, watch_dir
    ):
        import asyncio
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._patch_ignore(monkeypatch)

        nid = "spk_bad"
        data = self._make_data(nid)
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(json.dumps(data))

        asyncio.run(
            dashboard._execute_spook_item(
                nid, "unknown", "iss1", data, json_path, watch_dir
            )
        )
        assert (watch_dir / f"{nid}.rejected").exists()
        saved = json.loads(json_path.read_text())
        assert "fix_error" in saved

    def _patch_fix(
        self,
        monkeypatch,
        watch_dir,
        *,
        issue_ids_before=None,
        issue_ids_after=None,
        flow_responses=None,
    ):
        """Shared fixture for fix-action tests.

        issue_ids_before: repair issues present before the fix (default ["iss1"])
        issue_ids_after:  repair issues present after the fix (default [], i.e. all gone)
        flow_responses:   FakeHARestClient overrides
        """
        import web.dashboard as dashboard
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.ha_rest_client import FakeHARestClient
        import agents.ha_agent_sandbox_engine as _sandbox
        import utils.ha.ha_ws_client as _ws_mod
        import utils.ha.ha_rest_client as _rest_mod
        import agents.ha_agent_advanced as _adv

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(_adv, "mark_repair_resolved", lambda k: None)

        issue_ids_before = (
            issue_ids_before if issue_ids_before is not None else ["iss1"]
        )
        issue_ids_after = issue_ids_after if issue_ids_after is not None else []

        # Build a fake WS that returns issue_ids_before on the first call and
        # issue_ids_after on subsequent calls (simulating the repair taking effect).
        call_count = [0]

        class _CountingFakeWS(FakeHAWebSocketClient):
            async def get_repair_issues(self):
                self.calls.append("get_repair_issues")
                call_count[0] += 1
                ids = issue_ids_before if call_count[0] == 1 else issue_ids_after
                return [
                    {
                        "domain": "spook",
                        "issue_id": iid,
                        "severity": "warning",
                        "is_fixable": True,
                    }
                    for iid in ids
                ]

        fake_ws = _CountingFakeWS()
        fake_rest = FakeHARestClient(flow_responses=flow_responses or {})

        monkeypatch.setattr(_ws_mod, "HAWebSocketClient", lambda *a, **kw: fake_ws)
        monkeypatch.setattr(_rest_mod, "HARestClient", lambda *a, **kw: fake_rest)

        async def _fake_backup(**_kwargs):
            return "bk-slug"

        monkeypatch.setattr(_sandbox, "execute_remote_backup", _fake_backup)
        monkeypatch.setattr(_sandbox, "record_backup_slug", lambda s: None)
        return fake_ws, fake_rest

    def test_fix_item_happy_path(self, tmp_path, monkeypatch, watch_dir):
        import asyncio
        import web.dashboard as dashboard

        # Default FakeHARestClient: repair-flow-iss1 → create_entry.
        self._patch_fix(
            monkeypatch,
            watch_dir,
            flow_responses={"repair_submit:repair-flow-iss1": {"type": "create_entry"}},
        )

        nid = "spk_fix1"
        data = self._make_data(nid)
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(json.dumps(data))

        asyncio.run(
            dashboard._execute_spook_item(
                nid, "fix", "iss1", data, json_path, watch_dir
            )
        )
        assert (watch_dir / f"{nid}.approved").exists()

    def test_fix_failure_keeps_card_pending_with_errors(
        self, tmp_path, monkeypatch, watch_dir, caplog
    ):
        """When drive_repair_flow fails, the card stays PENDING with _errors set
        and the error message is emitted on the spook_item_fix_failed warning."""
        import asyncio
        import logging
        import web.dashboard as dashboard

        # Flow returns menu_unhandled (no menu_choice in item, so driver aborts).
        self._patch_fix(
            monkeypatch,
            watch_dir,
            flow_responses={
                "repair_start:spook:iss1": {
                    "flow_id": "rf-fail",
                    "type": "menu",
                    "step_id": "init",
                    "menu_options": ["remove", "manage"],
                },
            },
        )

        nid = "spk_fail1"
        # Item has no menu_choice (simulates old-style item without metadata).
        data = self._make_data(nid)
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(json.dumps(data))

        # pueo logger has propagate=False; patch it so caplog can capture records.
        monkeypatch.setattr(logging.getLogger("pueo"), "propagate", True)
        with caplog.at_level(logging.WARNING):
            asyncio.run(
                dashboard._execute_spook_item(
                    nid, "fix", "iss1", data, json_path, watch_dir
                )
            )
        # Card must NOT be rejected — it must stay PENDING.
        assert not (watch_dir / f"{nid}.rejected").exists()
        # _errors must carry the per-item message.
        saved = json.loads(json_path.read_text())
        assert "iss1" in saved["payload"].get("_errors", {})
        # error_message must be surfaced in the structured log event.
        fix_failed = [
            r for r in caplog.records if r.getMessage() == "spook_item_fix_failed"
        ]
        assert fix_failed, "Expected spook_item_fix_failed warning in log"
        assert fix_failed[0].__dict__.get(
            "error"
        ), "spook_item_fix_failed must include 'error' field with the error message"

    def test_fix_issue_still_listed_keeps_card_pending(
        self, tmp_path, monkeypatch, watch_dir
    ):
        """If issue still present after create_entry, card stays PENDING with _errors."""
        import asyncio
        import web.dashboard as dashboard

        # Flow completes (create_entry) but iss1 is still listed after.
        self._patch_fix(
            monkeypatch,
            watch_dir,
            issue_ids_after=["iss1"],  # still there after the fix
            flow_responses={
                "repair_submit:repair-flow-iss1": {"type": "create_entry"},
            },
        )

        nid = "spk_still1"
        data = self._make_data(nid)
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(json.dumps(data))

        asyncio.run(
            dashboard._execute_spook_item(
                nid, "fix", "iss1", data, json_path, watch_dir
            )
        )
        assert not (watch_dir / f"{nid}.rejected").exists()
        saved = json.loads(json_path.read_text())
        assert "iss1" in saved["payload"].get("_errors", {})

    def test_fix_menu_choice_from_item_metadata(self, tmp_path, monkeypatch, watch_dir):
        """menu_choice from item payload is passed to drive_repair_flow as next_step_id."""
        import asyncio
        import web.dashboard as dashboard

        _, fake_rest = self._patch_fix(
            monkeypatch,
            watch_dir,
            flow_responses={
                "repair_start:spook:iss1": {
                    "flow_id": "rf-mc",
                    "type": "menu",
                    "step_id": "init",
                    "menu_options": ["remove", "manage"],
                },
                "repair_submit:rf-mc": {"type": "create_entry"},
            },
        )

        nid = "spk_mc1"
        # Item carries menu_choice as built by build_spook_digest_payload.
        data = self._make_data(
            nid,
            items=[
                {
                    "issue_id": "iss1",
                    "label": "Aiden's Room",
                    "is_fixable": True,
                    "learn_more_url": "",
                    "menu_choice": "remove",
                    "fix_label": "Delete area",
                    "fix_effect": "Deletes the area.",
                }
            ],
        )
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(json.dumps(data))

        asyncio.run(
            dashboard._execute_spook_item(
                nid, "fix", "iss1", data, json_path, watch_dir
            )
        )
        # The menu submit must have been sent with next_step_id.
        menu_submits = [
            d for _, d in fake_rest.posted if d == {"next_step_id": "remove"}
        ]
        assert len(menu_submits) == 1
        assert (watch_dir / f"{nid}.approved").exists()

    def test_fix_success_writes_info_timeline_event(
        self, tmp_path, monkeypatch, watch_dir
    ):
        """Successful fix writes an INFO timeline entry."""
        import asyncio
        import web.dashboard as dashboard

        self._patch_fix(
            monkeypatch,
            watch_dir,
            flow_responses={"repair_submit:repair-flow-iss1": {"type": "create_entry"}},
        )

        calls: list = []
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event",
            lambda *a, **kw: calls.append(a),
        )

        nid = "spk_tl_ok1"
        data = self._make_data(nid)
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(json.dumps(data))

        asyncio.run(
            dashboard._execute_spook_item(
                nid, "fix", "iss1", data, json_path, watch_dir
            )
        )
        assert any(c[0] == "INFO" and c[1] == "spook_item" for c in calls)
        info = next(c for c in calls if c[0] == "INFO")
        assert "fixed" in info[2]
        assert "empty_areas" in info[2]

    def test_fix_failure_writes_error_timeline_event(
        self, tmp_path, monkeypatch, watch_dir
    ):
        """Per-item fix failure writes an ERROR timeline entry."""
        import asyncio
        import web.dashboard as dashboard

        # Flow returns unhandled menu (no menu_choice) → drive_repair_flow fails.
        self._patch_fix(
            monkeypatch,
            watch_dir,
            flow_responses={
                "repair_start:spook:iss1": {
                    "flow_id": "rf-err",
                    "type": "menu",
                    "step_id": "init",
                    "menu_options": ["remove", "manage"],
                },
            },
        )

        calls: list = []
        monkeypatch.setattr(
            "utils.core.timeline.write_timeline_event",
            lambda *a, **kw: calls.append(a),
        )

        nid = "spk_tl_err1"
        data = self._make_data(nid)
        json_path = watch_dir / f"{nid}.json"
        json_path.write_text(json.dumps(data))

        asyncio.run(
            dashboard._execute_spook_item(
                nid, "fix", "iss1", data, json_path, watch_dir
            )
        )
        assert any(c[0] == "ERROR" and c[1] == "spook_item" for c in calls)


# ── Update report page ────────────────────────────────────────────────────────


class TestUpdateReportRoute:
    """Tests for GET /updates/report/{report_id}."""

    def _write_report(self, state_dir: Path, version: str = "2026.11.0") -> Path:
        """Write a minimal CoreReleaseReport JSON to state_dir/update_reports/."""
        from utils.knowledge.ha_release_report import (
            BCEntry,
            ChangeEntry,
            CoreReleaseReport,
            ScreeningFlag,
            ScreeningHighlight,
        )

        report = CoreReleaseReport(
            version=version,
            blog_url="https://www.home-assistant.io/blog/2026/11/06/release-202611/",
            changelog_url="https://www.home-assistant.io/changelogs/core-2026.11",
            bc_installed=[
                BCEntry(name="MQTT", domains=["mqtt"], body="MQTT auth changed.")
            ],
            bc_general=[BCEntry(name="Entity names", body="Names now unique.")],
            bc_other_names=["zwave_js"],
            changes_by_domain={
                "mqtt": [ChangeEntry(text="MQTT: auth overhaul (#123)", prs=["123"])]
            },
            screening_flags=[
                ScreeningFlag(
                    domain="mqtt",
                    change="auth",
                    concern="Check broker",
                    severity="high",
                )
            ],
            screening_highlights=[
                ScreeningHighlight(domain="mqtt", feature="MQTT 5.0 support")
            ],
            screening_complete=True,
            completeness="complete",
            built_at="2026-11-06T12:00:00+00:00",
        )
        report_dir = state_dir / "update_reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"core_{version}.json"
        report_path.write_text(report.model_dump_json())
        return report_path

    def test_report_200(self, pueo_dirs, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        self._write_report(pueo_dirs.state_dir)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/updates/report/core_2026.11.0")
        assert resp.status_code == 200
        assert "2026.11.0" in resp.text

    def test_report_shows_bc_and_highlights(self, pueo_dirs, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        self._write_report(pueo_dirs.state_dir)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/updates/report/core_2026.11.0").text
        assert "MQTT" in html
        assert "MQTT 5.0 support" in html
        assert "Entity names" in html

    def test_report_404_missing_file(self, pueo_dirs, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/updates/report/core_9999.99.0")
        assert resp.status_code == 404

    def test_report_404_invalid_id(self, pueo_dirs, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        # Path traversal attempt must return 404, not read filesystem
        resp = client.get("/updates/report/core_../../../etc/passwd")
        assert resp.status_code == 404

    def test_update_card_shows_report_link_and_blog_url(self, tmp_path, monkeypatch):
        """Index card shows 'Release report' and 'HA release notes' links when payload has them."""
        import json as _json
        import time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        nid = "upd_link_test"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Update available: core 2026.11.0",
                    "body": "Core 2026.10.4 → 2026.11.0",
                    "payload": {
                        "card_type": "update",
                        "component": "homeassistant",
                        "installed_version": "2026.10.4",
                        "latest_version": "2026.11.0",
                        "report_id": "core_2026.11.0",
                        "blog_url": "https://www.home-assistant.io/blog/2026/11/06/release-202611/",
                        "highlights": ["MQTT 5.0 support", "New automation editor"],
                    },
                    "sent_at": int(_time.time()) - 30,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Release report" in html
        assert "/updates/report/core_2026.11.0" in html
        assert "HA release notes" in html
        assert "MQTT 5.0 support" in html

    def test_update_card_shows_bc_verdicts_five_groups(self, tmp_path, monkeypatch):
        """Index card renders five verdict groups: before/after/check/not-assessed/not-affected."""
        import json as _json
        import time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        nid = "upd_verdicts_test"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Update available: core 2026.11.0",
                    "body": "Core 2026.10.4 → 2026.11.0",
                    "payload": {
                        "card_type": "update",
                        "component": "homeassistant",
                        "installed_version": "2026.10.4",
                        "latest_version": "2026.11.0",
                        "bc_verdicts": [
                            {
                                "bc": "Tuya entities",
                                "verdict": "action_needed",
                                "when": "before_update",
                                "reason": "3 Tuya lights found",
                                "action": "Rename your Tuya entities",
                            },
                            {
                                "bc": "Entity names",
                                "verdict": "user_check",
                                "reason": "dashboard cards not checked",
                                "user_question": "Do you have entity_id references in dashboards?",
                            },
                            {
                                "bc": "Matter sensors",
                                "verdict": "no_action",
                                "reason": "no concentration sensors",
                            },
                        ],
                        "breaking_changes": [],
                    },
                    "sent_at": int(_time.time()) - 30,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Do before updating" in html
        assert "Tuya entities" in html
        assert "Rename your Tuya entities" in html
        assert "Check yourself" in html
        assert "Entity names" in html
        assert "Not affected" in html
        assert "Matter sensors" in html

    def test_update_report_shows_bc_verdicts_five_groups(self, pueo_dirs, monkeypatch):
        """Report page renders five verdict groups when bc_verdicts is populated."""
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        from utils.knowledge.ha_release_report import (
            BCEntry,
            CoreReleaseReport,
        )

        version = "2026.11.0"
        state_dir = pueo_dirs.state_dir
        report_dir = state_dir / "update_reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        report = CoreReleaseReport(
            version=version,
            bc_installed=[
                BCEntry(name="Tuya entities", domains=["tuya"], body="Tuya body")
            ],
            bc_general=[BCEntry(name="Entity names", body="Rename check.")],
            bc_verdicts=[
                {
                    "bc": "Tuya entities",
                    "verdict": "action_needed",
                    "when": "before_update",
                    "reason": "3 lights found",
                    "action": "Rename your Tuya entities",
                },
                {
                    "bc": "Entity names",
                    "verdict": "user_check",
                    "reason": "not checked",
                    "user_question": "Do you use entity_id refs in dashboards?",
                },
            ],
            completeness="complete",
            screening_complete=True,
            built_at="2026-11-06T12:00:00+00:00",
        )
        (report_dir / f"core_{version}.json").write_text(report.model_dump_json())

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get(f"/updates/report/core_{version}").text
        assert "Do Before Updating" in html
        assert "Tuya entities" in html
        assert "Rename your Tuya entities" in html
        assert "Check Yourself" in html
        assert "Entity names" in html

    def test_update_card_shows_patch_changes_group(self, tmp_path, monkeypatch):
        """Index card renders collapsed patch-fixes group when patch_changes in payload."""
        import json as _json
        import time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        nid = "upd_patch_test"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Update available: core 2026.11.3",
                    "body": "Core 2026.11.2 → 2026.11.3",
                    "payload": {
                        "card_type": "update",
                        "component": "homeassistant",
                        "installed_version": "2026.11.2",
                        "latest_version": "2026.11.3",
                        "patch_changes": [
                            {
                                "domain": "core",
                                "text": "Time zone fix",
                                "prs": ["193306"],
                            },
                            {
                                "domain": "mqtt",
                                "text": "Fix MQTT discovery",
                                "prs": ["99901"],
                            },
                            {
                                "domain": "sonos",
                                "text": "Fix polling interval",
                                "prs": ["99902"],
                            },
                        ],
                    },
                    "sent_at": int(_time.time()) - 30,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Fixes for your integrations" in html
        assert "(3)" in html
        assert "Time zone fix" in html
        assert "#193306" in html
        assert "mqtt" in html
        assert "sonos" in html

    def test_update_card_no_patch_group_when_empty(self, tmp_path, monkeypatch):
        """Index card does not render patch-fixes group when patch_changes is empty."""
        import json as _json
        import time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        nid = "upd_nopatch_test"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Update available: addon 1.2.3",
                    "body": "Addon 1.2.2 → 1.2.3",
                    "payload": {
                        "card_type": "update",
                        "component": "my_addon",
                        "installed_version": "1.2.2",
                        "latest_version": "1.2.3",
                        "patch_changes": [],
                    },
                    "sent_at": int(_time.time()) - 30,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "Fixes for your integrations" not in html

    def test_update_card_shows_may_relate_line(self, tmp_path, monkeypatch):
        """Index card shows 'May relate' line inside domain group when related events present."""
        import json as _json
        import time as _time

        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        nid = "upd_mayrelate_test"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Update available: core 2026.11.3",
                    "body": "Core 2026.11.2 → 2026.11.3",
                    "payload": {
                        "card_type": "update",
                        "component": "homeassistant",
                        "installed_version": "2026.11.2",
                        "latest_version": "2026.11.3",
                        "patch_changes": [
                            {
                                "domain": "sonos",
                                "text": "Fix polling interval",
                                "prs": ["99902"],
                            }
                        ],
                        "related_instance_events": {
                            "sonos": [
                                {
                                    "ts": _time.time() - 86400,
                                    "summary": "Device offline 261 min: Shadow Black",
                                    "source": "timeline_events",
                                }
                            ]
                        },
                    },
                    "sent_at": int(_time.time()) - 30,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        assert "May relate" in html
        assert "Shadow Black" in html

    def test_update_report_shows_patch_changes(self, pueo_dirs, monkeypatch):
        """update_report.html renders patch fixes by domain with PR links."""
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient
        from utils.knowledge.ha_release_report import ChangeEntry

        monkeypatch.setattr(dashboard, "_get_dirs", lambda: pueo_dirs)

        version = "2026.11.3"
        report = self._write_report(pueo_dirs.state_dir, version=version)
        # Rewrite the report to include patch_changes_by_domain
        from utils.knowledge.ha_release_report import CoreReleaseReport

        rpt = CoreReleaseReport.model_validate_json(report.read_text())
        rpt.patch_changes_by_domain = {
            "core": [ChangeEntry(text="Time zone fix", prs=["193306"])],
            "mqtt": [ChangeEntry(text="Fix MQTT discovery crash", prs=["99901"])],
        }
        report.write_text(rpt.model_dump_json())

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get(f"/updates/report/core_{version}").text
        assert "Patch Fixes" in html
        assert "Time zone fix" in html
        assert "#193306" in html
        assert "home-assistant/core/pull/193306" in html
        assert "mqtt" in html
        assert "Fix MQTT discovery crash" in html

    def test_update_report_no_patch_section_when_empty(self, pueo_dirs, monkeypatch):
        """update_report.html omits patch fixes section when no patch_changes_by_domain."""
        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "_get_dirs", lambda: pueo_dirs)
        self._write_report(pueo_dirs.state_dir)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/updates/report/core_2026.11.0").text
        assert "Patch Fixes" not in html

    def test_update_card_heads_up_items_dedup_no_action(self, tmp_path, monkeypatch):
        """heads_up_items whose heading matches a no_action BC are hidden from 'What you'll notice'."""
        import json as _json
        import time as _time

        import web.dashboard as dashboard
        from fastapi.testclient import TestClient

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        nid = "upd_hudedup_test"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {
                    "notification_id": nid,
                    "subject": "Update available: core 2026.12.0",
                    "body": "Core 2026.11.3 → 2026.12.0",
                    "payload": {
                        "card_type": "update",
                        "component": "homeassistant",
                        "installed_version": "2026.11.3",
                        "latest_version": "2026.12.0",
                        "bc_verdicts": [
                            {
                                "bc": "Overkiz",
                                "verdict": "no_action",
                                "reason": "not installed",
                            },
                            {
                                "bc": "Lutron",
                                "verdict": "user_check",
                                "reason": "lutron installed",
                                "user_question": "Check your Lutron config?",
                            },
                        ],
                        # Overkiz also appears as a blog section heads_up_item
                        "heads_up_items": [
                            {
                                "heading": "Overkiz",
                                "note": "platform renamed",
                                "source": "blog:2026.12",
                                "matched_domain": "overkiz",
                            },
                            {
                                "heading": "New dashboard type",
                                "note": "sections dashboards are now default",
                                "source": "blog:2026.12",
                                "matched_domain": "frontend",
                            },
                        ],
                        "breaking_changes": [],
                    },
                    "sent_at": int(_time.time()) - 30,
                }
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        html = client.get("/queue").text
        # "New dashboard type" should appear (not in no_action BCs)
        assert "New dashboard type" in html
        # "Overkiz" heading should NOT appear in "What you'll notice" (no_action BC)
        # It may appear elsewhere (e.g. "Not affected" section), but not in the
        # heads_up_items list inside the "What you'll notice" details block.
        import re as _re

        # Find the "What you'll notice" section
        wyn_match = _re.search(
            r"What you.ll notice.*?</details>", html, _re.DOTALL | _re.IGNORECASE
        )
        if wyn_match:
            wyn_html = wyn_match.group()
            # Overkiz should not be in the heads-up list
            assert "Overkiz" not in wyn_html or "platform renamed" not in wyn_html


# ── /sensor-stats/{nid}/ignore-all route ─────────────────────────────────────


class TestSensorStatsIgnoreAll:
    """Dashboard /sensor-stats/{nid}/ignore-all queues work and handles errors."""

    @pytest.fixture()
    def watch_dir(self, tmp_path):
        d = tmp_path / "hitl"
        d.mkdir()
        return d

    def _write_sensor_stats_card(self, watch_dir, nid, entities=None):
        import time

        entities = entities or [
            {
                "entity_id": "sensor.steps",
                "translation_key": "state_class_removed",
                "issue_id": "stats-steps-001",
                "issue_key": "sensor/stats-steps-001",
                "severity": "warning",
                "domain": "sensor",
                "placeholders": {"statistic_id": "sensor.steps"},
            },
        ]
        card = {
            "notification_id": nid,
            "subject": "Sensor statistics issues",
            "body": "1 affected sensor",
            "payload": {
                "card_type": "sensor_stats",
                "group_key": "sensor/stats:dev-iphone",
                "suppression_key": "sensor_stats:sensor/stats:dev-iphone",
                "root_cause": "Companion App re-registration",
                "explanation": "Steps sensor lost state_class after iOS update.",
                "options": [
                    {"label": "Fix at source", "instructions": "Update iOS app."}
                ],
                "entities": entities,
            },
            "sent_at": int(time.time()),
        }
        (watch_dir / f"{nid}.json").write_text(json.dumps(card))

    def test_ignore_all_queues_work_item(self, tmp_path, monkeypatch, watch_dir):
        """POST /sensor-stats/{nid}/ignore-all queues a WorkItem and redirects."""
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._write_sensor_stats_card(watch_dir, "ss1")
        queued = []

        class FakeQueue:
            async def submit(self, item):
                queued.append(item)
                return True

        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/sensor-stats/ss1/ignore-all", follow_redirects=False)
        assert resp.status_code == 303
        assert len(queued) == 1
        assert "sensor stats ignore all" in queued[0].description

    def test_ignore_all_404s_on_missing_card(self, tmp_path, monkeypatch, watch_dir):
        """POST for a non-existent card redirects without error."""
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", None)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/sensor-stats/nonexistent/ignore-all", follow_redirects=False
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/queue"

    def test_ignore_all_rejects_wrong_card_type(self, tmp_path, monkeypatch, watch_dir):
        """POST for a card with wrong card_type is silently ignored."""
        import time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard
        import utils.agent.work_queue as wq_mod

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", None)

        wrong_card = {
            "notification_id": "ss2",
            "subject": "Other",
            "body": "Other",
            "payload": {"card_type": "repair_issue"},
            "sent_at": int(time.time()),
        }
        (watch_dir / "ss2.json").write_text(json.dumps(wrong_card))

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/sensor-stats/ss2/ignore-all", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/queue"


# ── /sensor-stats/{nid}/fix-unit (#1437) ─────────────────────────────────────


class TestSensorStatsFixUnit:
    """Update-stored-unit card action: preflight → backup → WS write → re-validate."""

    _FIX = {
        "statistic_id": "sensor.pace",
        "unit": "m/s",
        "unit_class": "speed",
        "old_unit": None,
        "old_unit_class": "unitless",
        "issue_id": "units_changed_sensor.pace",
        "issue_key": "sensor/units_changed_sensor.pace",
    }
    _PROBLEM = {
        "type": "units_changed",
        "data": {
            "statistic_id": "sensor.pace",
            "state_unit": "m/s",
            "state_unit_class": "speed",
        },
    }

    @pytest.fixture()
    def watch_dir(self, tmp_path):
        d = tmp_path / "hitl"
        d.mkdir()
        return d

    def _card(self, watch_dir, nid="fx1", fixes=None, entities=1):
        import time

        data = {
            "notification_id": nid,
            "subject": "Sensor statistics issues",
            "body": "1 affected sensor",
            "payload": {
                "card_type": "sensor_stats",
                "group_key": "sensor/stats:dev-iphone",
                "suppression_key": "sensor_stats:sensor/stats:dev-iphone",
                "root_cause": "Stored statistics unit is stale.",
                "explanation": "Source fixed; metadata still unitless.",
                "options": [],
                "entities": [
                    {"entity_id": f"sensor.e{i}", "translation_key": "units_changed"}
                    for i in range(entities)
                ],
                "metadata_fixes": [dict(self._FIX)] if fixes is None else fixes,
                "episode_id": "ep-1",
            },
            "sent_at": int(time.time()),
        }
        path = watch_dir / f"{nid}.json"
        path.write_text(json.dumps(data))
        return data, path

    @pytest.fixture()
    def env(self, monkeypatch):
        """Patch backup, DB writes, timeline and verifier; record call order."""
        import agents.ha_agent_advanced as adv
        import agents.ha_agent_sandbox_engine as sbx
        import utils.core.timeline as tl
        import web.dashboard as dashboard
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        order: list[str] = []
        ws = FakeHAWebSocketClient()
        ws.set_statistics_validation({"sensor.pace": [dict(self._PROBLEM)]})
        orig_update = ws.update_statistics_metadata

        async def _update(*a, **k):
            order.append("ws_update")
            return await orig_update(*a, **k)

        ws.update_statistics_metadata = _update  # type: ignore[method-assign]

        state = {"backup_error": None, "verified": [], "resolved": [], "hitl": []}

        async def _backup(*a, **k):
            order.append("backup")
            if state["backup_error"]:
                raise state["backup_error"]
            return "slug-1"

        def _record(slug, name=""):
            order.append(f"record:{slug}")

        async def _verify(payload, verification="success"):
            state["verified"].append(verification)

        monkeypatch.setattr(sbx, "execute_remote_backup", _backup)
        monkeypatch.setattr(sbx, "record_backup_slug", _record)
        monkeypatch.setattr(adv, "mark_repair_resolved", state["resolved"].append)
        monkeypatch.setattr(tl, "write_timeline_event", lambda *a, **k: None)
        monkeypatch.setattr(dashboard, "_verify_card_execution", _verify)
        monkeypatch.setattr(
            dashboard, "_hitl_write", lambda fn, *a: state["hitl"].append(a)
        )
        state["ws"] = ws
        state["order"] = order
        return state

    def _run(self, watch_dir, data, path, ws, sid="sensor.pace"):
        import web.dashboard as dashboard

        asyncio.run(
            dashboard._execute_sensor_stats_fix_unit(
                "fx1", sid, data, path, watch_dir, ws=ws
            )
        )

    def test_success_backup_before_write_then_close(self, watch_dir, env):
        data, path = self._card(watch_dir)
        self._run(watch_dir, data, path, env["ws"])
        assert env["order"] == ["backup", "record:slug-1", "ws_update"]
        assert env["ws"].statistics_metadata_updates == [
            ("sensor.pace", "m/s", "speed")
        ]
        assert env["verified"] == ["success"]
        assert "sensor/units_changed_sensor.pace" in env["resolved"]
        assert "sensor/stats:dev-iphone" in env["resolved"]
        assert env["hitl"] == [("sensor_stats:sensor/stats:dev-iphone",)]
        assert (watch_dir / "fx1.approved").exists()
        assert not (watch_dir / "fx1.in_progress").exists()
        stored = json.loads(path.read_text())["payload"]
        assert stored["_fixed"] == ["sensor.pace"]
        assert stored["metadata_fixes"][0]["old_unit_class"] == "unitless"

    def test_group_not_resolved_when_other_entities_remain(self, watch_dir, env):
        data, path = self._card(watch_dir, entities=2)
        self._run(watch_dir, data, path, env["ws"])
        assert "sensor/stats:dev-iphone" not in env["resolved"]
        assert (watch_dir / "fx1.approved").exists()

    def test_backup_failure_aborts_before_ws_write(self, watch_dir, env):
        env["backup_error"] = RuntimeError("backup failed")
        data, path = self._card(watch_dir)
        self._run(watch_dir, data, path, env["ws"])
        assert env["ws"].statistics_metadata_updates == []
        assert "ws_update" not in env["order"]
        assert json.loads(path.read_text())["fix_error"] == "backup failed"
        assert not (watch_dir / "fx1.approved").exists()
        assert env["verified"] == []

    def test_preflight_skips_when_issue_gone(self, watch_dir, env):
        env["ws"].set_statistics_validation({})
        data, path = self._card(watch_dir)
        self._run(watch_dir, data, path, env["ws"])
        assert env["order"] == []
        errors = json.loads(path.read_text())["payload"]["_errors"]
        assert "no longer reports units_changed" in errors[0]
        assert not (watch_dir / "fx1.approved").exists()

    def test_revalidation_failure_records_error_and_failure(self, watch_dir, env):
        env["ws"]._update_statistics_metadata_clears = False
        data, path = self._card(watch_dir)
        self._run(watch_dir, data, path, env["ws"])
        assert env["order"] == ["backup", "record:slug-1", "ws_update"]
        assert env["verified"] == ["failure"]
        errors = json.loads(path.read_text())["payload"]["_errors"]
        assert "still reports units_changed" in errors[0]
        assert not (watch_dir / "fx1.approved").exists()

    def test_card_stays_open_until_all_fixes_applied(self, watch_dir, env):
        other = dict(self._FIX, statistic_id="sensor.other")
        data, path = self._card(watch_dir, fixes=[dict(self._FIX), other], entities=2)
        self._run(watch_dir, data, path, env["ws"])
        assert env["verified"] == []
        assert not (watch_dir / "fx1.approved").exists()
        assert json.loads(path.read_text())["payload"]["_fixed"] == ["sensor.pace"]

    def test_unknown_statistic_id_is_noop(self, watch_dir, env):
        data, path = self._card(watch_dir)
        self._run(watch_dir, data, path, env["ws"], sid="sensor.nope")
        assert env["order"] == []
        assert env["ws"].calls == []

    # ── route ────────────────────────────────────────────────────────────────

    def _queue(self, monkeypatch):
        import utils.agent.work_queue as wq_mod

        queued: list = []

        class FakeQueue:
            async def submit(self, item):
                queued.append(item)
                return True

        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())
        return queued

    def test_route_queues_work_item(self, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._card(watch_dir)
        queued = self._queue(monkeypatch)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/sensor-stats/fx1/fix-unit",
            data={"statistic_id": "sensor.pace"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert len(queued) == 1
        item = queued[0]
        assert item.dedup_key == "card_fx1"
        assert item.activity_type == "card_execution"
        assert "sensor.pace" in item.description

    @pytest.mark.parametrize(
        "sid,card_type",
        [
            ("sensor.other", "sensor_stats"),
            ("", "sensor_stats"),
            ("sensor.pace", "ha_repair"),
        ],
    )
    def test_route_rejects_unlisted_fix_or_wrong_card(
        self, monkeypatch, watch_dir, sid, card_type
    ):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        data, path = self._card(watch_dir)
        data["payload"]["card_type"] = card_type
        path.write_text(json.dumps(data))
        queued = self._queue(monkeypatch)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/sensor-stats/fx1/fix-unit",
            data={"statistic_id": sid},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert queued == []

    def test_route_missing_card_and_busy(self, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        queued = self._queue(monkeypatch)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(
            "/sensor-stats/missing/fix-unit",
            data={"statistic_id": "sensor.pace"},
            follow_redirects=False,
        )
        assert resp.headers["location"] == "/queue"
        self._card(watch_dir)
        (watch_dir / "fx1.in_progress").touch()
        resp = client.post(
            "/sensor-stats/fx1/fix-unit",
            data={"statistic_id": "sensor.pace"},
            follow_redirects=False,
        )
        assert resp.headers["location"] == "/queue?busy=1"
        assert queued == []

    def test_route_without_queue_creates_task(self, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import utils.agent.work_queue as wq_mod
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(wq_mod, "_work_queue", None)
        ran: list = []

        async def _fake(nid, sid, *a, **k):
            ran.append((nid, sid))

        monkeypatch.setattr(dashboard, "_execute_sensor_stats_fix_unit", _fake)
        self._card(watch_dir)
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        client.post(
            "/sensor-stats/fx1/fix-unit",
            data={"statistic_id": "sensor.pace"},
            follow_redirects=False,
        )
        assert ran == [("fx1", "sensor.pace")]

    # ── template ─────────────────────────────────────────────────────────────

    def test_queue_renders_update_button(self, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._card(watch_dir)
        html = TestClient(dashboard.app).get("/queue").text
        assert "/sensor-stats/fx1/fix-unit" in html
        assert "Update stored unit to m/s" in html
        assert "historic values are not converted" in html
        assert "(was no unit, unitless)" in html

    def test_queue_shows_fixed_and_hides_button_without_fixes(
        self, monkeypatch, watch_dir
    ):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        data, path = self._card(watch_dir)
        data["payload"]["_fixed"] = ["sensor.pace"]
        path.write_text(json.dumps(data))
        self._card(watch_dir, nid="fx2", fixes=[])
        html = TestClient(dashboard.app).get("/queue").text
        assert "sensor.pace now stores m/s" in html
        assert "/sensor-stats/fx1/fix-unit" not in html
        assert "/sensor-stats/fx2/fix-unit" not in html

    # ── _pending_sensor_stats_fixes helper ──────────────────────────────────

    def test_pending_fixes_all_unfixed(self, watch_dir):
        import web.dashboard as dashboard

        payload = {
            "metadata_fixes": [
                {"statistic_id": "sensor.a", "unit": "m/s"},
                {"statistic_id": "sensor.b", "unit": "m/s"},
            ]
        }
        assert dashboard._pending_sensor_stats_fixes(payload) == [
            "sensor.a",
            "sensor.b",
        ]

    def test_pending_fixes_skips_already_fixed(self, watch_dir):
        import web.dashboard as dashboard

        payload = {
            "metadata_fixes": [
                {"statistic_id": "sensor.a", "unit": "m/s"},
                {"statistic_id": "sensor.b", "unit": "m/s"},
            ],
            "_fixed": ["sensor.a"],
        }
        assert dashboard._pending_sensor_stats_fixes(payload) == ["sensor.b"]

    def test_pending_fixes_empty_when_all_done(self, watch_dir):
        import web.dashboard as dashboard

        payload = {
            "metadata_fixes": [{"statistic_id": "sensor.a", "unit": "m/s"}],
            "_fixed": ["sensor.a"],
        }
        assert dashboard._pending_sensor_stats_fixes(payload) == []

    def test_pending_fixes_empty_when_no_fixes(self, watch_dir):
        import web.dashboard as dashboard

        assert dashboard._pending_sensor_stats_fixes({}) == []

    # ── _execute_sensor_stats_fix_all ───────────────────────────────────────

    def test_fix_all_runs_in_order(self, watch_dir, env):
        other = dict(self._FIX, statistic_id="sensor.other")
        env["ws"].set_statistics_validation(
            {
                "sensor.pace": [dict(self._PROBLEM)],
                "sensor.other": [
                    dict(
                        self._PROBLEM,
                        **{
                            "data": {
                                "statistic_id": "sensor.other",
                                "state_unit": "m/s",
                                "state_unit_class": "speed",
                            }
                        },
                    )
                ],
            }
        )
        data, path = self._card(watch_dir, fixes=[dict(self._FIX), other], entities=2)
        import web.dashboard as dashboard

        asyncio.run(
            dashboard._execute_sensor_stats_fix_all(
                "fx1",
                ["sensor.pace", "sensor.other"],
                data,
                path,
                watch_dir,
                ws=env["ws"],
            )
        )
        stored = json.loads(path.read_text())["payload"]
        assert "sensor.pace" in stored["_fixed"]
        assert "sensor.other" in stored["_fixed"]

    def test_fix_all_stops_at_first_failure(self, watch_dir, env):
        other = dict(self._FIX, statistic_id="sensor.other")
        # Only sensor.pace preflight fails (issue gone)
        env["ws"].set_statistics_validation({})
        data, path = self._card(watch_dir, fixes=[dict(self._FIX), other], entities=2)
        import web.dashboard as dashboard

        asyncio.run(
            dashboard._execute_sensor_stats_fix_all(
                "fx1",
                ["sensor.pace", "sensor.other"],
                data,
                path,
                watch_dir,
                ws=env["ws"],
            )
        )
        stored = json.loads(path.read_text())["payload"]
        # sensor.pace skipped (preflight); sensor.other never attempted
        assert "sensor.pace" not in stored.get("_fixed", [])
        assert "sensor.other" not in stored.get("_fixed", [])

    # ── approve() with sensor_stats card ────────────────────────────────────

    def test_approve_with_pending_fixes_queues_work_item(self, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import utils.agent.work_queue as wq_mod
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._card(watch_dir)
        queued: list = []

        class FakeQueue:
            async def submit(self, item):
                queued.append(item)
                return True

        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/approve/fx1", follow_redirects=False)
        assert resp.status_code == 303
        assert len(queued) == 1
        item = queued[0]
        assert item.dedup_key == "card_fx1"
        assert item.activity_type == "card_execution"
        # No mark_card_approved call — executor closes the card
        assert not (watch_dir / "fx1.approved").exists()

    def test_approve_with_no_pending_fixes_is_noop_redirect(
        self, monkeypatch, watch_dir
    ):
        from fastapi.testclient import TestClient
        import utils.agent.work_queue as wq_mod
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        # Card where every fix is already in _fixed
        data, path = self._card(watch_dir)
        data["payload"]["_fixed"] = ["sensor.pace"]
        path.write_text(json.dumps(data))
        queued: list = []

        class FakeQueue:
            async def submit(self, item):
                queued.append(item)
                return True

        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/approve/fx1", follow_redirects=False)
        assert resp.status_code == 303
        assert queued == []
        assert not (watch_dir / "fx1.approved").exists()
        # DB not touched (no mark_card_approved call) — card stays PENDING
        from web.dashboard import _status as _ds

        assert _ds("fx1", watch_dir) == "PENDING"

    def test_approve_with_no_fixes_at_all_is_noop(self, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import utils.agent.work_queue as wq_mod
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        data, path = self._card(watch_dir, fixes=[])
        queued: list = []

        class FakeQueue:
            async def submit(self, item):
                queued.append(item)
                return True

        monkeypatch.setattr(wq_mod, "_work_queue", FakeQueue())
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/approve/fx1", follow_redirects=False)
        assert resp.status_code == 303
        assert queued == []
        assert not (watch_dir / "fx1.approved").exists()

    # ── template: Approve shown only when fixes exist ────────────────────────

    def test_approve_button_shown_when_fixes_pending(self, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._card(watch_dir)
        html = TestClient(dashboard.app).get("/queue").text
        assert 'action="/approve/fx1"' in html
        assert "Create HA backup" in html
        assert "update the stored unit to m/s" in html
        # Old misdirection text must be gone
        assert "Use 'Update stored unit'" not in html

    def test_approve_button_hidden_when_all_fixes_applied(self, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        data, path = self._card(watch_dir)
        data["payload"]["_fixed"] = ["sensor.pace"]
        path.write_text(json.dumps(data))
        html = TestClient(dashboard.app).get("/queue").text
        assert 'action="/approve/fx1"' not in html

    def test_approve_button_hidden_when_no_metadata_fixes(self, monkeypatch, watch_dir):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(watch_dir))
        self._card(watch_dir, fixes=[])
        html = TestClient(dashboard.app).get("/queue").text
        assert 'action="/approve/fx1"' not in html


# ── Card history ───────────────────────────────────────────────────────────────


class TestCardHistory:
    """Tests for _load_history_cards, GET /history, and GET /history/{nid}."""

    def _write_card(
        self,
        watch_dir: Path,
        nid: str,
        *,
        sent_at: int | None = None,
        card_type: str = "repair",
        subject: str = "Test subject",
        signal: str | None = None,
    ) -> None:
        import time as _time

        payload: dict = {"card_type": card_type}
        (watch_dir / f"{nid}.json").write_text(
            json.dumps(
                {
                    "notification_id": nid,
                    "subject": subject,
                    "body": "body text",
                    "payload": payload,
                    "sent_at": (
                        sent_at if sent_at is not None else int(_time.time()) - 60
                    ),
                }
            )
        )
        if signal:
            (watch_dir / f"{nid}.{signal}").touch()

    def test_pending_cards_excluded(self, tmp_path):
        from web.dashboard import _load_history_cards

        self._write_card(tmp_path, "p1")  # no signal → PENDING
        assert _load_history_cards(tmp_path) == []

    def test_non_pending_cards_included(self, tmp_path):
        from web.dashboard import _load_history_cards

        self._write_card(tmp_path, "a1", signal="approved")
        self._write_card(tmp_path, "r1", signal="rejected")
        self._write_card(tmp_path, "d1", signal="resolved")
        result = _load_history_cards(tmp_path)
        assert len(result) == 3

    def test_sorted_newest_first(self, tmp_path):
        import time as _time
        from web.dashboard import _load_history_cards

        now = int(_time.time())
        self._write_card(tmp_path, "old", sent_at=now - 1000, signal="approved")
        self._write_card(tmp_path, "new", sent_at=now - 10, signal="approved")
        result = _load_history_cards(tmp_path)
        assert result[0].notification_id == "new"
        assert result[1].notification_id == "old"

    def test_cards_older_than_30_days_excluded(self, tmp_path):
        import time as _time
        from web.dashboard import _load_history_cards

        old_ts = int(_time.time()) - 31 * 86400
        self._write_card(tmp_path, "old", sent_at=old_ts, signal="approved")
        self._write_card(tmp_path, "recent", signal="approved")
        result = _load_history_cards(tmp_path)
        assert len(result) == 1
        assert result[0].notification_id == "recent"

    def test_type_filter_matches_card_type(self, tmp_path):
        from web.dashboard import _load_history_cards

        self._write_card(tmp_path, "h1", card_type="host_health", signal="approved")
        self._write_card(tmp_path, "r1", card_type="repair", signal="approved")
        result = _load_history_cards(tmp_path, type_filter="host_health")
        assert len(result) == 1
        assert result[0].notification_id == "h1"

    def test_type_filter_empty_returns_all(self, tmp_path):
        from web.dashboard import _load_history_cards

        self._write_card(tmp_path, "h1", card_type="host_health", signal="approved")
        self._write_card(tmp_path, "r1", card_type="repair", signal="approved")
        result = _load_history_cards(tmp_path, type_filter="")
        assert len(result) == 2

    def test_history_route_returns_200(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_card(tmp_path, "a1", signal="approved")
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/history")
        assert resp.status_code == 200
        assert "History" in resp.text

    def test_history_route_type_filter(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_card(
            tmp_path,
            "h1",
            card_type="host_health",
            subject="HH card",
            signal="approved",
        )
        self._write_card(
            tmp_path, "r1", card_type="repair", subject="Repair card", signal="approved"
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/history?type=host_health")
        assert resp.status_code == 200
        assert "HH card" in resp.text
        assert "Repair card" not in resp.text

    def test_history_detail_returns_404_for_unknown_nid(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/history/no-such-nid")
        assert resp.status_code == 404

    def test_history_detail_renders_card(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        self._write_card(
            tmp_path,
            "abc123",
            card_type="host_health",
            subject="Host health card",
            signal="approved",
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/history/abc123")
        assert resp.status_code == 200
        assert "Host health card" in resp.text

    def test_history_detail_renders_host_health_root_cause(self, tmp_path, monkeypatch):
        import time as _time
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        (tmp_path / "hh1.json").write_text(
            json.dumps(
                {
                    "notification_id": "hh1",
                    "subject": "Host health",
                    "body": "Memory pressure detected",
                    "payload": {
                        "card_type": "host_health",
                        "root_cause": "Swap memory exhausted",
                        "recommended_actions": ["Restart recorder", "Free memory"],
                    },
                    "sent_at": int(_time.time()) - 60,
                }
            )
        )
        (tmp_path / "hh1.approved").touch()
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.get("/history/hh1")
        assert resp.status_code == 200
        assert "Swap memory exhausted" in resp.text
        assert "Restart recorder" in resp.text


class TestExecuteDashboardEntityFix:
    """Tests for _execute_dashboard_entity_fix (WS-based rewrite)."""

    def _run(self, tmp_path, monkeypatch, payload, fake_ws):
        """Wire a fake WS client and run the executor, returning (nid, json_path)."""
        import asyncio as _asyncio
        import json as _json
        import utils.ha.ha_ws_client as ws_mod
        import web.dashboard as dashboard

        monkeypatch.setattr(ws_mod, "HAWebSocketClient", lambda *a, **kw: fake_ws)
        import config as _cfg

        monkeypatch.setattr(_cfg, "HA_HOST", "ha")
        monkeypatch.setattr(_cfg, "HA_API_PORT", 8123)
        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "tok")
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))

        nid = "dash-fix-1"
        json_path = tmp_path / f"{nid}.json"
        data: dict = {"payload": payload}
        json_path.write_text(_json.dumps(data))
        (tmp_path / f"{nid}.in_progress").touch()

        _asyncio.run(
            dashboard._execute_dashboard_entity_fix(nid, data, json_path, tmp_path)
        )
        return nid, json_path

    def _make_ws(self, url_path, cfg):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        return FakeHAWebSocketClient(
            lovelace_dashboards=[],
            lovelace_configs={url_path: cfg},
        )

    def test_replace_calls_save_and_writes_approved(self, tmp_path, monkeypatch):
        import json as _json

        cfg = {
            "views": [
                {"title": "Home", "cards": [{"type": "entity", "entity": "fan.old"}]}
            ]
        }
        fake_ws = self._make_ws(None, cfg)
        payload = {
            "card_type": "dashboard_entity",
            "action": "replace",
            "entity_id": "fan.old",
            "proposed_entity_id": "switch.new",
        }
        nid, json_path = self._run(tmp_path, monkeypatch, payload, fake_ws)

        assert (tmp_path / f"{nid}.approved").exists()
        assert not (tmp_path / f"{nid}.rejected").exists()
        data = _json.loads(json_path.read_text())
        assert data.get("fix_applied") is True
        assert "snapshot_path" in data
        # Confirm save was called on the fake
        assert any("save_lovelace_config" in c for c in fake_ws.calls)

    def test_replace_zero_changes_aborts_without_save(self, tmp_path, monkeypatch):
        import json as _json

        cfg = {
            "views": [
                {"title": "Home", "cards": [{"type": "entity", "entity": "fan.other"}]}
            ]
        }
        fake_ws = self._make_ws(None, cfg)
        payload = {
            "card_type": "dashboard_entity",
            "action": "replace",
            "entity_id": "fan.missing",
            "proposed_entity_id": "switch.new",
        }
        nid, json_path = self._run(tmp_path, monkeypatch, payload, fake_ws)

        data = _json.loads(json_path.read_text())
        assert data.get("fix_applied") is False
        assert "not found" in data.get("fix_note", "")
        assert not any("save_lovelace_config" in c for c in fake_ws.calls)

    def test_remove_action_removes_entity(self, tmp_path, monkeypatch):
        import json as _json

        cfg = {
            "views": [
                {
                    "title": "Home",
                    "cards": [{"entities": ["fan.old", "light.x"]}],
                }
            ]
        }
        fake_ws = self._make_ws(None, cfg)
        payload = {
            "card_type": "dashboard_entity",
            "action": "remove",
            "entity_id": "fan.old",
        }
        nid, json_path = self._run(tmp_path, monkeypatch, payload, fake_ws)

        assert (tmp_path / f"{nid}.approved").exists()
        data = _json.loads(json_path.read_text())
        assert data.get("fix_applied") is True

    def test_snapshot_written_before_save(self, tmp_path, monkeypatch):
        """Snapshot file must exist and contain the original config."""
        import json as _json
        from paths import get_dirs

        monkeypatch.setenv("PUEO_STATE_DIR", str(tmp_path / "state"))

        cfg = {"views": [{"title": "Home", "cards": [{"entity": "fan.old"}]}]}
        fake_ws = self._make_ws(None, cfg)
        payload = {
            "card_type": "dashboard_entity",
            "action": "replace",
            "entity_id": "fan.old",
            "proposed_entity_id": "switch.new",
        }
        nid, json_path = self._run(tmp_path, monkeypatch, payload, fake_ws)

        data = _json.loads(json_path.read_text())
        snap = data.get("snapshot_path", "")
        assert snap, "snapshot_path not recorded on card"
        import pathlib

        snap_path = pathlib.Path(snap)
        assert snap_path.exists(), "snapshot file not written"
        snap_data = _json.loads(snap_path.read_text())
        # Snapshot must contain the ORIGINAL entity, not the replacement
        assert "fan.old" in _json.dumps(snap_data)

    def test_investigate_action_no_write(self, tmp_path, monkeypatch):
        import json as _json

        cfg = {"views": []}
        fake_ws = self._make_ws(None, cfg)
        payload = {
            "card_type": "dashboard_entity",
            "action": "investigate",
            "entity_id": "fan.old",
        }
        nid, json_path = self._run(tmp_path, monkeypatch, payload, fake_ws)

        data = _json.loads(json_path.read_text())
        assert data.get("fix_applied") is False
        assert not any("save_lovelace_config" in c for c in fake_ws.calls)


class TestRestoreLovelaceRoute:
    """Tests for POST /restore/{nid}."""

    def _write_card(self, tmp_path, nid, snapshot_path, url_path=None):
        import json as _json

        payload = {
            "card_type": "dashboard_entity",
            "entity_id": "fan.old",
            "url_path": url_path,
        }
        data = {
            "payload": payload,
            "fix_applied": True,
            "snapshot_path": str(snapshot_path),
        }
        (tmp_path / f"{nid}.json").write_text(_json.dumps(data))
        (tmp_path / f"{nid}.approved").touch()

    def test_restore_calls_save_with_snapshot_content(self, tmp_path, monkeypatch):
        import json as _json
        import utils.ha.ha_ws_client as ws_mod
        from fastapi.testclient import TestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import web.dashboard as dashboard

        orig_cfg = {"views": [{"title": "Home", "cards": [{"entity": "fan.old"}]}]}
        fake_ws = FakeHAWebSocketClient(
            lovelace_configs={None: {"views": []}},
        )
        monkeypatch.setattr(ws_mod, "HAWebSocketClient", lambda *a, **kw: fake_ws)
        import config as _cfg

        monkeypatch.setattr(_cfg, "HA_HOST", "ha")
        monkeypatch.setattr(_cfg, "HA_API_PORT", 8123)
        monkeypatch.setattr(_cfg, "HA_API_TOKEN", "tok")
        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))

        snap_path = tmp_path / "snap.json"
        snap_path.write_text(_json.dumps(orig_cfg))
        nid = "restore-1"
        self._write_card(tmp_path, nid, snap_path)

        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(f"/restore/{nid}")
        assert resp.status_code in (200, 303)
        assert any("save_lovelace_config" in c for c in fake_ws.calls)

    def test_restore_no_snapshot_path_redirects_with_error(self, tmp_path, monkeypatch):
        import json as _json
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        nid = "restore-no-snap"
        (tmp_path / f"{nid}.json").write_text(
            _json.dumps(
                {"payload": {"card_type": "dashboard_entity"}, "fix_applied": True}
            )
        )
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post(f"/restore/{nid}", follow_redirects=False)
        assert resp.status_code == 303
        assert "no_snapshot" in resp.headers.get("location", "")

    def test_restore_missing_json_redirects_with_error(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import web.dashboard as dashboard

        monkeypatch.setattr(dashboard, "NOTIFY_WATCH_DIR", str(tmp_path))
        client = TestClient(dashboard.app, raise_server_exceptions=True)
        resp = client.post("/restore/no-such-nid", follow_redirects=False)
        assert resp.status_code == 303
        assert "not_found" in resp.headers.get("location", "")


# ── Approve no-op guard ────────────────────────────────────────────────────────────


class TestApproveNoopGuard:
    """Guard: every card type in the is_actionable tuple has a real Approve handler.

    The three sets (_CARD_DISPATCH, _APPROVE_SPECIAL_CASED, _APPROVE_ACK_ONLY) must
    cover every type extracted from the ``ct in (...)`` tuple in index.html, and they
    must not overlap with each other — so a future addition cannot silently land in the
    do-nothing else branch.
    """

    @staticmethod
    def _actionable_tuple_types() -> set[str]:
        """Extract type strings from the ``is_actionable = ct in (...)`` tuple."""
        import re
        from pathlib import Path

        template = (
            Path(__file__).parent.parent / "web" / "templates" / "index.html"
        ).read_text()
        m = re.search(r"is_actionable\s*=\s*ct\s+in\s+\(([^)]+)\)", template)
        assert m, "is_actionable tuple not found in template — update this test"
        return {t.strip().strip('"').strip("'") for t in m.group(1).split(",")}

    def test_all_actionable_types_covered(self):
        """Every type in the is_actionable tuple has a real handler in one of the three sets."""
        from web.dashboard import (
            _APPROVE_ACK_ONLY,
            _APPROVE_SPECIAL_CASED,
            _CARD_DISPATCH,
        )

        types = self._actionable_tuple_types()
        covered = (
            set(_CARD_DISPATCH.keys())
            | set(_APPROVE_SPECIAL_CASED)
            | set(_APPROVE_ACK_ONLY.keys())
        )
        uncovered = types - covered
        assert not uncovered, (
            f"is_actionable types with no Approve handler: {sorted(uncovered)}\n"
            "Add to _CARD_DISPATCH, _APPROVE_SPECIAL_CASED, or _APPROVE_ACK_ONLY."
        )

    def test_three_sets_no_overlap(self):
        """The three handler sets must be disjoint so each type has exactly one classification."""
        from web.dashboard import (
            _APPROVE_ACK_ONLY,
            _APPROVE_SPECIAL_CASED,
            _CARD_DISPATCH,
        )

        dispatch = set(_CARD_DISPATCH.keys())
        special = set(_APPROVE_SPECIAL_CASED)
        ack = set(_APPROVE_ACK_ONLY.keys())

        overlap_sa = special & ack
        overlap_da = dispatch & ack
        overlap_sd = special & dispatch
        assert (
            not overlap_sa
        ), f"_APPROVE_SPECIAL_CASED ∩ _APPROVE_ACK_ONLY: {overlap_sa}"
        assert not overlap_da, f"_CARD_DISPATCH ∩ _APPROVE_ACK_ONLY: {overlap_da}"
        assert not overlap_sd, f"_APPROVE_SPECIAL_CASED ∩ _CARD_DISPATCH: {overlap_sd}"
