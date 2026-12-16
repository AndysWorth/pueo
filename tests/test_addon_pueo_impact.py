"""Pueo-impact checks for add-ons Pueo depends on (NetAlertX, #1426)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest

from utils.ha.pueo_dependencies import (
    PUEO_ADDON_DEPENDENCIES,
    addon_dependency_for,
    dependency_term_index,
)
from utils.knowledge.ha_release_report import (
    PueoDependencyHit,
    find_pueo_dependency_hits,
)

_ROOT = Path(__file__).resolve().parent.parent
_NAX_MANIFEST = PUEO_ADDON_DEPENDENCIES["netalertx"]["manifest"]

# The breaking line NetAlertX v26.11.0 shipped (the skipped intermediate release).
_UPSTREAM_BREAKING = (
    "- 🔺PHASING OUT: If you have implemented external applications using the "
    "[OLD API endpoints](https://docs.netalertx.com/API_OLD), please migrate to "
    "the [NEW API endpoints](https://docs.netalertx.com/API/)."
)


def _norm(path: str) -> str:
    return re.sub(r"\{[^}]*\}|<[^>]*>", "{}", path).rstrip("/")


# ── Manifest ─────────────────────────────────────────────────────────────────


class TestAddonManifest:
    def test_every_api_client_path_is_listed(self):
        """Every path NetAlertXAPIClient calls appears in the add-on manifest."""
        text = (_ROOT / "netalertx" / "api_client.py").read_text(encoding="utf-8")
        called = {
            _norm(p) for p in re.findall(r'self\._(?:get|post)\(\s*f?"(/[^"?]*)"', text)
        }
        assert called, "regex found no API client calls"
        listed = {
            _norm(re.sub(r"^[A-Z]+\s+", "", e["path"]))
            for e in _NAX_MANIFEST["rest_paths"]
        }
        assert called - listed == set()

    def test_slug_match_netalertx(self):
        name, entry = addon_dependency_for("db21ed7f_netalertx_fa")
        assert name == "netalertx"
        assert entry is PUEO_ADDON_DEPENDENCIES["netalertx"]

    def test_slug_match_component_case_insensitive(self):
        assert addon_dependency_for("NetAlertX_full_access")[0] == "netalertx"

    @pytest.mark.parametrize("slug", ["core_mosquitto", "tailscale", ""])
    def test_slug_no_match(self, slug):
        assert addon_dependency_for(slug) is None

    def test_manifest_terms(self):
        terms = set(dependency_term_index(_NAX_MANIFEST))
        assert {"/devices", "/health", "api endpoints", "app.conf"} <= terms

    def test_upstream_breaking_line_hits_api_term(self):
        hits = find_pueo_dependency_hits([("notes", _UPSTREAM_BREAKING)], _NAX_MANIFEST)
        assert [h.dependency for h in hits] == ["api endpoints"]
        assert "OLD API endpoints" in hits[0].snippet

    def test_feature_lines_do_not_hit(self):
        text = (
            "- Health checks now report when application state is missing or stale.\n"
            "- LDAP authentication support"
        )
        assert find_pueo_dependency_hits([("notes", text)], _NAX_MANIFEST) == []

    def test_listed_path_hit_is_specific(self):
        text = "- The /devices endpoint returns a new field."
        hits = find_pueo_dependency_hits([("notes", text)], _NAX_MANIFEST)
        assert [h.dependency for h in hits] == ["/devices"]

    def test_change_verb_covers_phasing_out_via_migrate(self):
        """The upstream wording carries 'migrate', which the change-verb regex knows."""
        no_verb = "- See the API endpoints page for details."
        assert find_pueo_dependency_hits([("n", no_verb)], _NAX_MANIFEST) == []


# ── Seed ─────────────────────────────────────────────────────────────────────


class TestAddonPueoSeed:
    def test_seed_registered_and_reachable(self):
        from utils.knowledge.runbook_distiller import _sig_specificity
        from utils.knowledge.runbook_signature import sig_update
        from utils.knowledge.strategy_seeder import _SEED_PROMPTS

        assert "seed_update_addon_pueo_impact.md" in {f for f, _, _ in _SEED_PROMPTS}
        sig = sig_update("addon_pueo", "api endpoints")
        assert _sig_specificity("update:addon_pueo:*", sig)[0]
        assert not _sig_specificity("update:core_pueo:*", sig)[0]

    def test_seed_has_old_vs_new_api_rule(self):
        text = (_ROOT / "prompts" / "seed_update_addon_pueo_impact.md").read_text(
            encoding="utf-8"
        )
        assert "signature: update:addon_pueo:*" in text
        assert "Old vs new API" in text


# ── Analysis routing ─────────────────────────────────────────────────────────


def _update(component="netalertx_full_access"):
    return SimpleNamespace(
        entity_id=f"update.{component}_update",
        component=component,
        installed_version="26.10.28",
        latest_version="26.11.1",
        release_url=None,
        release_summary=None,
    )


def _executor(notes_output="", success=True, raises=None):
    ex = MagicMock()
    if raises is not None:
        ex._get_update_release_notes = AsyncMock(side_effect=raises)
    else:
        ex._get_update_release_notes = AsyncMock(
            return_value=SimpleNamespace(
                success=success, output=notes_output, error="" if success else "x"
            )
        )
    return ex


class TestRunAddonPueoImpact:
    def _run(self, ex, slug):
        from agents import ha_update_manager as hum

        with mock.patch.object(
            hum, "_run_pueo_impact_sessions", AsyncMock()
        ) as sessions:
            asyncio.run(hum._run_addon_pueo_impact(ex, _update(), slug))
        return sessions

    def test_non_dependency_addon_is_skipped(self):
        ex = _executor(_UPSTREAM_BREAKING)
        sessions = self._run(ex, "core_mosquitto")
        ex._get_update_release_notes.assert_not_called()
        sessions.assert_not_called()

    def test_netalertx_with_hit_runs_sessions(self):
        ex = _executor("# Upstream v26.11.0\n" + _UPSTREAM_BREAKING)
        sessions = self._run(ex, "db21ed7f_netalertx_fa")
        ex.clear_pueo_impact_state.assert_called_once()
        ex._get_update_release_notes.assert_awaited_once_with("26.11.1")
        sessions.assert_awaited_once()
        args = sessions.await_args.args
        assert set(args[1]) == {"api endpoints"}
        assert args[2] is _NAX_MANIFEST
        assert args[3] == "addon_pueo"
        assert args[4] == "update.netalertx_full_access_update"

    def test_netalertx_without_hits_runs_no_session(self):
        ex = _executor("- Health checks now run as the container user.")
        sessions = self._run(ex, "db21ed7f_netalertx_fa")
        sessions.assert_not_called()

    def test_notes_unavailable_runs_no_session(self):
        ex = _executor("", success=False)
        sessions = self._run(ex, "db21ed7f_netalertx_fa")
        sessions.assert_not_called()

    def test_notes_exception_runs_no_session(self):
        ex = _executor(raises=RuntimeError("boom"))
        sessions = self._run(ex, "db21ed7f_netalertx_fa")
        sessions.assert_not_called()


class _FakeLoop:
    """AgentLoop stand-in: records the signature and optionally stores a verdict."""

    calls: list = []
    verdict: str | None = "no_impact"

    def __init__(self, **kwargs):
        self.executor = kwargs["tool_executor"]

    async def run(self, context, signature="", subject_key=""):
        type(self).calls.append((signature, subject_key, context))
        if type(self).verdict:
            self.executor._finish_pueo_impact(
                verdict=type(self).verdict, reason="old API only"
            )
        outcome = "success" if type(self).verdict else "finish_invalid"
        return SimpleNamespace(outcome=outcome, stuck_reason="output_truncated")


class TestRunPueoImpactSessions:
    def _run(self, verdict):
        from agents import ha_update_manager as hum
        from utils.agent.tool_executor import ToolExecutor

        ex = ToolExecutor(
            ha_ssh_client=MagicMock(), gate=MagicMock(), notifier=MagicMock()
        )
        _FakeLoop.calls = []
        _FakeLoop.verdict = verdict
        hit = PueoDependencyHit(
            dependency="api endpoints",
            kind="api",
            source="release_notes",
            snippet=_UPSTREAM_BREAKING,
        )
        with (
            mock.patch("utils.agent.agent_loop.AgentLoop", _FakeLoop),
            mock.patch(
                "utils.llm.llm_factory.make_llm_client", return_value=MagicMock()
            ),
            mock.patch(
                "utils.agent.work_queue.get_work_queue_or_none", return_value=None
            ),
        ):
            asyncio.run(
                hum._run_pueo_impact_sessions(
                    ex,
                    {"api endpoints": [hit]},
                    _NAX_MANIFEST,
                    "addon_pueo",
                    "update.netalertx_full_access_update",
                )
            )
        return ex

    def test_verdict_stored_with_addon_signature(self):
        ex = self._run("no_impact")
        assert ex._pueo_verdicts["api endpoints"]["verdict"] == "no_impact"
        sig, subject, context = _FakeLoop.calls[0]
        assert sig == "update:addon_pueo:api_endpoints"
        assert subject == "update.netalertx_full_access_update"
        assert "uses only the NEW API" in context
        assert "OLD API endpoints" in context

    def test_no_verdict_falls_back_to_dev_check(self):
        ex = self._run(None)
        assert len(_FakeLoop.calls) == 2  # one retry
        v = ex._pueo_verdicts["api endpoints"]
        assert v["verdict"] == "dev_check"
        assert v["reason"] == "assessment did not complete"

    def test_carried_over_verdict_is_skipped(self):
        from agents import ha_update_manager as hum

        ex = MagicMock()
        ex._pueo_verdicts = {"api endpoints": {"verdict": "no_impact"}}
        with mock.patch("utils.agent.agent_loop.AgentLoop") as loop:
            asyncio.run(
                hum._run_pueo_impact_sessions(
                    ex, {"api endpoints": []}, _NAX_MANIFEST, "addon_pueo", "e"
                )
            )
        loop.assert_not_called()


# ── Post-update link check ───────────────────────────────────────────────────


class _FakeNaxAPI:
    def __init__(self, health_failures=0, devices_exc=None, devices=None):
        self.token = ""
        self.health_failures = health_failures
        self.health_calls = 0
        self.devices_exc = devices_exc
        self.devices = devices if devices is not None else [{"mac": "a"}, {"mac": "b"}]

    def set_token(self, token):
        self.token = token

    async def get_about(self):
        self.health_calls += 1
        if self.health_calls <= self.health_failures:
            raise ConnectionError("connection refused")
        return {"ok": True}

    async def get_devices(self):
        if self.devices_exc:
            raise self.devices_exc
        return self.devices


def _check(api, token="tok", configured="tok", attempts=3):
    from netalertx.link_check import check_netalertx_link

    sleeps: list = []

    async def _read(_ssh, _slug):
        return token

    async def _sleep(s):
        sleeps.append(s)

    result = asyncio.run(
        check_netalertx_link(
            MagicMock(),
            "db21ed7f_netalertx_fa",
            api,
            configured_token=configured,
            attempts=attempts,
            delay_seconds=5,
            _read_token=_read,
            _sleep=_sleep,
        )
    )
    return result, sleeps


class TestNetAlertXLinkCheck:
    def test_ok(self):
        api = _FakeNaxAPI()
        result, sleeps = _check(api)
        assert result.ok and result.device_count == 2
        assert result.steps == ["token", "health", "devices"]
        assert api.token == "tok"
        assert sleeps == []
        assert "link OK (2 devices)" in result.summary()

    def test_health_retried_until_up(self):
        result, sleeps = _check(_FakeNaxAPI(health_failures=2))
        assert result.ok
        assert sleeps == [5, 5]

    def test_health_fails_after_attempts(self):
        result, _ = _check(_FakeNaxAPI(health_failures=9))
        assert not result.ok
        assert result.failed_step == "health"
        assert "ConnectionError" in result.detail
        assert "broken at step 'health'" in result.summary()

    def test_devices_fail(self):
        result, _ = _check(_FakeNaxAPI(devices_exc=ValueError("bad json")))
        assert not result.ok and result.failed_step == "devices"
        assert result.steps == ["token", "health"]

    def test_no_token_anywhere(self):
        result, _ = _check(_FakeNaxAPI(), token="", configured="")
        assert not result.ok and result.failed_step == "token"

    def test_configured_token_used_when_db_read_empty(self):
        api = _FakeNaxAPI()
        result, _ = _check(api, token="", configured="cfg")
        assert result.ok and api.token == "cfg" and not result.token_changed

    def test_token_changed_reported(self):
        result, _ = _check(_FakeNaxAPI(), token="new", configured="old")
        assert result.ok and result.token_changed
        assert "API token changed" in result.summary()
        assert result.as_payload()["token_changed"] is True

    def test_token_read_exception_falls_back(self):
        from netalertx.link_check import check_netalertx_link

        async def _boom(_ssh, _slug):
            raise OSError("sftp")

        api = _FakeNaxAPI()
        result = asyncio.run(
            check_netalertx_link(
                MagicMock(), "s", api, configured_token="cfg", _read_token=_boom
            )
        )
        assert result.ok and api.token == "cfg"

    def test_default_token_reader_used(self):
        from netalertx.link_check import check_netalertx_link

        with mock.patch(
            "netalertx.token.read_api_token", AsyncMock(return_value="t")
        ) as rd:
            result = asyncio.run(
                check_netalertx_link(MagicMock(), "s", _FakeNaxAPI(), attempts=1)
            )
        rd.assert_awaited_once()
        assert result.ok


class TestPostUpdateLinkCheck:
    def test_non_dependency_returns_none(self):
        from agents.ha_update_manager import _post_update_link_check

        check = AsyncMock()
        out = asyncio.run(
            _post_update_link_check(_update("mosquitto"), MagicMock(), "", check)
        )
        assert out is None
        check.assert_not_called()

    def test_netalertx_runs_check(self):
        from agents.ha_update_manager import _post_update_link_check
        from netalertx.link_check import NetAlertXLinkCheck

        check = AsyncMock(return_value=NetAlertXLinkCheck(ok=True, device_count=3))
        out = asyncio.run(
            _post_update_link_check(
                _update(), MagicMock(), "db21ed7f_netalertx_fa", check
            )
        )
        assert out.ok
        assert check.await_args.args[1] == "db21ed7f_netalertx_fa"

    def test_check_exception_reports_broken(self):
        from agents.ha_update_manager import _post_update_link_check

        check = AsyncMock(side_effect=RuntimeError("boom"))
        out = asyncio.run(_post_update_link_check(_update(), MagicMock(), "", check))
        assert not out.ok and out.failed_step == "check"


class TestPostUpdateCardLinkCheck:
    def _send(self, link):
        from agents.ha_update_manager import _send_post_update_card

        notifier = MagicMock()
        notifier.send = AsyncMock()
        asyncio.run(
            _send_post_update_card(
                _update(), notifier, True, "", "", stage="installed", link_check=link
            )
        )
        return notifier.send.await_args.args

    def test_broken_link_in_subject_body_payload(self):
        from netalertx.link_check import NetAlertXLinkCheck

        subject, body, payload = self._send(
            NetAlertXLinkCheck(ok=False, failed_step="health", detail="refused")
        )
        assert subject.endswith("Pueo's NetAlertX link broken")
        assert "broken at step 'health': refused" in body
        assert payload["pueo_link_check"]["failed_step"] == "health"

    def test_ok_link_in_body_only(self):
        from netalertx.link_check import NetAlertXLinkCheck

        subject, body, payload = self._send(NetAlertXLinkCheck(ok=True, device_count=4))
        assert "broken" not in subject
        assert "link OK (4 devices)" in body
        assert payload["pueo_link_check"]["ok"] is True

    def test_no_link_check_no_payload_key(self):
        _subject, _body, payload = self._send(None)
        assert "pueo_link_check" not in payload


class TestExecuteAddonUpdateLinkCheck:
    def test_netalertx_success_runs_link_check(self, tmp_path, pueo_dirs):
        from agents.ha_update_manager import execute_addon_update
        from netalertx.link_check import NetAlertXLinkCheck

        upd = _update()
        upd.entity_picture = "/api/hassio/addons/db21ed7f_netalertx_fa/icon"
        timeline: list = []
        link = NetAlertXLinkCheck(ok=False, failed_step="devices", detail="x")
        check = AsyncMock(return_value=link)
        rest = MagicMock()
        rest.call_service = AsyncMock()
        with (
            mock.patch(
                "agents.ha_agent_advanced.execute_remote_backup",
                AsyncMock(return_value="abc123"),
            ),
            mock.patch("agents.ha_agent_advanced.record_backup_slug"),
            mock.patch("agents.ha_agent_advanced.offload_backup_to_local", AsyncMock()),
            mock.patch(
                "agents.ha_update_manager.get_update_status", AsyncMock(return_value=[])
            ),
            mock.patch(
                "agents.ha_update_manager._poll_addon_update_via_rest",
                AsyncMock(return_value=True),
            ),
            mock.patch(
                "agents.ha_update_manager._send_post_update_card", AsyncMock()
            ) as card,
            mock.patch(
                "utils.core.timeline.write_timeline_event",
                side_effect=lambda *a, **kw: timeline.append(a),
            ),
        ):
            result = asyncio.run(
                execute_addon_update(
                    upd,
                    ssh_client=MagicMock(),
                    notifier=MagicMock(),
                    gate=MagicMock(),
                    ha_rest_client=rest,
                    _link_check=check,
                )
            )
        assert result.success
        assert check.await_args.args[1] == "db21ed7f_netalertx_fa"
        assert card.await_args.kwargs["link_check"] is link
        ev = [a for a in timeline if a[3].get("step") == "pueo_link_check"]
        assert ev and ev[0][0] == "WARNING" and ev[0][3]["failed_step"] == "devices"


@pytest.mark.usefixtures("unreachable_ha_ssh")
class TestUpdateAnalysisRoutesAddonPueoImpact:
    def _run(self, tmp_path, update):
        from agents import ha_update_manager as hum
        from utils.agent.tool_registry import AgentLoopResult
        from utils.hitl.notify import FakeNotifier

        loop = MagicMock()
        loop.run = AsyncMock(return_value=AgentLoopResult(outcome="success"))
        with (
            mock.patch("utils.agent.agent_loop.AgentLoop", return_value=loop),
            mock.patch("utils.agent.supervisor.increment_active_agent"),
            mock.patch("utils.agent.supervisor.decrement_active_agent"),
            mock.patch(
                "utils.agent.supervisor.make_activity_timeline_callback",
                return_value=None,
            ),
            mock.patch(
                "utils.llm.llm_factory.make_llm_client", return_value=MagicMock()
            ),
            mock.patch(
                "utils.agent.work_queue.get_work_queue_or_none", return_value=None
            ),
            mock.patch.object(hum, "HA_API_TOKEN", ""),
            mock.patch.object(
                hum,
                "_resolve_addon_slug",
                AsyncMock(return_value="db21ed7f_netalertx_fa"),
            ),
            mock.patch.object(
                hum, "_addon_changelog_url_for_slug", AsyncMock(return_value=None)
            ),
            mock.patch.object(hum, "_run_addon_pueo_impact", AsyncMock()) as impact,
        ):
            asyncio.run(
                hum._run_update_analysis(update=update, notifier=FakeNotifier())
            )
        return impact

    def test_addon_update_runs_addon_pueo_impact(self, tmp_path, pueo_dirs):
        upd = _update()
        upd.changelog_url = None
        impact = self._run(tmp_path, upd)
        impact.assert_awaited_once()
        assert impact.await_args.args[2] == "db21ed7f_netalertx_fa"

    def test_core_update_skips_addon_pueo_impact(self, tmp_path, pueo_dirs):
        upd = _update("core")
        upd.latest_version = "2026.12.3"
        impact = self._run(tmp_path, upd)
        impact.assert_not_called()
