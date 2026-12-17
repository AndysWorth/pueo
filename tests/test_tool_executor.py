"""Tests for ToolExecutor — enrichment path and _apply_fix payload shape."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

_VALID_YAML = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8123\n"
_PROPOSED_YAML = "homeassistant:\n  name: Home\n\nhttp:\n  server_port: 8124\n"


class _FakeSyncResp:
    """Minimal urllib response mock for urlopen patches."""

    def __init__(self, data: bytes, content_type: str = "") -> None:
        self._data = data
        self.headers: dict[str, str] = (
            {"Content-Type": content_type} if content_type else {}
        )

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class _CapturingFakeLLMClient:
    """Returns caller-supplied JSON; records all calls."""

    def __init__(self, response_json: str) -> None:
        self._response = response_json
        self.calls: list[list[dict]] = []

    async def chat(
        self,
        model: str,
        messages: list[dict],
        options: dict,
        format: dict,
        think=None,
    ) -> dict:
        self.calls.append(list(messages))
        return {"message": {"content": self._response}}

    async def chat_with_tools(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict],
        options: dict | None = None,
    ) -> dict:
        return {"role": "assistant", "content": ""}


def _make_enrichment_json() -> str:
    from utils.agent.tool_registry import FixEnrichment

    return FixEnrichment(
        relevant_config_section="http:\n  server_port: 8123",
        explanation="The server_port value is wrong; 8124 is the correct value.",
        confidence="high",
        suggested_fix_summary="Change server_port from 8123 to 8124.",
    ).model_dump_json()


def _make_executor(*, llm_client=None, notifier=None):
    from utils.agent.autonomy import FakeAutonomyGate
    from utils.hitl.notify import FakeNotifier
    from utils.ha.ssh_client import FakeSSHClient
    from utils.agent.tool_executor import ToolExecutor

    ssh = FakeSSHClient(
        file_contents={"/config/configuration.yaml": _VALID_YAML},
        command_results={
            "ha backup new": (0, "Slug: abc123\n", ""),
            "ha core check": (0, "", ""),
        },
    )
    gate = FakeAutonomyGate(auto_execute_result=False)
    return ToolExecutor(
        ha_ssh_client=ssh,
        gate=gate,
        notifier=notifier or FakeNotifier(),
        llm_client=llm_client,
    )


class TestEnrichFixContext:
    def test_returns_enrichment_when_llm_client_provided(self):
        notifier_obj = None
        from utils.hitl.notify import FakeNotifier

        notifier_obj = FakeNotifier()
        llm = _CapturingFakeLLMClient(_make_enrichment_json())
        executor = _make_executor(llm_client=llm, notifier=notifier_obj)

        result = asyncio.run(
            executor._enrich_fix_context(_VALID_YAML, _PROPOSED_YAML, "Fix port")
        )
        from utils.agent.tool_registry import FixEnrichment

        assert isinstance(result, FixEnrichment)
        assert result.confidence == "high"
        assert "8124" in result.explanation
        assert len(llm.calls) == 1

    def test_returns_none_when_no_llm_client(self):
        executor = _make_executor(llm_client=None)
        result = asyncio.run(
            executor._enrich_fix_context(_VALID_YAML, _PROPOSED_YAML, "Fix port")
        )
        assert result is None

    def test_returns_none_on_parse_failure(self):
        llm = _CapturingFakeLLMClient("not valid json {{{")
        executor = _make_executor(llm_client=llm)
        result = asyncio.run(
            executor._enrich_fix_context(_VALID_YAML, _PROPOSED_YAML, "Fix port")
        )
        assert result is None


class TestApplyFixPayload:
    def _run_apply_fix(self, llm_client):
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier(approve=False)
        executor = _make_executor(llm_client=llm_client, notifier=notifier)

        with patch("utils.repair.yaml_validator.validate_proposed_fix") as mock_val:
            mock_val.return_value = type("R", (), {"is_safe": True, "reasons": []})()
            result = asyncio.run(executor._apply_fix(_PROPOSED_YAML, "Fix port"))

        return result, notifier

    def test_enrichment_in_payload_when_llm_provided(self):
        llm = _CapturingFakeLLMClient(_make_enrichment_json())
        result, notifier = self._run_apply_fix(llm_client=llm)

        assert result.awaiting_approval is True
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["enrichment"] is not None
        assert payload["enrichment"]["confidence"] == "high"
        assert payload["enrichment"]["explanation"] != ""

    def test_enrichment_none_when_no_llm_client(self):
        result, notifier = self._run_apply_fix(llm_client=None)

        assert result.awaiting_approval is True
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["enrichment"] is None

    def test_body_contains_explanation_when_enriched(self):
        llm = _CapturingFakeLLMClient(_make_enrichment_json())
        _, notifier = self._run_apply_fix(llm_client=llm)

        body = notifier.sent[0]["body"]
        assert "8124" in body

    def test_body_falls_back_to_yaml_preview_without_llm(self):
        _, notifier = self._run_apply_fix(llm_client=None)

        body = notifier.sent[0]["body"]
        assert "Proposed fix:" in body


class TestFetchHaDocs:
    """Tests for ToolExecutor._fetch_ha_docs."""

    def _run(
        self,
        domain: str,
        filename: str,
        *,
        provider: str = "local",
        cache: dict | None = None,
        tmp_path=None,
    ):
        """Run _fetch_ha_docs with a temp cache dir and optional pre-seeded files."""
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td) / "ha_source"
            if cache:
                for rel, content in cache.items():
                    dest = cache_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(content)

            with (
                patch(
                    "utils.agent.tool_executor._config_mod.HA_SOURCE_CACHE_DIR",
                    str(cache_dir),
                ),
                patch("utils.agent.tool_executor._config_mod.LLM_PROVIDER", provider),
            ):
                executor = _make_executor()
                return asyncio.run(executor._fetch_ha_docs(domain, filename))

    def test_cache_hit_returns_content_no_http(self):
        result = self._run(
            "zha",
            "manifest.json",
            cache={"zha/manifest.json": '{"domain": "zha"}'},
        )
        assert result.success is True
        assert '"domain": "zha"' in result.output

    def test_local_mode_cache_miss_raises_tool_error(self):
        result = self._run("zha", "manifest.json", provider="local")
        assert result.success is False
        assert "LLM_PROVIDER=local" in result.error

    def test_cloud_mode_live_fetch(self):
        fake_content = b'{"domain": "zha", "name": "Zigbee Home Automation"}'

        with patch("urllib.request.urlopen", return_value=_FakeSyncResp(fake_content)):
            result = self._run("zha", "manifest.json", provider="cloud")
        assert result.success is True
        assert "Zigbee" in result.output

    def test_sensor_py_accessible(self):
        # Previously blocked by allowlist — sensor.py should now be served from cache.
        result = self._run(
            "noaa_tides",
            "sensor.py",
            cache={"noaa_tides/sensor.py": "class NOAATidesSensor: pass"},
        )
        assert result.success is True
        assert "NOAATidesSensor" in result.output

    def test_path_traversal_rejected(self):
        result = self._run("../../../etc", "passwd")
        assert result.success is False
        assert "traversal" in result.error.lower()

    def test_large_response_truncated(self):
        big_content = ("x" * 20_000).encode()
        with patch("urllib.request.urlopen", return_value=_FakeSyncResp(big_content)):
            result = self._run("zha", "sensor.py", provider="cloud")
        assert result.success is True
        from utils.agent.tool_executor import _MAX_HA_DOC_FETCH_CHARS

        assert len(result.output) <= _MAX_HA_DOC_FETCH_CHARS


class TestFetchUrl:
    """Tests for ToolExecutor._fetch_url."""

    # Public IP returned by default DNS mock so hostname URLs pass the SSRF check.
    _PUBLIC_DNS = [
        (2, None, None, None, ("93.184.216.34", 0))
    ]  # 93.184.216.34 = example.com

    def _run(self, url: str, *, allow_wan: bool = True):
        with (
            patch(
                "utils.agent.tool_executor._config_mod.ALLOW_DIAGNOSTIC_WAN", allow_wan
            ),
            patch(
                "utils.agent.tool_executor._config_mod.DIAGNOSTIC_WAN_TIMEOUT_SECONDS",
                10,
            ),
            patch("socket.getaddrinfo", return_value=self._PUBLIC_DNS),
        ):
            executor = _make_executor()
            return asyncio.run(executor._fetch_url(url))

    def test_disallowed_when_config_false(self):
        result = self._run("https://example.com", allow_wan=False)
        assert result.success is False
        assert "ALLOW_DIAGNOSTIC_WAN" in result.error

    def test_private_ip_blocked(self):
        result = self._run("http://192.168.1.1/test")
        assert result.success is False
        assert "Blocked" in result.error

    def test_loopback_blocked(self):
        result = self._run("http://127.0.0.1/test")
        assert result.success is False
        assert "Blocked" in result.error

    def test_non_http_scheme_blocked(self):
        result = self._run("ftp://example.com/file")
        assert result.success is False
        assert "Only http" in result.error

    def test_successful_get(self):
        fake_body = b"OK response body"
        with patch(
            "utils.agent.tool_executor._ssrf_open",
            return_value=_FakeSyncResp(fake_body),
        ):
            result = self._run("https://example.com/api")
        assert result.success is True
        assert "OK response body" in result.output

    def test_truncation(self):
        big_body = ("x" * 10_000).encode()
        with patch(
            "utils.agent.tool_executor._ssrf_open", return_value=_FakeSyncResp(big_body)
        ):
            result = self._run("https://example.com/api")
        assert result.success is True
        from utils.agent.tool_executor import _MAX_FETCH_URL_CHARS

        assert len(result.output) <= _MAX_FETCH_URL_CHARS

    def _run_many(self, urls: list[str], ssrf_open, *, reset_after: int = -1):
        results = []
        with (
            patch("utils.agent.tool_executor._config_mod.ALLOW_DIAGNOSTIC_WAN", True),
            patch(
                "utils.agent.tool_executor._config_mod.DIAGNOSTIC_WAN_TIMEOUT_SECONDS",
                10,
            ),
            patch("utils.agent.tool_executor._ssrf_open", ssrf_open),
            patch("socket.getaddrinfo", return_value=self._PUBLIC_DNS),
        ):
            executor = _make_executor()
            for i, url in enumerate(urls):
                results.append(asyncio.run(executor._fetch_url(url)))
                if i == reset_after:
                    executor.reset()
        return results

    def test_repeat_url_served_from_session_cache(self):
        """A second fetch of the same URL makes no request and says so (#945)."""
        from unittest.mock import MagicMock

        ssrf_open = MagicMock(return_value=_FakeSyncResp(b"CHANGELOG body"))
        url = "https://raw.githubusercontent.com/o/r/main/CHANGELOG.md"
        first, second = self._run_many([url, url], ssrf_open)
        assert ssrf_open.call_count == 1
        assert first.output == "CHANGELOG body"
        assert second.success is True
        assert "Already fetched this URL" in second.output
        assert second.output.endswith("CHANGELOG body")

    def test_different_urls_both_fetched(self):
        from unittest.mock import MagicMock

        ssrf_open = MagicMock(return_value=_FakeSyncResp(b"body"))
        a, b = self._run_many(
            ["https://example.com/a", "https://example.com/b"], ssrf_open
        )
        assert ssrf_open.call_count == 2
        assert "Already fetched" not in b.output

    def test_failed_fetch_not_cached(self):
        from unittest.mock import MagicMock

        ssrf_open = MagicMock(side_effect=[OSError("boom"), _FakeSyncResp(b"ok")])
        url = "https://example.com/flaky"
        first, second = self._run_many([url, url], ssrf_open)
        assert first.success is False
        assert second.output == "ok"
        assert ssrf_open.call_count == 2

    def test_reset_clears_session_cache(self):
        from unittest.mock import MagicMock

        ssrf_open = MagicMock(return_value=_FakeSyncResp(b"body"))
        url = "https://example.com/a"
        _, second = self._run_many([url, url], ssrf_open, reset_after=0)
        assert ssrf_open.call_count == 2
        assert second.output == "body"

    def test_html_response_extracts_body_text(self):
        """HTML with a large nav returns article text, not raw markup."""
        nav = "<nav>" + "navlink " * 500 + "</nav>"
        html = (
            "<html><body>"
            + nav
            + "<article><p>Article content here.</p></article>"
            + "</body></html>"
        ).encode()
        with patch(
            "utils.agent.tool_executor._ssrf_open",
            return_value=_FakeSyncResp(html, "text/html; charset=utf-8"),
        ):
            result = self._run("https://example.com/page")
        assert result.success is True
        assert "Article content here." in result.output
        assert "navlink" not in result.output

    def test_html_fragment_starts_at_heading(self):
        """#fragment in URL starts output at the matching heading id."""
        html = (
            "<html><body><article>"
            "<h2 id='intro'>Introduction</h2><p>Intro text.</p>"
            "<h2 id='breaking-changes'>Breaking changes</h2><p>BC text.</p>"
            "</article></body></html>"
        ).encode()
        with patch(
            "utils.agent.tool_executor._ssrf_open",
            return_value=_FakeSyncResp(html, "text/html"),
        ):
            result = self._run("https://example.com/notes#breaking-changes")
        assert result.success is True
        assert "BC text." in result.output
        assert "Intro text." not in result.output

    def test_non_html_response_unchanged(self):
        """Plain-text response is returned as-is (no HTML extraction)."""
        body = b"plain text body"
        with patch(
            "utils.agent.tool_executor._ssrf_open",
            return_value=_FakeSyncResp(body, "text/plain"),
        ):
            result = self._run("https://example.com/file.txt")
        assert result.success is True
        assert result.output == "plain text body"

    def test_html_fallback_to_raw_when_extractor_empty(self):
        """If the extractor yields nothing, raw HTML is used as fallback."""
        html = b"<html><head><title>Empty</title></head></html>"
        with patch(
            "utils.agent.tool_executor._ssrf_open",
            return_value=_FakeSyncResp(html, "text/html"),
        ):
            result = self._run("https://example.com/empty")
        assert result.success is True
        assert "Empty" in result.output

    # --- SSRF bypass and false-positive hardening tests (#1290) ---

    @pytest.mark.parametrize(
        "url,desc",
        [
            ("http://0.0.0.0/admin", "unspecified address"),
            ("http://169.254.1.1/secret", "link-local IPv4"),
            ("http://[::ffff:127.0.0.1]/secret", "IPv4-mapped loopback"),
            ("http://[::ffff:7f00:1]/secret", "IPv4-mapped loopback hex"),
            ("http://[::1]/secret", "IPv6 loopback"),
            ("http://[fd12:3456::1]/secret", "IPv6 ULA"),
            ("http://[fc00::1]/secret", "IPv6 ULA fc00"),
            ("http://[fe80::1]/secret", "IPv6 link-local"),
        ],
    )
    def test_non_standard_private_ips_blocked(self, url, desc):
        """Bypass forms that the old string-prefix check missed are blocked."""
        result = self._run(url)
        assert result.success is False, f"{desc} should be blocked"
        assert "Blocked" in result.error

    def test_false_positive_fc_hostname_not_blocked(self):
        """A hostname starting with 'fc' or 'fd' is NOT falsely blocked."""
        import socket

        # DNS resolves fcdmv.example.com to a real public IP — must NOT be blocked
        fake_infos = [(socket.AF_INET, None, None, None, ("93.184.216.34", 0))]
        with (
            patch("utils.agent.tool_executor._config_mod.ALLOW_DIAGNOSTIC_WAN", True),
            patch(
                "utils.agent.tool_executor._config_mod.DIAGNOSTIC_WAN_TIMEOUT_SECONDS",
                10,
            ),
            patch("socket.getaddrinfo", return_value=fake_infos),
            patch(
                "utils.agent.tool_executor._ssrf_open",
                return_value=_FakeSyncResp(b"ok"),
            ),
        ):
            executor = _make_executor()
            result = asyncio.run(executor._fetch_url("https://fcdmv.example.com/api"))
        assert result.success is True

    def test_dns_resolves_to_private_blocked(self):
        """A hostname that resolves to a private IP via DNS is blocked."""
        import socket

        # DNS resolves to a private address — must be blocked regardless of hostname
        fake_infos = [(socket.AF_INET, None, None, None, ("192.168.1.100", 0))]
        with (
            patch("utils.agent.tool_executor._config_mod.ALLOW_DIAGNOSTIC_WAN", True),
            patch(
                "utils.agent.tool_executor._config_mod.DIAGNOSTIC_WAN_TIMEOUT_SECONDS",
                10,
            ),
            patch("socket.getaddrinfo", return_value=fake_infos),
        ):
            executor = _make_executor()
            result = asyncio.run(executor._fetch_url("https://evil.attacker.com/steal"))
        assert result.success is False
        assert "Blocked" in result.error

    def test_redirect_to_private_blocked(self):
        """A redirect to a private address is blocked before following."""
        import urllib.error

        def _ssrf_open_redirecting(req, timeout):
            raise urllib.error.URLError(
                "Blocked redirect to private/reserved address '192.168.1.1'"
            )

        with patch(
            "utils.agent.tool_executor._ssrf_open",
            side_effect=_ssrf_open_redirecting,
        ):
            result = self._run("https://external.example.com/redirect")
        assert result.success is False
        assert "Blocked redirect" in result.error


class TestSearchHaDocs:
    """Tests for ToolExecutor._search_ha_docs."""

    def _run(self, query: str, *, allow_wan: bool = True, response_body: bytes = b""):
        with patch(
            "utils.agent.tool_executor._config_mod.ALLOW_DIAGNOSTIC_WAN", allow_wan
        ):
            executor = _make_executor()
            if response_body:
                with patch(
                    "urllib.request.urlopen",
                    return_value=_FakeSyncResp(response_body),
                ):
                    return asyncio.run(executor._search_ha_docs(query))
            return asyncio.run(executor._search_ha_docs(query))

    def _algolia_response(self, hits: list[dict]) -> bytes:
        import json

        return json.dumps({"hits": hits}).encode()

    def test_disallowed_when_config_false(self):
        result = self._run("Lovelace", allow_wan=False)
        assert result.success is False
        assert "ALLOW_DIAGNOSTIC_WAN" in result.error

    def test_no_hits_returns_not_found(self):
        body = self._algolia_response([])
        result = self._run("xyzzy", response_body=body)
        assert result.success is True
        assert "No results" in result.output

    def test_returns_titles_and_urls(self):
        body = self._algolia_response(
            [
                {
                    "hierarchy": {"lvl1": "Lovelace"},
                    "url": "https://www.home-assistant.io/docs/lovelace/",
                    "content": "Lovelace is the dashboard UI for Home Assistant.",
                },
            ]
        )
        result = self._run("Lovelace dashboard", response_body=body)
        assert result.success is True
        assert "Lovelace" in result.output
        assert "home-assistant.io" in result.output

    def test_truncates_to_2000_chars(self):
        long_content = "x" * 5000
        body = self._algolia_response(
            [
                {
                    "hierarchy": {"lvl1": "Test"},
                    "url": "https://www.home-assistant.io/test",
                    "content": long_content,
                },
            ]
        )
        result = self._run("test", response_body=body)
        assert result.success is True
        assert len(result.output) <= 2000

    def test_network_error_returns_failure(self):
        with (
            patch("utils.agent.tool_executor._config_mod.ALLOW_DIAGNOSTIC_WAN", True),
            patch(
                "urllib.request.urlopen",
                side_effect=OSError("connection refused"),
            ),
        ):
            executor = _make_executor()
            result = asyncio.run(executor._search_ha_docs("test"))
        assert result.success is False
        assert "connection refused" in result.error


class TestInvestigateDevice:
    """Tests for ToolExecutor._investigate_device."""

    _ENRICHED = {
        "source_ip": "192.168.1.42",
        "hostname": "myphone.local",
        "netalertx_name": "MyPhone",
        "ha_device_name": None,
        "is_known_device": True,
        "mac_address": "aa:bb:cc:dd:ee:ff",
        "mac_is_randomized": False,
        "mac_vendor": "Apple, Inc.",
        "dhcp_hostname": None,
    }

    def _run(self, ip: str, *, enriched: dict | None = None):
        import asyncio

        executor = _make_executor()
        mock_result = enriched if enriched is not None else self._ENRICHED
        with patch(
            "agents.ha_notification_manager.enrich_http_login",
            new=AsyncMock(return_value=mock_result),
        ):
            return asyncio.run(executor._investigate_device(ip))

    def test_valid_ip_returns_enriched_context(self):
        result = self._run("192.168.1.42")
        assert result.success is True
        import json

        data = json.loads(result.output)
        assert data["mac_address"] == "aa:bb:cc:dd:ee:ff"
        assert data["mac_vendor"] == "Apple, Inc."
        assert data["is_known_device"] is True

    def test_invalid_ip_returns_error(self):
        result = self._run("not-an-ip")
        assert result.success is False
        assert "Invalid IP" in result.error

    def test_empty_ip_returns_error(self):
        result = self._run("")
        assert result.success is False
        assert "Invalid IP" in result.error

    def test_ipv6_ip_accepted(self):
        """IPv6 sources (link-local or global) are investigated, not rejected (#1061)."""
        for ip in ("fe80::102b:76f7:a2b7:26cc", "2601:18c:9301:6b92::d4b5"):
            result = self._run(ip)
            assert result.success is True, ip

    def test_malformed_ipv4_rejected(self):
        result = self._run("999.1.1.1")
        assert result.success is False
        assert "Invalid IP" in result.error

    def test_randomized_mac_flag_propagated(self):
        enriched = dict(self._ENRICHED)
        enriched["mac_is_randomized"] = True
        enriched["mac_vendor"] = None
        result = self._run("192.168.1.42", enriched=enriched)
        assert result.success is True
        import json

        data = json.loads(result.output)
        assert data["mac_is_randomized"] is True
        assert data["mac_vendor"] is None

    def test_enrich_exception_returns_error(self):
        import asyncio

        executor = _make_executor()
        with patch(
            "agents.ha_notification_manager.enrich_http_login",
            new=AsyncMock(side_effect=RuntimeError("ARP failed")),
        ):
            result = asyncio.run(executor._investigate_device("192.168.1.1"))
        assert result.success is False
        assert "ARP failed" in result.error

    def test_ws_client_passed_to_enrich_enables_ha_device_registry(self):
        """ToolExecutor must forward its ws_client so the HA device registry step fires."""
        import asyncio
        import json

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ws = FakeHAWebSocketClient(
            devices=[
                {
                    "id": "device_abc",
                    "name": "My Phone",
                    "name_by_user": "My Phone",
                    "connections": [["ip", "192.168.1.42"]],
                }
            ]
        )
        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
            ha_ws_client=ws,
        )

        enriched = dict(self._ENRICHED)
        enriched["ha_device_name"] = "My Phone"
        with patch(
            "agents.ha_notification_manager.enrich_http_login",
            new=AsyncMock(return_value=enriched),
        ) as mock_enrich:
            result = asyncio.run(executor._investigate_device("192.168.1.42"))

        assert result.success is True
        data = json.loads(result.output)
        assert data["ha_device_name"] == "My Phone"
        _, kwargs = mock_enrich.call_args
        assert kwargs["ws_client"] is ws

    def test_set_ws_client_injects_after_construction(self):
        """set_ws_client() deferred injection works the same as constructor injection."""
        import asyncio

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ws = FakeHAWebSocketClient()
        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        assert executor._ws_client is None
        executor.set_ws_client(ws)
        assert executor._ws_client is ws

        with patch(
            "agents.ha_notification_manager.enrich_http_login",
            new=AsyncMock(return_value=self._ENRICHED),
        ) as mock_enrich:
            asyncio.run(executor._investigate_device("192.168.1.1"))

        _, kwargs = mock_enrich.call_args
        assert kwargs["ws_client"] is ws

    def test_investigate_device_in_chat_registry(self):
        from utils.agent.tool_registry import build_chat_tool_registry

        reg = build_chat_tool_registry()
        assert "investigate_device" in reg

    def test_investigate_device_in_ha_repair_registry(self):
        from utils.agent.tool_registry import build_ha_tool_registry

        reg = build_ha_tool_registry()
        assert "investigate_device" in reg

    def test_netalertx_api_client_forwarded_to_enrich(self):
        """netalertx_api_client passed at construction must reach enrich_http_login."""
        from unittest.mock import MagicMock

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        nax_api = MagicMock()
        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
            netalertx_api_client=nax_api,
        )

        with patch(
            "agents.ha_notification_manager.enrich_http_login",
            new=AsyncMock(return_value=self._ENRICHED),
        ) as mock_enrich:
            asyncio.run(executor._investigate_device("192.168.1.42"))

        _, kwargs = mock_enrich.call_args
        assert kwargs["netalertx_client"] is nax_api


class TestReadPueoLog:
    """Tests for _read_pueo_log executor."""

    def test_reads_log_file(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        log_file = log_dir / "pueo.log"
        log_file.write_text("line1\nline2\nline3\n")

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        with patch("utils.agent.tool_executor._get_dirs") as mock_dirs:
            mock_dirs.return_value.log_dir = log_dir
            result = asyncio.run(executor._read_pueo_log(lines=10))
        assert result.success is True
        assert "line1" in result.output
        assert "line3" in result.output

    def test_missing_log_returns_error(self, tmp_path):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        with patch("utils.agent.tool_executor._get_dirs") as mock_dirs:
            mock_dirs.return_value.log_dir = tmp_path / "nonexistent"
            result = asyncio.run(executor._read_pueo_log())
        assert result.success is False
        assert "not found" in result.error

    def test_level_filter_error_only(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        log_file = log_dir / "pueo.log"
        log_file.write_text(
            '{"level":"INFO","msg":"info line"}\n'
            '{"level":"ERROR","msg":"err line"}\n'
            '{"level":"WARNING","msg":"warn line"}\n'
        )

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        with patch("utils.agent.tool_executor._get_dirs") as mock_dirs:
            mock_dirs.return_value.log_dir = log_dir
            result = asyncio.run(executor._read_pueo_log(lines=100, level="ERROR"))
        assert result.success is True
        assert "err line" in result.output
        assert "info line" not in result.output


class TestSearchLog:
    """Tests for _search_log executor."""

    def test_pattern_match_returns_results(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        log_file = log_dir / "pueo.log"
        log_file.write_text("line1\nstream_reset detected\nline3\nline4\n")

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        with patch("utils.agent.tool_executor._get_dirs") as mock_dirs:
            mock_dirs.return_value.log_dir = log_dir
            result = asyncio.run(
                executor._search_log("pueo", "stream_reset", context_lines=0)
            )
        assert result.success is True
        assert "stream_reset" in result.output

    def test_no_match_returns_success_with_message(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "pueo.log").write_text("line1\nline2\n")

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        with patch("utils.agent.tool_executor._get_dirs") as mock_dirs:
            mock_dirs.return_value.log_dir = log_dir
            result = asyncio.run(executor._search_log("pueo", "xyz_not_present"))
        assert result.success is True
        assert "No matches" in result.output

    def test_invalid_regex_returns_error(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "pueo.log").write_text("x\n")

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        with patch("utils.agent.tool_executor._get_dirs") as mock_dirs:
            mock_dirs.return_value.log_dir = log_dir
            result = asyncio.run(executor._search_log("pueo", "[invalid"))
        assert result.success is False
        assert "Invalid regex" in result.error

    def test_unknown_log_name_returns_error(self, tmp_path):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        result = asyncio.run(executor._search_log("unknown_log", "pattern"))
        assert result.success is False
        assert "Unknown log_name" in result.error

    def test_pueo_stderr_log_searched(self, tmp_path):
        """search_log with log_name='pueo_stderr' reads pueo-stderr.log (plain text)."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "pueo-stderr.log").write_text(
            "INFO:     Application startup complete.\n"
            "ERROR:    Exception in ASGI application\n"
            "RuntimeError: Response content longer than Content-Length\n"
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}, command_results={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        with patch("utils.agent.tool_executor._get_dirs") as mock_dirs:
            mock_dirs.return_value.log_dir = log_dir
            result = asyncio.run(
                executor._search_log("pueo_stderr", "ASGI", context_lines=0)
            )
        assert result.success is True
        assert "ASGI" in result.output

    def test_ha_supervisor_log_uses_ssh(self, tmp_path):
        """search_log with log_name='ha_supervisor' runs ha supervisor logs over SSH."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = FakeSSHClient(
            file_contents={},
            command_results={
                "ha supervisor logs": (
                    0,
                    "supervisor started\nsupervisor error here\n",
                    "",
                )
            },
        )
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        result = asyncio.run(
            executor._search_log("ha_supervisor", "error", context_lines=0)
        )
        assert result.success is True
        assert "error" in result.output

    def test_ha_app_log_requires_addon_slug(self):
        """search_log with log_name='ha_app' and no addon_slug returns an error."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}, command_results={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        result = asyncio.run(executor._search_log("ha_app", "error"))
        assert result.success is False
        assert "addon_slug" in result.error

    def test_ha_app_log_calls_ha_apps_logs(self):
        """search_log with log_name='ha_app' and addon_slug runs ha apps logs <slug>."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = FakeSSHClient(
            file_contents={},
            command_results={
                "ha apps logs core_mosquitto": (
                    0,
                    "[mosquitto] Started\n[mosquitto] error: client disconnected\n",
                    "",
                )
            },
        )
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        result = asyncio.run(
            executor._search_log(
                "ha_app", "error", context_lines=0, addon_slug="core_mosquitto"
            )
        )
        assert result.success is True
        assert "error" in result.output

    def test_ssh_backed_log_fails_without_ssh_client(self):
        """SSH-backed log sources return a clear error when no SSH client is available."""
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        executor = ToolExecutor(
            ha_ssh_client=None,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        for log_name in ("ha_core", "ha_supervisor", "ha_os", "ha_host", "ha_app"):
            kw = {"addon_slug": "core_mosquitto"} if log_name == "ha_app" else {}
            result = asyncio.run(executor._search_log(log_name, "error", **kw))
            assert result.success is False
            assert (
                "SSH" in result.error or "No SSH" in result.error
            ), f"Expected SSH error for {log_name}, got: {result.error}"


class TestReadPueoLogFilename:
    """Tests for read_pueo_log with filename parameter (issue #406)."""

    def _make_executor(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}, command_results={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )

    def test_reads_pueo_stderr_log(self, tmp_path):
        """filename='pueo-stderr.log' reads the stderr file."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "pueo-stderr.log").write_text(
            "INFO:     Application startup complete.\n"
            "ERROR:    Exception in ASGI application\n"
        )
        executor = self._make_executor()
        with patch("utils.agent.tool_executor._get_dirs") as mock_dirs:
            mock_dirs.return_value.log_dir = log_dir
            result = asyncio.run(
                executor._read_pueo_log(lines=50, filename="pueo-stderr.log")
            )
        assert result.success is True
        assert "ASGI" in result.output

    def test_disallowed_filename_rejected(self, tmp_path):
        """filename outside the allowlist is rejected with an error."""
        executor = self._make_executor()
        with patch("utils.agent.tool_executor._get_dirs") as mock_dirs:
            mock_dirs.return_value.log_dir = tmp_path
            result = asyncio.run(executor._read_pueo_log(filename="../../etc/passwd"))
        assert result.success is False
        assert "must be one of" in result.error

    def test_level_filter_plain_text_for_stderr(self, tmp_path):
        """Level filter on pueo-stderr.log uses plain-text substring match."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "pueo-stderr.log").write_text(
            "INFO:     startup ok\n"
            "ERROR:    Exception in ASGI\n"
            "WARNING:  slow response\n"
        )
        executor = self._make_executor()
        with patch("utils.agent.tool_executor._get_dirs") as mock_dirs:
            mock_dirs.return_value.log_dir = log_dir
            result = asyncio.run(
                executor._read_pueo_log(
                    lines=100, level="ERROR", filename="pueo-stderr.log"
                )
            )
        assert result.success is True
        assert "ASGI" in result.output
        assert "startup ok" not in result.output


class TestReadLogsExtended:
    """Tests for the extended read_logs tool (log_source + addon_slug params)."""

    def _make_executor(self, command_results=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(
                file_contents={}, command_results=command_results or {}
            ),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )

    def test_default_reads_ha_core(self):
        """read_logs() with no args calls ha core logs --lines 100."""
        executor = self._make_executor(
            {"ha core logs --lines 100": (0, "core log line\n", "")}
        )
        result = asyncio.run(executor._read_logs(100))
        assert result.success is True
        assert "core log line" in result.output

    def test_ha_supervisor_calls_correct_command(self):
        """read_logs(log_source='ha_supervisor') calls ha supervisor logs --lines N."""
        executor = self._make_executor(
            {"ha supervisor logs --lines": (0, "supervisor started\n", "")}
        )
        result = asyncio.run(executor._read_logs(100, log_source="ha_supervisor"))
        assert result.success is True
        assert "supervisor started" in result.output

    def test_ha_os_calls_correct_command(self):
        """read_logs(log_source='ha_os') is an alias of ha host logs (no `ha os logs`)."""
        executor = self._make_executor(
            {"ha host logs --lines": (0, "os boot info\n", "")}
        )
        result = asyncio.run(executor._read_logs(100, log_source="ha_os"))
        assert result.success is True
        assert "os boot info" in result.output

    def test_ha_host_calls_correct_command(self):
        """read_logs(log_source='ha_host') calls ha host logs --lines N."""
        executor = self._make_executor(
            {"ha host logs --lines": (0, "host kernel msg\n", "")}
        )
        result = asyncio.run(executor._read_logs(100, log_source="ha_host"))
        assert result.success is True
        assert "host kernel msg" in result.output

    def test_ha_app_calls_ha_apps_logs_with_slug(self):
        """read_logs(log_source='ha_app', addon_slug='core_mosquitto') uses correct command."""
        executor = self._make_executor(
            {"ha apps logs core_mosquitto -n 100": (0, "mosquitto started\n", "")}
        )
        result = asyncio.run(
            executor._read_logs(100, log_source="ha_app", addon_slug="core_mosquitto")
        )
        assert result.success is True
        assert "mosquitto started" in result.output

    def test_ha_app_requires_addon_slug(self):
        """read_logs(log_source='ha_app') without slug returns error."""
        executor = self._make_executor()
        result = asyncio.run(executor._read_logs(100, log_source="ha_app"))
        assert result.success is False
        assert "addon_slug" in result.error

    def test_lines_capped_at_500(self):
        """Lines argument is capped at 500."""
        executor = self._make_executor(
            {"ha core logs --lines 500": (0, "output\n", "")}
        )
        result = asyncio.run(executor._read_logs(9999))
        assert result.success is True


class TestListLogSources:
    """Tests for the list_log_sources tool."""

    def _make_executor(self, command_results=None, ha_ssh=True):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = (
            FakeSSHClient(file_contents={}, command_results=command_results or {})
            if ha_ssh
            else None
        )
        return ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )

    def test_returns_system_sources_always(self):
        """System sources are always returned regardless of SSH availability."""
        import json

        executor = self._make_executor(ha_ssh=False)
        result = asyncio.run(executor._list_log_sources())
        assert result.success is True
        data = json.loads(result.output)
        sources = [s["log_name"] for s in data["system_sources"]]
        assert "ha_core" in sources
        assert "ha_supervisor" in sources
        assert "ha_os" in sources
        assert "ha_host" in sources
        assert data["app_sources"] == []

    def test_parses_app_sources_from_ha_apps_list(self):
        """App sources are populated from ha apps list --raw-json output."""
        import json

        apps_json = json.dumps(
            [
                {"slug": "core_mosquitto", "name": "Mosquitto Broker"},
                {"slug": "netalertx_fa", "name": "NetAlertX"},
            ]
        )
        executor = self._make_executor({"ha apps list --raw-json": (0, apps_json, "")})
        result = asyncio.run(executor._list_log_sources())
        assert result.success is True
        data = json.loads(result.output)
        slugs = [s["addon_slug"] for s in data["app_sources"]]
        assert "core_mosquitto" in slugs
        assert "netalertx_fa" in slugs
        assert all(s["log_name"] == "ha_app" for s in data["app_sources"])

    def test_bad_json_from_ha_apps_list_returns_system_sources_only(self):
        """Malformed JSON from ha apps list does not crash — returns system sources only."""
        import json

        executor = self._make_executor(
            {"ha apps list --raw-json": (0, "not-json!", "")}
        )
        result = asyncio.run(executor._list_log_sources())
        assert result.success is True
        data = json.loads(result.output)
        assert len(data["system_sources"]) == 5
        assert data["app_sources"] == []

    def test_no_ssh_returns_system_sources_only(self):
        """Without SSH, only system sources are returned and app_sources is empty."""
        import json

        executor = self._make_executor(ha_ssh=False)
        result = asyncio.run(executor._list_log_sources())
        assert result.success is True
        data = json.loads(result.output)
        assert len(data["system_sources"]) == 5
        assert data["app_sources"] == []


class TestGetHaProfile:
    """Tests for ToolExecutor._get_ha_profile and get_ha_profile_summary."""

    def _make_executor(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )

    def _make_profile(self):
        from utils.ha.ha_environment import HAEnvironmentProfile

        return HAEnvironmentProfile(
            ha_version="2026.8.2",
            os_version="13.2",
            supervisor_version="2026.08.0",
            config_yaml_top_keys=["homeassistant", "mqtt"],
            installed_integrations=["zha", "mqtt", "esphome"],
            hacs_integrations=["custom_comp"],
            config_entries=[{"id": "e1"}, {"id": "e2"}],
        )

    def test_no_profile_returns_not_available(self):
        executor = self._make_executor()
        result = asyncio.run(executor._get_ha_profile())
        assert result.success is True
        assert "not yet available" in result.output

    def test_no_field_returns_compact_summary(self):
        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        result = asyncio.run(executor._get_ha_profile())
        assert result.success is True
        assert "3 installed" in result.output
        assert "zha" not in result.output  # full list must not appear

    def test_field_installed_integrations_returns_full_list(self):
        import json

        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        result = asyncio.run(executor._get_ha_profile(field="installed_integrations"))
        assert result.success is True
        data = json.loads(result.output)
        assert "zha" in data
        assert "esphome" in data

    def test_field_hacs_integrations_returns_full_list(self):
        import json

        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        result = asyncio.run(executor._get_ha_profile(field="hacs_integrations"))
        assert result.success is True
        assert "custom_comp" in json.loads(result.output)

    def test_field_config_entries_returns_full_list(self):
        import json

        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        result = asyncio.run(executor._get_ha_profile(field="config_entries"))
        assert result.success is True
        data = json.loads(result.output)
        assert len(data) == 2

    def test_unknown_field_returns_error(self):
        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        result = asyncio.run(executor._get_ha_profile(field="bad_field"))
        assert result.success is False
        assert "bad_field" in (result.error or "")

    def test_get_ha_profile_summary_returns_compact(self):
        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        summary = executor.get_ha_profile_summary()
        assert "3 installed" in summary
        assert "HA environment" in summary

    def test_get_ha_profile_summary_no_profile(self):
        executor = self._make_executor()
        summary = executor.get_ha_profile_summary()
        assert "not yet available" in summary


class TestSearchIntegrations:
    """Tests for ToolExecutor._search_integrations."""

    def _make_executor(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )

    def _make_profile(self, installed=None, hacs=None):
        from utils.ha.ha_environment import HAEnvironmentProfile

        return HAEnvironmentProfile(
            ha_version="2026.8.2",
            os_version="13.2",
            supervisor_version="2026.08.0",
            config_yaml_top_keys=[],
            installed_integrations=installed or ["zha", "mqtt", "esphome"],
            hacs_integrations=hacs or ["my_custom_card"],
            config_entries=[],
        )

    def test_no_profile_returns_not_available(self):
        executor = self._make_executor()
        result = asyncio.run(executor._search_integrations("zha"))
        assert result.success is True
        assert "not yet available" in result.output

    def test_match_in_installed(self):
        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        result = asyncio.run(executor._search_integrations("esp"))
        assert result.success is True
        assert "esphome" in result.output
        assert "Installed" in result.output

    def test_match_in_hacs(self):
        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        result = asyncio.run(executor._search_integrations("custom"))
        assert result.success is True
        assert "my_custom_card" in result.output
        assert "HACS" in result.output

    def test_no_match_returns_not_found(self):
        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        result = asyncio.run(executor._search_integrations("dashy"))
        assert result.success is True
        assert "No integration named 'dashy'" in result.output
        assert "pass an integration domain" in result.output

    def test_no_match_lists_entity_matches_with_domain(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        executor.set_ws_client(
            FakeHAWebSocketClient(
                entity_registry=[
                    {
                        "entity_id": "light.top_light_strip",
                        "platform": "tuya",
                        "original_name": "Top Light Strip",
                    },
                    {"entity_id": "switch.kitchen", "platform": "matter"},
                ]
            )
        )
        result = asyncio.run(executor._search_integrations("tuya top light strip"))
        assert "(e.g. tuya)" in result.output
        assert "light.top_light_strip (Top Light Strip) — integration tuya" in (
            result.output
        )
        assert "switch.kitchen" not in result.output

    def test_no_match_entity_registry_error_still_hints(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        class _BrokenWS(FakeHAWebSocketClient):
            async def get_entity_registry(self):
                raise RuntimeError("ws down")

        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile())
        executor.set_ws_client(_BrokenWS())
        result = asyncio.run(executor._search_integrations("top"))
        assert "(e.g. vesync)" in result.output
        assert "Entities matching" not in result.output

    def test_case_insensitive_match(self):
        executor = self._make_executor()
        executor.set_ha_profile(self._make_profile(installed=["ZHA"]))
        result = asyncio.run(executor._search_integrations("zha"))
        assert result.success is True
        assert "ZHA" in result.output


class TestGetDashboardEntityHealth:
    """Tests for ToolExecutor._get_dashboard_entity_health."""

    def _make_executor(self, ws=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
            ha_ws_client=ws,
        )

    def _make_ws(self, entity_ids, lovelace_cfg):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        return FakeHAWebSocketClient(
            entity_registry=[{"entity_id": e} for e in entity_ids],
            lovelace_configs={None: lovelace_cfg},
        )

    def test_missing_entity_returned(self):
        cfg = {
            "views": [
                {"title": "Home", "cards": [{"type": "entity", "entity": "light.gone"}]}
            ]
        }
        ws = self._make_ws(["light.living_room"], cfg)
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health())
        assert result.success is True
        assert "light.gone" in result.output
        assert "not found" in result.output

    def test_no_missing_entities(self):
        cfg = {
            "views": [
                {"title": "Home", "cards": [{"type": "entity", "entity": "light.lamp"}]}
            ]
        }
        ws = self._make_ws(["light.lamp"], cfg)
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health())
        assert result.success is True
        assert "valid" in result.output.lower()

    def test_ws_client_none_returns_error(self):
        executor = self._make_executor(ws=None)
        result = asyncio.run(executor._get_dashboard_entity_health())
        assert result.success is False
        assert "HA_API_TOKEN" in result.error

    def test_ws_error_propagates_as_tool_error(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        class _BrokenWS(FakeHAWebSocketClient):
            async def get_entity_registry(self):
                raise RuntimeError("connection lost")

        ws = _BrokenWS()
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health())
        assert result.success is False
        assert "connection lost" in result.error

    def test_case_insensitive_url_path_match(self):
        """Passing 'DASHY' should match url_path='dashy' and detect the missing entity."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        cfg = {
            "views": [
                {
                    "title": "Home",
                    "cards": [{"type": "entity", "entity": "sensor.missing"}],
                }
            ]
        }
        ws = FakeHAWebSocketClient(
            entity_registry=[{"entity_id": "sensor.present"}],
            lovelace_dashboards=[{"url_path": "dashy", "title": "Dashy"}],
            lovelace_configs={None: {}, "dashy": cfg},
        )
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health(dashboard="DASHY"))
        assert result.success is True
        assert "sensor.missing" in result.output
        assert "not found" in result.output

    def test_title_match_finds_dashboard(self):
        """Passing display name 'Dashy' should match title='Dashy' and detect the missing entity."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        cfg = {
            "views": [
                {
                    "title": "Home",
                    "cards": [{"type": "entity", "entity": "sensor.gone"}],
                }
            ]
        }
        ws = FakeHAWebSocketClient(
            entity_registry=[{"entity_id": "sensor.present"}],
            lovelace_dashboards=[{"url_path": "dashy", "title": "Dashy"}],
            lovelace_configs={None: {}, "dashy": cfg},
        )
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health(dashboard="Dashy"))
        assert result.success is True
        assert "sensor.gone" in result.output

    def test_file_mode_dashboard_reported_not_silently_skipped(self):
        """File-mode dashboard (LovelaceConfigNotFound) should appear in output, not silently pass."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            entity_registry=[{"entity_id": "sensor.present"}],
            lovelace_dashboards=[{"url_path": "file_dash", "title": "File Dash"}],
            lovelace_configs={None: {}},
            lovelace_config_not_found={"file_dash"},
        )
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health())
        assert result.success is True
        assert "config not accessible" in result.output
        assert "file_dash" in result.output

    def test_disabled_entity_flagged_not_silently_passed(self):
        """Entities with disabled_by set show as 'Entity not found' in Lovelace; tool must report them."""
        cfg = {
            "views": [
                {
                    "title": "Main",
                    "cards": [
                        {"type": "tile", "entity": "water_heater.broken_heater"},
                        {"type": "tile", "entity": "sensor.good_sensor"},
                    ],
                }
            ]
        }
        ws = self._make_ws(
            entity_ids=[],  # not used directly; we pass full registry below
            lovelace_cfg=cfg,
        )
        # Override entity_registry to have one disabled and one active entity
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            entity_registry=[
                {
                    "entity_id": "water_heater.broken_heater",
                    "disabled_by": "config_entry",
                },
                {"entity_id": "sensor.good_sensor"},
            ],
            lovelace_configs={None: cfg},
        )
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health())
        assert result.success is True
        assert "water_heater.broken_heater" in result.output
        assert "disabled" in result.output
        assert "config_entry" in result.output
        # The active entity must NOT appear in the output
        assert "sensor.good_sensor" not in result.output

    def test_disabled_entity_not_offered_as_replacement(self):
        """Disabled entities must not appear in fuzzy replacement suggestions for absent entities."""
        cfg = {
            "views": [
                {
                    "title": "Home",
                    "cards": [{"type": "tile", "entity": "sensor.high_tide"}],
                }
            ]
        }
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            entity_registry=[
                # sensor.high_tide_level is disabled — must not appear as replacement
                {"entity_id": "sensor.high_tide_level", "disabled_by": "integration"},
                {"entity_id": "sensor.something_else"},
            ],
            lovelace_configs={None: cfg},
        )
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health())
        assert "sensor.high_tide" in result.output
        assert "not found" in result.output
        # Disabled entity must not surface as a replacement candidate
        assert "sensor.high_tide_level" not in result.output

    def test_named_dashboard_does_not_also_scan_default(self):
        """When a named dashboard is requested and found, the default dashboard is NOT scanned."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        # Default dashboard has a broken entity; named dashboard is clean
        default_cfg = {
            "views": [
                {
                    "title": "Default",
                    "cards": [{"type": "tile", "entity": "sensor.broken"}],
                }
            ]
        }
        named_cfg = {
            "views": [
                {"title": "Named", "cards": [{"type": "tile", "entity": "sensor.good"}]}
            ]
        }
        ws = FakeHAWebSocketClient(
            entity_registry=[{"entity_id": "sensor.good"}],
            lovelace_dashboards=[{"url_path": "my_dash", "title": "My Dash"}],
            lovelace_configs={None: default_cfg, "my_dash": named_cfg},
        )
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health(dashboard="My Dash"))
        assert result.success is True
        # Named dashboard is healthy — result should say all valid
        assert "valid" in result.output.lower()
        # The default dashboard's broken entity must not appear (it was not requested)
        assert "sensor.broken" not in result.output

    def test_view_filter_targets_correct_view(self):
        """When view= is given, only entities in that view are checked."""
        cfg = {
            "views": [
                {
                    "title": "Home",
                    "cards": [{"type": "tile", "entity": "sensor.home_missing"}],
                },
                {
                    "title": "Main",
                    "cards": [{"type": "tile", "entity": "sensor.main_missing"}],
                },
            ]
        }
        ws = self._make_ws([], cfg)
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health(view="Main"))
        assert result.success is True
        assert "sensor.main_missing" in result.output
        assert "sensor.home_missing" not in result.output

    def test_view_filter_case_insensitive(self):
        """view= matching is case-insensitive against view title and path."""
        cfg = {
            "views": [
                {
                    "title": "Main",
                    "path": "main",
                    "cards": [{"type": "tile", "entity": "sensor.target"}],
                }
            ]
        }
        ws = self._make_ws([], cfg)
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health(view="MAIN"))
        assert result.success is True
        assert "sensor.target" in result.output

    def test_view_filter_none_scans_all_views(self):
        """Without view=, entities in all views are reported."""
        cfg = {
            "views": [
                {
                    "title": "Alpha",
                    "cards": [{"type": "tile", "entity": "sensor.alpha_missing"}],
                },
                {
                    "title": "Beta",
                    "cards": [{"type": "tile", "entity": "sensor.beta_missing"}],
                },
            ]
        }
        ws = self._make_ws([], cfg)
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_entity_health())
        assert result.success is True
        assert "sensor.alpha_missing" in result.output
        assert "sensor.beta_missing" in result.output


class TestExecuteLocalPython:
    """Tests for ToolExecutor._execute_local_python."""

    def _make_executor(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )

    def test_returns_stdout_on_success(self):
        executor = self._make_executor()
        # Use a variable so it's not print-only
        result = asyncio.run(
            executor._execute_local_python(
                code='msg = "hello world"\nprint(msg)', description="basic test"
            )
        )
        assert result.success is True
        assert "hello world" in result.output

    def test_returns_error_on_nonzero_exit(self):
        executor = self._make_executor()
        result = asyncio.run(
            executor._execute_local_python(
                code="raise ValueError('boom')", description="error test"
            )
        )
        assert result.success is False
        assert "1" in result.error or "exit" in result.error.lower()

    def test_output_is_truncated_to_limit(self):
        executor = self._make_executor()
        # 'x' * 20000 is a BinOp (not a constant), so it passes the print-only guard
        code = "print('x' * 20000)"
        result = asyncio.run(
            executor._execute_local_python(code=code, description="truncation test")
        )
        assert result.success is True
        # The label (~46 chars) is prepended after truncation, so total can slightly exceed 8000
        assert len(result.output) <= 8100

    def test_timeout_returns_error(self):
        import unittest.mock as mock

        executor = self._make_executor()
        import subprocess

        with mock.patch(
            "utils.agent.tool_executor.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="python", timeout=60),
        ):
            result = asyncio.run(
                executor._execute_local_python(
                    code="import time; time.sleep(999)", description="timeout test"
                )
            )
        assert result.success is False
        assert "timed out" in result.error.lower()

    # --- print-only guard ---

    def test_print_only_literal_is_rejected(self):
        executor = self._make_executor()
        result = asyncio.run(
            executor._execute_local_python(
                code='print("Candle 1 is online")',
                description="invented fact",
            )
        )
        assert result.success is False
        assert "prints text you wrote" in result.error

    def test_print_only_fstring_of_string_constants_is_rejected(self):
        executor = self._make_executor()
        # f-string whose slots are all string literals (no variables) → print-only
        result = asyncio.run(
            executor._execute_local_python(
                code='print(f"Device {"Candle 1"} status: online")',
                description="f-string of string constants",
            )
        )
        assert result.success is False
        assert "prints text you wrote" in result.error

    def test_print_with_variable_in_fstring_passes_guard(self):
        executor = self._make_executor()
        # f-string with a variable → not all-constant, guard does NOT reject it
        code = 'name = "Candle 1"\nprint(f"Device {name} status: online")'
        result = asyncio.run(
            executor._execute_local_python(code=code, description="fstring with var")
        )
        assert "prints text you wrote" not in (result.error or "")

    def test_print_only_multiline_literals_rejected(self):
        """Real payload pattern from episode manual_90af5185."""
        executor = self._make_executor()
        code = (
            'print("light.lifx_d0_73_d5_84_e4_05: unavailable")\n'
            'print("light.candle: on")\n'
            'print("Recommendation: reload the LIFX integration")\n'
        )
        result = asyncio.run(
            executor._execute_local_python(code=code, description="invented summary")
        )
        assert result.success is False
        assert "prints text you wrote" in result.error

    def test_sqlite_read_passes_guard(self):
        executor = self._make_executor()
        # Code that opens a sqlite3 DB — not print-only
        code = "import sqlite3\nprint('ok')"
        result = asyncio.run(
            executor._execute_local_python(code=code, description="db read")
        )
        # May fail at runtime (no real DB), but guard must not reject it
        assert "prints text you wrote" not in (result.error or "")

    def test_open_read_passes_guard(self):
        executor = self._make_executor()
        code = "data = open('/dev/null').read()\nprint(data)"
        result = asyncio.run(
            executor._execute_local_python(code=code, description="file read")
        )
        assert "prints text you wrote" not in (result.error or "")

    def test_path_read_text_passes_guard(self):
        executor = self._make_executor()
        code = "from pathlib import Path\nprint(Path('/dev/null').read_text())"
        result = asyncio.run(
            executor._execute_local_python(code=code, description="path read")
        )
        assert "prints text you wrote" not in (result.error or "")

    def test_output_has_label_on_success(self):
        executor = self._make_executor()
        # A legitimate computation (not print-only: uses a variable computed at runtime)
        code = "x = 1 + 1\nprint(x)"
        result = asyncio.run(
            executor._execute_local_python(code=code, description="arithmetic")
        )
        assert result.success is True
        assert result.output.startswith("[computed by your own code — not HA evidence]")

    def test_code_without_print_not_rejected(self):
        executor = self._make_executor()
        code = "x = 42"
        result = asyncio.run(
            executor._execute_local_python(code=code, description="no print")
        )
        assert "prints text you wrote" not in (result.error or "")


class TestIsAstConstant:
    """Unit tests for the _is_ast_constant helper."""

    def test_string_constant(self):
        from utils.agent.tool_executor import _is_ast_constant
        import ast

        node = ast.parse('"hello"', mode="eval").body
        assert _is_ast_constant(node) is True

    def test_int_constant(self):
        from utils.agent.tool_executor import _is_ast_constant
        import ast

        node = ast.parse("42", mode="eval").body
        assert _is_ast_constant(node) is True

    def test_name_is_not_constant(self):
        from utils.agent.tool_executor import _is_ast_constant
        import ast

        node = ast.parse("x", mode="eval").body
        assert _is_ast_constant(node) is False

    def test_fstring_of_constants(self):
        from utils.agent.tool_executor import _is_ast_constant
        import ast

        node = ast.parse('f"hello {"world"}"', mode="eval").body
        assert _is_ast_constant(node) is True

    def test_fstring_with_name(self):
        from utils.agent.tool_executor import _is_ast_constant
        import ast

        node = ast.parse('f"hello {name}"', mode="eval").body
        assert _is_ast_constant(node) is False


class TestIsPrintOnlyCode:
    """Unit tests for ToolExecutor._is_print_only_code."""

    def test_bare_print_literal(self):
        from utils.agent.tool_executor import ToolExecutor

        assert ToolExecutor._is_print_only_code('print("hello")') is True

    def test_print_with_variable(self):
        from utils.agent.tool_executor import ToolExecutor

        assert ToolExecutor._is_print_only_code("x = 1\nprint(x)") is False

    def test_no_print_at_all(self):
        from utils.agent.tool_executor import ToolExecutor

        assert ToolExecutor._is_print_only_code("x = 42") is False

    def test_import_sqlite3_not_print_only(self):
        from utils.agent.tool_executor import ToolExecutor

        assert ToolExecutor._is_print_only_code("import sqlite3\nprint('ok')") is False

    def test_import_open_via_builtins_not_print_only(self):
        from utils.agent.tool_executor import ToolExecutor

        assert (
            ToolExecutor._is_print_only_code("data = open('f').read()\nprint(data)")
            is False
        )

    def test_attribute_read_text_not_print_only(self):
        from utils.agent.tool_executor import ToolExecutor

        code = "from pathlib import Path\nprint(Path('/x').read_text())"
        assert ToolExecutor._is_print_only_code(code) is False

    def test_syntax_error_returns_false(self):
        from utils.agent.tool_executor import ToolExecutor

        assert ToolExecutor._is_print_only_code("print(") is False

    def test_multiple_literal_prints_rejected(self):
        from utils.agent.tool_executor import ToolExecutor

        code = 'print("line 1")\nprint("line 2")\nprint("line 3")'
        assert ToolExecutor._is_print_only_code(code) is True

    def test_subprocess_import_not_print_only(self):
        from utils.agent.tool_executor import ToolExecutor

        code = "import subprocess\nprint(subprocess.check_output(['ls']))"
        assert ToolExecutor._is_print_only_code(code) is False

    def test_urllib_import_not_print_only(self):
        from utils.agent.tool_executor import ToolExecutor

        code = "import urllib.request\nprint('x')"
        assert ToolExecutor._is_print_only_code(code) is False


def _make_bare_executor():
    """Helper: make a plain ToolExecutor with no SSH command results."""
    from utils.agent.autonomy import FakeAutonomyGate
    from utils.hitl.notify import FakeNotifier
    from utils.ha.ssh_client import FakeSSHClient
    from utils.agent.tool_executor import ToolExecutor

    ssh = FakeSSHClient(file_contents={}, command_results={})
    return ToolExecutor(
        ha_ssh_client=ssh,
        gate=FakeAutonomyGate(auto_execute_result=False),
        notifier=FakeNotifier(),
    )


class TestReadPueoLogTimeRange:
    """Tests for after/before time-range filtering in _read_pueo_log."""

    def test_after_filter_excludes_old_lines(self, tmp_path, pueo_dirs):
        log_dir = pueo_dirs.log_dir
        log_file = log_dir / "pueo.log"
        log_file.write_text(
            '{"timestamp":"2026-09-04 02:00:00","level":"INFO","msg":"early"}\n'
            '{"timestamp":"2026-09-04 03:30:00","level":"INFO","msg":"inwindow"}\n'
            '{"timestamp":"2026-09-04 05:00:00","level":"INFO","msg":"after"}\n'
        )
        executor = _make_bare_executor()
        result = asyncio.run(
            executor._read_pueo_log(
                after="2026-09-04 03:00:00", before="2026-09-04 04:00:00"
            )
        )
        assert result.success is True
        assert "inwindow" in result.output
        assert "early" not in result.output
        assert "after" not in result.output

    def test_no_lines_in_window_returns_empty_message(self, tmp_path, pueo_dirs):
        log_dir = pueo_dirs.log_dir
        log_file = log_dir / "pueo.log"
        log_file.write_text(
            '{"timestamp":"2026-09-04 02:00:00","level":"INFO","msg":"x"}\n'
        )
        executor = _make_bare_executor()
        result = asyncio.run(
            executor._read_pueo_log(
                after="2026-09-04 10:00:00", before="2026-09-04 11:00:00"
            )
        )
        assert result.success is True
        assert "No log lines" in result.output

    def test_token_cap_adds_truncation_notice(self, tmp_path, pueo_dirs):
        log_dir = pueo_dirs.log_dir
        # Generate a log line larger than 8000 chars total
        big_line = (
            '{"timestamp":"2026-09-04 03:00:00","level":"INFO","msg":"'
            + "x" * 200
            + '"}\n'
        )
        log_file = log_dir / "pueo.log"
        log_file.write_text(big_line * 50)
        executor = _make_bare_executor()
        result = asyncio.run(executor._read_pueo_log(lines=500))
        assert result.success is True
        assert "truncated" in result.output


class TestSummarizeLogWindow:
    """Tests for _summarize_log_window."""

    def test_counts_by_level(self, tmp_path, pueo_dirs):
        log_dir = pueo_dirs.log_dir
        log_file = log_dir / "pueo.log"
        log_file.write_text(
            '{"timestamp":"2026-09-04 03:10:00","level":"ERROR","msg":"boom"}\n'
            '{"timestamp":"2026-09-04 03:15:00","level":"WARNING","msg":"warn"}\n'
            '{"timestamp":"2026-09-04 03:20:00","level":"INFO","msg":"info"}\n'
            '{"timestamp":"2026-09-04 02:00:00","level":"INFO","msg":"outside"}\n'
        )
        executor = _make_bare_executor()
        result = asyncio.run(
            executor._summarize_log_window(
                "pueo", "2026-09-04 03:00:00", "2026-09-04 04:00:00"
            )
        )
        assert result.success is True
        assert "ERROR: 1" in result.output
        assert "WARNING: 1" in result.output
        assert "INFO: 1" in result.output
        assert "boom" in result.output
        assert "warn" in result.output
        assert "outside" not in result.output

    def test_empty_window_says_no_lines(self, tmp_path, pueo_dirs):
        log_dir = pueo_dirs.log_dir
        (log_dir / "pueo.log").write_text(
            '{"timestamp":"2026-09-04 02:00:00","level":"INFO","msg":"x"}\n'
        )
        executor = _make_bare_executor()
        result = asyncio.run(
            executor._summarize_log_window(
                "pueo", "2026-09-04 10:00:00", "2026-09-04 11:00:00"
            )
        )
        assert result.success is True
        assert "no log lines" in result.output.lower()

    def test_missing_log_returns_error(self, tmp_path, pueo_dirs):
        executor = _make_bare_executor()
        result = asyncio.run(
            executor._summarize_log_window(
                "pueo", "2026-09-04 03:00:00", "2026-09-04 04:00:00"
            )
        )
        assert result.success is False
        assert "not found" in result.error

    def test_invalid_log_name_returns_error(self, tmp_path, pueo_dirs):
        executor = _make_bare_executor()
        result = asyncio.run(
            executor._summarize_log_window(
                "ha_core", "2026-09-04 03:00:00", "2026-09-04 04:00:00"
            )
        )
        assert result.success is False
        assert "pueo" in result.error

    def test_missing_after_or_before_returns_error(self, tmp_path, pueo_dirs):
        executor = _make_bare_executor()
        result = asyncio.run(
            executor._summarize_log_window("pueo", "", "2026-09-04 04:00:00")
        )
        assert result.success is False
        assert "required" in result.error


class TestRequestEscalation:
    """Tests for _request_escalation."""

    def test_hitl_preference_sends_notification(self, tmp_path, monkeypatch):
        import config as _config

        monkeypatch.setattr(_config, "ESCALATION_PREFERENCE", "hitl")
        notifier_calls = []

        async def fake_send(subject, body, payload):
            notifier_calls.append((subject, body, payload))

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.tool_executor import ToolExecutor

        ssh = FakeSSHClient(file_contents={}, command_results={})
        fake_notifier = FakeNotifier()
        fake_notifier.send = fake_send
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=fake_notifier,
        )
        result = asyncio.run(
            executor._request_escalation("stuck on auth", "maybe timeout")
        )
        assert result.success is True
        assert (
            "notification" in result.output.lower() or "sent" in result.output.lower()
        )
        assert len(notifier_calls) == 1
        assert "stuck on auth" in notifier_calls[0][1]

    def test_cloud_preference_returns_cloud_message(self, tmp_path, monkeypatch):
        import config as _config

        monkeypatch.setattr(_config, "ESCALATION_PREFERENCE", "cloud")
        executor = _make_bare_executor()
        result = asyncio.run(executor._request_escalation("no progress"))
        assert result.success is True
        assert "cloud" in result.output.lower()

    def test_cloud_then_hitl_preference(self, tmp_path, monkeypatch):
        import config as _config

        monkeypatch.setattr(_config, "ESCALATION_PREFERENCE", "cloud_then_hitl")
        executor = _make_bare_executor()
        result = asyncio.run(executor._request_escalation("no progress"))
        assert result.success is True
        assert "cloud" in result.output.lower()


class TestRepeatQuery:
    """Tests for repeat_query in utils/core/prompts.py."""

    def test_appends_system_prompt_after_separator(self):
        from utils.core.prompts import repeat_query

        result = repeat_query("SYSTEM", "USER CONTENT")
        assert result.startswith("USER CONTENT")
        assert "---" in result
        assert result.endswith("SYSTEM")

    def test_empty_user_content(self):
        from utils.core.prompts import repeat_query

        result = repeat_query("SYSTEM", "")
        assert "SYSTEM" in result
        assert "---" in result

    def test_system_prompt_appears_twice_in_messages(self):
        from utils.core.prompts import repeat_query

        system = "You are a helpful assistant."
        user = "What is 2+2?"
        result = repeat_query(system, user)
        assert user in result
        assert system in result


class TestQueryKnowledgeAuthorityLabels:
    """Tests for authority labels in _query_knowledge output."""

    def _make_executor_with_store(self, tmp_path):
        import sqlite3

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db_path = str(tmp_path / "test.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE agent_memory "
                "(key TEXT, content TEXT, source TEXT, ts REAL)"
            )
            conn.commit()

        store = FakeKnowledgeStore()
        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
            knowledge_store=store,
            db_path=db_path,
        )
        return executor, store

    def test_official_label_in_output(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "ha_integration_docs",
            ids=["doc-1"],
            documents=["mqtt broker configuration"],
            metadatas=[{"source": "ha_docs/mqtt"}],
        )
        result = asyncio.run(executor._query_knowledge("mqtt"))
        assert result.success is True
        assert "[OFFICIAL]" in result.output

    def test_seed_runbook_label_in_output(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "strategies",
            ids=["seed-1"],
            documents=["seed runbook for disk space"],
            metadatas=[{"source": "seed_prompt", "title": "disk"}],
        )
        result = asyncio.run(executor._query_knowledge("disk space"))
        assert result.success is True
        assert "[SEED RUNBOOK]" in result.output

    def test_candidate_runbook_label_in_output(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "strategies",
            ids=["cand-1"],
            documents=["candidate runbook for network"],
            metadatas=[{"source": "agent_learned", "runbook_type": "candidate"}],
        )
        result = asyncio.run(executor._query_knowledge("network"))
        assert result.success is True
        assert "CANDIDATE RUNBOOK" in result.output

    def test_past_repair_label_in_output(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "repair_history",
            ids=["rep-1"],
            documents=["past repair for zwave"],
            metadatas=[{"source": "repair_episode", "outcome": "success"}],
        )
        result = asyncio.run(executor._query_knowledge("zwave"))
        assert result.success is True
        assert "[PAST REPAIR]" in result.output

    def test_authority_label_method_official(self):
        from utils.agent.tool_executor import ToolExecutor

        assert (
            ToolExecutor._knowledge_authority_label("ha_release_notes", {})
            == "[OFFICIAL]"
        )
        assert (
            ToolExecutor._knowledge_authority_label("ha_concepts", {}) == "[OFFICIAL]"
        )
        assert (
            ToolExecutor._knowledge_authority_label("ha_integration_docs", {})
            == "[OFFICIAL]"
        )

    def test_authority_label_method_community(self):
        from utils.agent.tool_executor import ToolExecutor

        assert (
            ToolExecutor._knowledge_authority_label("hacs_changelogs", {})
            == "[COMMUNITY]"
        )

    def test_authority_label_ha_developer_docs_is_official(self):
        from utils.agent.tool_executor import ToolExecutor

        assert (
            ToolExecutor._knowledge_authority_label("ha_developer_docs", {})
            == "[OFFICIAL]"
        )

    def test_authority_label_gap_runbook(self):
        from utils.agent.tool_executor import ToolExecutor

        assert (
            ToolExecutor._knowledge_authority_label(
                "strategies", {"runbook_type": "gap"}
            )
            == "[KNOWN GAP – prior attempt unresolved]"
        )

    def test_authority_label_pueo_kb_validated(self):
        from utils.agent.tool_executor import ToolExecutor

        assert (
            ToolExecutor._knowledge_authority_label(
                "strategies", {"source": "pueo_kb", "kb_state": "validated"}
            )
            == "[COMMUNITY RUNBOOK]"
        )

    def test_authority_label_pueo_kb_candidate(self):
        from utils.agent.tool_executor import ToolExecutor

        assert (
            ToolExecutor._knowledge_authority_label(
                "strategies", {"source": "pueo_kb", "kb_state": "candidate"}
            )
            == "[COMMUNITY CANDIDATE]"
        )

    def test_min_score_floor_filters_low_chunks(self, tmp_path):
        """Chunks with score below RAG_MIN_SCORE are excluded from output."""
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        # FakeKnowledgeStore assigns score=1.0 for text matches; inject a
        # non-matching doc so score stays at 0.0, which is below the floor.
        store.upsert(
            "ha_release_notes",
            ids=["rn-1"],
            documents=["completely unrelated content"],
            metadatas=[{"source": "release_notes"}],
        )
        result = asyncio.run(executor._query_knowledge("mqtt"))
        assert result.success is True
        assert "No relevant knowledge found" in result.output
        assert "knowledge gap" in result.output

    def test_nothing_found_message_mentions_gap(self, tmp_path):
        """'Nothing found' message instructs agent to record a knowledge gap."""
        import asyncio

        executor, _ = self._make_executor_with_store(tmp_path)
        result = asyncio.run(executor._query_knowledge("nonexistent query xyz123"))
        assert result.success is True
        assert "knowledge gap" in result.output.lower()

    def test_strategies_chunks_ordered_first(self, tmp_path):
        """Runbook chunks from strategies appear before other chunks."""
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "ha_release_notes",
            ids=["rn-1"],
            documents=["disk space release note content"],
            metadatas=[{"source": "release_notes"}],
        )
        store.upsert(
            "strategies",
            ids=["seed-1"],
            documents=["disk space seed runbook plan"],
            metadatas=[{"source": "seed_prompt", "runbook_type": "seed"}],
        )
        result = asyncio.run(executor._query_knowledge("disk space"))
        assert result.success is True
        seed_pos = result.output.find("[SEED RUNBOOK]")
        official_pos = result.output.find("[OFFICIAL]")
        assert (
            seed_pos < official_pos
        ), "Strategies (runbook) must appear before other chunks"


class TestQueryKnowledgeTypeRouting:
    """Tests for query_type routing in _query_knowledge."""

    def _make_executor_with_store(self, tmp_path):
        import sqlite3

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db_path = str(tmp_path / "test.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE agent_memory "
                "(key TEXT, content TEXT, source TEXT, ts REAL)"
            )
            conn.commit()

        store = FakeKnowledgeStore()
        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
            knowledge_store=store,
            db_path=db_path,
        )
        return executor, store

    def test_diagnostic_routes_to_repair_history_and_release_notes(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "repair_history",
            ids=["rep-1"],
            documents=["past repair for mqtt broker"],
            metadatas=[{"source": "repair_episode", "outcome": "success"}],
        )
        store.upsert(
            "strategies",
            ids=["strat-1"],
            documents=["mqtt broker runbook"],
            metadatas=[{"source": "seed_prompt"}],
        )
        result = asyncio.run(
            executor._query_knowledge("mqtt broker", query_type="diagnostic")
        )
        assert result.success is True
        # repair_history included
        assert "[PAST REPAIR]" in result.output
        # strategies IS now included for diagnostic (Phase 1 "retrieve plan")
        assert "[SEED RUNBOOK]" in result.output

    def test_version_check_routes_to_release_notes_and_strategies(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "ha_release_notes",
            ids=["rn-1"],
            documents=["zha breaking change notes"],
            metadatas=[{"source": "release_notes", "version": "2026.9"}],
        )
        store.upsert(
            "ha_integration_docs",
            ids=["doc-1"],
            documents=["zha integration config docs"],
            metadatas=[{"source": "ha_docs/zha"}],
        )
        result = asyncio.run(
            executor._query_knowledge("zha breaking", query_type="version_check")
        )
        assert result.success is True
        assert "[OFFICIAL]" in result.output
        # integration_docs not in version_check collections
        assert "integration config docs" not in result.output

    def test_procedural_routes_to_developer_docs_and_concepts(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "ha_developer_docs",
            ids=["dev-1"],
            documents=["how to implement a config flow"],
            metadatas=[{"source": "developer_docs/config_entries"}],
        )
        store.upsert(
            "repair_history",
            ids=["rep-1"],
            documents=["config flow past repair episode"],
            metadatas=[{"source": "repair_episode", "outcome": "success"}],
        )
        result = asyncio.run(
            executor._query_knowledge("config flow", query_type="procedural")
        )
        assert result.success is True
        assert "implement a config flow" in result.output
        # repair_history not included for procedural
        assert "[PAST REPAIR]" not in result.output

    def test_generative_routes_to_concepts_and_strategies(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "strategies",
            ids=["strat-1"],
            documents=["template sensor automation pattern"],
            metadatas=[{"source": "seed_prompt", "title": "template"}],
        )
        store.upsert(
            "repair_history",
            ids=["rep-1"],
            documents=["template sensor automation repair"],
            metadatas=[{"source": "repair_episode", "outcome": "success"}],
        )
        result = asyncio.run(
            executor._query_knowledge(
                "template sensor automation", query_type="generative"
            )
        )
        assert result.success is True
        assert "[SEED RUNBOOK]" in result.output
        # repair_history not included for generative
        assert "[PAST REPAIR]" not in result.output

    def test_no_query_type_uses_all_collections(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "ha_release_notes",
            ids=["rn-1"],
            documents=["mqtt release note"],
            metadatas=[{"source": "release_notes", "version": "2026.9"}],
        )
        store.upsert(
            "repair_history",
            ids=["rep-1"],
            documents=["mqtt repair history"],
            metadatas=[{"source": "repair_episode", "outcome": "success"}],
        )
        result = asyncio.run(executor._query_knowledge("mqtt"))
        assert result.success is True
        # Both collections returned when no query_type
        assert "[OFFICIAL]" in result.output
        assert "[PAST REPAIR]" in result.output

    def test_unknown_query_type_falls_back_to_all_collections(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "ha_release_notes",
            ids=["rn-1"],
            documents=["zha release note"],
            metadatas=[{"source": "release_notes", "version": "2026.9"}],
        )
        store.upsert(
            "repair_history",
            ids=["rep-1"],
            documents=["zha repair history"],
            metadatas=[{"source": "repair_episode", "outcome": "success"}],
        )
        result = asyncio.run(
            executor._query_knowledge("zha", query_type="nonexistent_type")
        )
        assert result.success is True
        # Unknown type: all collections searched
        assert "[OFFICIAL]" in result.output
        assert "[PAST REPAIR]" in result.output

    def test_query_type_routing_map_keys(self):
        from utils.agent.tool_executor import ToolExecutor

        assert "diagnostic" in ToolExecutor._QUERY_TYPE_COLLECTIONS
        assert "procedural" in ToolExecutor._QUERY_TYPE_COLLECTIONS
        assert "generative" in ToolExecutor._QUERY_TYPE_COLLECTIONS
        assert "version_check" in ToolExecutor._QUERY_TYPE_COLLECTIONS

    def test_diagnostic_collections_include_repair_history(self):
        from utils.agent.tool_executor import ToolExecutor

        cols = ToolExecutor._QUERY_TYPE_COLLECTIONS["diagnostic"]
        assert "repair_history" in cols
        assert "ha_release_notes" in cols
        assert "ha_integration_docs" in cols
        assert "strategies" in cols
        assert "hacs_changelogs" in cols

    def test_all_routes_include_strategies(self):
        from utils.agent.tool_executor import ToolExecutor

        for route, cols in ToolExecutor._QUERY_TYPE_COLLECTIONS.items():
            assert "strategies" in cols, f"strategies missing from {route} route"

    def test_version_check_includes_release_notes_strategies_hacs(self):
        from utils.agent.tool_executor import ToolExecutor

        cols = ToolExecutor._QUERY_TYPE_COLLECTIONS["version_check"]
        assert "ha_release_notes" in cols
        assert "strategies" in cols
        assert "hacs_changelogs" in cols
        # integration_docs not in version_check
        assert "ha_integration_docs" not in cols


class TestVersionScoreBoosting:
    """Tests for ha_version score boosting in _query_knowledge."""

    # ------------------------------------------------------------------
    # _parse_ha_version_tuple helper
    # ------------------------------------------------------------------

    def test_parse_version_standard(self):
        from utils.agent.tool_executor import _parse_ha_version_tuple

        assert _parse_ha_version_tuple("2026.9.0") == (2026, 9)

    def test_parse_version_minor_only(self):
        from utils.agent.tool_executor import _parse_ha_version_tuple

        assert _parse_ha_version_tuple("2025.11") == (2025, 11)

    def test_parse_version_beta(self):
        from utils.agent.tool_executor import _parse_ha_version_tuple

        assert _parse_ha_version_tuple("2026.10.0b3") == (2026, 10)

    def test_parse_version_empty_returns_none(self):
        from utils.agent.tool_executor import _parse_ha_version_tuple

        assert _parse_ha_version_tuple("") is None
        assert _parse_ha_version_tuple("not_a_version") is None

    # ------------------------------------------------------------------
    # _version_score_multiplier helper
    # ------------------------------------------------------------------

    def test_multiplier_matching_version_returns_boost(self):
        from utils.agent.tool_executor import _version_score_multiplier

        meta = {"ha_version_min": "2026.9.0", "ha_version_max": "2026.9.0"}
        assert _version_score_multiplier(meta, (2026, 9)) == 1.2

    def test_multiplier_older_than_12_months_returns_penalty(self):
        from utils.agent.tool_executor import _version_score_multiplier

        # 13 months before 2026.9
        meta = {"ha_version_min": "2025.8.0", "ha_version_max": "2025.8.0"}
        assert _version_score_multiplier(meta, (2026, 9)) == 0.5

    def test_multiplier_within_12_months_not_matching_returns_neutral(self):
        from utils.agent.tool_executor import _version_score_multiplier

        # 6 months old, but version range does not span current
        meta = {"ha_version_min": "2026.3.0", "ha_version_max": "2026.3.0"}
        result = _version_score_multiplier(meta, (2026, 9))
        assert result == 1.0

    def test_multiplier_no_version_metadata_returns_neutral(self):
        from utils.agent.tool_executor import _version_score_multiplier

        assert _version_score_multiplier({}, (2026, 9)) == 1.0

    def test_multiplier_open_ended_max_returns_boost(self):
        from utils.agent.tool_executor import _version_score_multiplier

        # No ha_version_max → open-ended, assumed current
        meta = {"ha_version_min": "2026.9.0"}
        assert _version_score_multiplier(meta, (2026, 9)) == 1.2

    # ------------------------------------------------------------------
    # _query_knowledge integration with ha_version
    # ------------------------------------------------------------------

    def _make_executor_with_store(self, tmp_path):
        import sqlite3

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db_path = str(tmp_path / "test.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE agent_memory "
                "(key TEXT, content TEXT, source TEXT, ts REAL)"
            )
            conn.commit()

        store = FakeKnowledgeStore()
        ssh = FakeSSHClient(file_contents={}, command_results={})
        executor = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
            knowledge_store=store,
            db_path=db_path,
        )
        return executor, store

    def test_version_boost_applied_to_matching_chunk(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        # Chunk matching current version (2026.9) — should score higher
        store.upsert(
            "ha_release_notes",
            ids=["new-chunk"],
            documents=["zha breaking change 2026.9"],
            metadatas=[
                {
                    "source": "ha_release_notes/2026.9.0",
                    "ha_version_min": "2026.9.0",
                    "ha_version_max": "2026.9.0",
                }
            ],
        )
        # Old chunk (13 months before current) — should score lower
        store.upsert(
            "ha_release_notes",
            ids=["old-chunk"],
            documents=["zha breaking change 2025.8"],
            metadatas=[
                {
                    "source": "ha_release_notes/2025.8.0",
                    "ha_version_min": "2025.8.0",
                    "ha_version_max": "2025.8.0",
                }
            ],
        )
        result = asyncio.run(
            executor._query_knowledge("zha breaking change", ha_version="2026.9.0")
        )
        assert result.success is True
        # The newer chunk (2026.9) should appear first
        assert result.output.index("2026.9") < result.output.index("2025.8")

    def test_no_ha_version_no_change(self, tmp_path):
        import asyncio

        executor, store = self._make_executor_with_store(tmp_path)
        store.upsert(
            "ha_release_notes",
            ids=["chunk-1"],
            documents=["mqtt change"],
            metadatas=[{"source": "ha_release_notes/2026.9.0"}],
        )
        # Should succeed without version boost and without error
        result = asyncio.run(executor._query_knowledge("mqtt change"))
        assert result.success is True

    def test_auto_detect_version_from_profile(self, tmp_path):
        import asyncio

        from utils.ha.ha_environment import HAEnvironmentProfile

        executor, store = self._make_executor_with_store(tmp_path)
        profile = HAEnvironmentProfile()
        profile.ha_version = "2026.9.0"
        executor.set_ha_profile(profile)

        store.upsert(
            "ha_release_notes",
            ids=["new-v"],
            documents=["new version content"],
            metadatas=[
                {
                    "source": "ha_release_notes/2026.9.0",
                    "ha_version_min": "2026.9.0",
                    "ha_version_max": "2026.9.0",
                }
            ],
        )
        store.upsert(
            "ha_release_notes",
            ids=["old-v"],
            documents=["old version content"],
            metadatas=[
                {
                    "source": "ha_release_notes/2025.8.0",
                    "ha_version_min": "2025.8.0",
                    "ha_version_max": "2025.8.0",
                }
            ],
        )
        # No explicit ha_version — should auto-detect from profile
        result = asyncio.run(executor._query_knowledge("version content"))
        assert result.success is True
        # Newer chunk should appear before older one
        assert result.output.index("2026.9") < result.output.index("2025.8")


class TestRestClientWiring:
    """S1: ToolExecutor stores and exposes the REST client."""

    def _make_executor(self, rest_client=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            ha_rest_client=rest_client,
        )

    def test_rest_client_stored_at_init(self):
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient()
        executor = self._make_executor(rest_client=fake)
        assert executor._rest_client is fake

    def test_rest_client_none_by_default(self):
        executor = self._make_executor()
        assert executor._rest_client is None

    def test_set_rest_client_updates_attribute(self):
        from utils.ha.ha_rest_client import FakeHARestClient

        executor = self._make_executor()
        fake = FakeHARestClient()
        executor.set_rest_client(fake)
        assert executor._rest_client is fake


class TestFakeHARestClientGetText:
    """get_text returns text_responses value (or empty string on miss)."""

    def test_get_text_hit(self):
        import asyncio
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient(text_responses={"/api/error_log": "line1\nline2"})
        result = asyncio.run(fake.get_text("/api/error_log"))
        assert result == "line1\nline2"

    def test_get_text_miss_returns_empty(self):
        import asyncio
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient()
        result = asyncio.run(fake.get_text("/api/missing"))
        assert result == ""


class TestGetEntityHistory:
    """Tests for the get_entity_history tool."""

    def _make_executor(self, rest_client=None):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            ha_rest_client=rest_client,
        )

    def test_no_client_returns_error(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_entity_history", arguments={"entity_id": "sensor.temp"}
                )
            )
        )
        assert not result.success
        assert "REST client" in result.error

    def test_empty_history_returns_message(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient()
        executor = self._make_executor(rest_client=fake)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_entity_history",
                    arguments={"entity_id": "sensor.temp", "hours": 6},
                )
            )
        )
        assert result.success
        assert "No history" in result.output

    def test_history_compacts_unchanged_states(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        # Three entries: two with same state, one change
        entries = [
            {"state": "on", "last_changed": "2026-10-02T10:00:00+00:00"},
            {"state": "on", "last_changed": "2026-10-02T10:05:00+00:00"},
            {"state": "off", "last_changed": "2026-10-02T10:10:00+00:00"},
        ]
        fake = FakeHARestClient(history_responses={"sensor.temp": entries})
        executor = self._make_executor(rest_client=fake)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_entity_history", arguments={"entity_id": "sensor.temp"}
                )
            )
        )
        assert result.success
        lines = [ln for ln in result.output.splitlines() if ln.strip()]
        assert len(lines) == 2  # on → off only

    def test_client_error_returns_failure(self):
        import asyncio

        class _ErrorClient:
            async def get_history(self, *a, **kw):
                raise RuntimeError("timeout")

            async def get_states(self, prefix=None):
                return []

            async def get_state(self, entity_id):
                raise RuntimeError

            async def call_service(self, *a, **kw):
                return {}

            async def get_raw(self, path):
                return {}

            async def get_text(self, path):
                return ""

            async def post(self, path, payload):
                return {}

            async def delete(self, path):
                pass

            async def get_logbook(self, *a, **kw):
                raise RuntimeError("timeout")

            async def render_template(self, template):
                return ""

            async def get_services(self):
                return []

        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor(rest_client=_ErrorClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_entity_history", arguments={"entity_id": "sensor.temp"}
                )
            )
        )
        assert not result.success
        assert "history fetch failed" in result.error


class TestGetLogbook:
    """Tests for the get_logbook tool."""

    def _make_executor(self, rest_client=None):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            ha_rest_client=rest_client,
        )

    def test_no_client_returns_error(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(name="get_logbook", arguments={"entity_id": "sensor.temp"})
            )
        )
        assert not result.success
        assert "REST client" in result.error

    def test_empty_logbook_returns_message(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        executor = self._make_executor(rest_client=FakeHARestClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(name="get_logbook", arguments={"entity_id": "sensor.temp"})
            )
        )
        assert result.success
        assert "No logbook entries" in result.output

    def test_logbook_entry_formatted(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        entries = [
            {
                "when": "2026-10-02T10:00:00+00:00",
                "name": "Temperature",
                "message": "changed to 21°C",
            },
        ]
        fake = FakeHARestClient(logbook_responses={"sensor.temp": entries})
        executor = self._make_executor(rest_client=fake)
        result = asyncio.run(
            executor.execute(
                ToolCall(name="get_logbook", arguments={"entity_id": "sensor.temp"})
            )
        )
        assert result.success
        assert "Temperature" in result.output
        assert "21" in result.output


class TestRenderHaTemplate:
    """Tests for the render_ha_template tool."""

    def _make_executor(self, rest_client=None):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            ha_rest_client=rest_client,
        )

    def test_no_client_returns_error(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="render_ha_template", arguments={"template": "{{ now() }}"}
                )
            )
        )
        assert not result.success
        assert "REST client" in result.error

    def test_empty_template_returns_error(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        executor = self._make_executor(rest_client=FakeHARestClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(name="render_ha_template", arguments={"template": "   "})
            )
        )
        assert not result.success
        assert "empty" in result.error

    def test_template_too_large_returns_error(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        big = "{{ now() }}" * 1000
        executor = self._make_executor(rest_client=FakeHARestClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(name="render_ha_template", arguments={"template": big})
            )
        )
        assert not result.success
        assert "too large" in result.error

    def test_success(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        tmpl = "{{ states('sun.sun') }}"
        fake = FakeHARestClient(template_responses={tmpl: "above_horizon"})
        executor = self._make_executor(rest_client=fake)
        result = asyncio.run(
            executor.execute(
                ToolCall(name="render_ha_template", arguments={"template": tmpl})
            )
        )
        assert result.success
        assert result.output == "above_horizon"


class TestFakeHARestClientNewMethods:
    """FakeHARestClient correctly handles the four new methods."""

    def test_get_history_hit(self):
        import asyncio
        from utils.ha.ha_rest_client import FakeHARestClient

        entries = [{"state": "on", "last_changed": "2026-10-02T10:00:00+00:00"}]
        fake = FakeHARestClient(history_responses={"sensor.x": entries})
        result = asyncio.run(fake.get_history("sensor.x", 6))
        assert result == entries

    def test_get_history_miss(self):
        import asyncio
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient()
        result = asyncio.run(fake.get_history("sensor.x", 6))
        assert result == []

    def test_get_logbook_hit(self):
        import asyncio
        from utils.ha.ha_rest_client import FakeHARestClient

        entries = [{"when": "2026-10-02T10:00:00+00:00", "name": "X", "message": "on"}]
        fake = FakeHARestClient(logbook_responses={"sensor.x": entries})
        result = asyncio.run(fake.get_logbook("sensor.x", 6))
        assert result == entries

    def test_render_template_hit(self):
        import asyncio
        from utils.ha.ha_rest_client import FakeHARestClient

        fake = FakeHARestClient(template_responses={"{{ now() }}": "2026-10-02 10:00"})
        result = asyncio.run(fake.render_template("{{ now() }}"))
        assert result == "2026-10-02 10:00"

    def test_get_services(self):
        import asyncio
        from utils.ha.ha_rest_client import FakeHARestClient

        svcs = [{"domain": "light", "services": {"turn_on": {}, "turn_off": {}}}]
        fake = FakeHARestClient(services=svcs)
        result = asyncio.run(fake.get_services())
        assert result == svcs


class TestSearchIntegrationsWithServices:
    """search_integrations augments with service names when REST client is available."""

    def _make_executor(self, rest_client=None, ha_profile=None):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            ha_rest_client=rest_client,
        )
        if ha_profile is not None:
            executor.set_ha_profile(ha_profile)
        return executor

    def test_includes_service_names_when_client_present(self):
        import asyncio
        from unittest.mock import MagicMock
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        svcs = [{"domain": "light", "services": {"turn_on": {}, "turn_off": {}}}]
        fake = FakeHARestClient(services=svcs)
        executor = self._make_executor(rest_client=fake)

        profile = MagicMock()
        profile.installed_integrations = ["light"]
        profile.hacs_integrations = []
        executor.set_ha_profile(profile)

        result = asyncio.run(
            executor.execute(
                ToolCall(name="search_integrations", arguments={"query": "light"})
            )
        )
        assert result.success
        assert "turn_on" in result.output or "Services" in result.output

    def test_no_service_augmentation_without_client(self):
        import asyncio
        from unittest.mock import MagicMock
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()

        profile = MagicMock()
        profile.installed_integrations = ["light"]
        profile.hacs_integrations = []
        executor.set_ha_profile(profile)

        result = asyncio.run(
            executor.execute(
                ToolCall(name="search_integrations", arguments={"query": "light"})
            )
        )
        assert result.success
        assert "Services" not in result.output


class TestGetSystemErrorLogTool:
    """Tests for the get_system_error_log tool."""

    def _make_executor(self, ws_client=None):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        if ws_client is not None:
            ex.set_ws_client(ws_client)
        return ex

    def test_no_client_returns_error(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(ToolCall(name="get_system_error_log", arguments={}))
        )
        assert not result.success
        assert "WS client" in result.error

    def test_empty_log_returns_message(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        executor = self._make_executor(ws_client=FakeHAWebSocketClient())
        result = asyncio.run(
            executor.execute(ToolCall(name="get_system_error_log", arguments={}))
        )
        assert result.success
        assert "No ERROR+" in result.output

    def test_groups_by_logger_and_sums_count(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entries = [
            {
                "logger": "homeassistant.components.zha",
                "level": "ERROR",
                "message": ["ZHA device timeout"],
                "timestamp": 1000.0,
                "first_occurred": 900.0,
                "count": 3,
            },
            {
                "logger": "homeassistant.components.zha",
                "level": "ERROR",
                "message": ["ZHA coordinator offline"],
                "timestamp": 1010.0,
                "first_occurred": 950.0,
                "count": 1,
            },
            {
                "logger": "homeassistant.components.mqtt",
                "level": "ERROR",
                "message": ["MQTT connection failed"],
                "timestamp": 990.0,
                "first_occurred": 980.0,
                "count": 5,
            },
        ]
        executor = self._make_executor(
            ws_client=FakeHAWebSocketClient(system_log=entries)
        )
        result = asyncio.run(
            executor.execute(ToolCall(name="get_system_error_log", arguments={}))
        )
        assert result.success
        # mqtt has count=5 so sorts first; zha total is 4
        lines = result.output
        assert "mqtt" in lines
        assert "zha" in lines
        mqtt_pos = lines.index("mqtt")
        zha_pos = lines.index("zha")
        assert mqtt_pos < zha_pos

    def test_level_filter_excludes_lower(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entries = [
            {
                "logger": "homeassistant.components.zha",
                "level": "WARNING",
                "message": ["ZHA warning"],
                "timestamp": 1000.0,
                "first_occurred": 900.0,
                "count": 1,
            },
        ]
        executor = self._make_executor(
            ws_client=FakeHAWebSocketClient(system_log=entries)
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_system_error_log",
                    arguments={"level": "ERROR"},
                )
            )
        )
        assert result.success
        assert "No ERROR+" in result.output

    def test_warning_level_includes_warnings(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entries = [
            {
                "logger": "homeassistant.components.zha",
                "level": "WARNING",
                "message": ["ZHA warning"],
                "timestamp": 1000.0,
                "first_occurred": 900.0,
                "count": 1,
            },
        ]
        executor = self._make_executor(
            ws_client=FakeHAWebSocketClient(system_log=entries)
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_system_error_log",
                    arguments={"level": "WARNING"},
                )
            )
        )
        assert result.success
        assert "zha" in result.output

    def test_logger_filter(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entries = [
            {
                "logger": "homeassistant.components.zha",
                "level": "ERROR",
                "message": ["ZHA error"],
                "timestamp": 1000.0,
                "first_occurred": 900.0,
                "count": 1,
            },
            {
                "logger": "homeassistant.components.mqtt",
                "level": "ERROR",
                "message": ["MQTT error"],
                "timestamp": 1001.0,
                "first_occurred": 999.0,
                "count": 2,
            },
        ]
        executor = self._make_executor(
            ws_client=FakeHAWebSocketClient(system_log=entries)
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_system_error_log",
                    arguments={"logger_filter": "zha"},
                )
            )
        )
        assert result.success
        assert "zha" in result.output
        assert "mqtt" not in result.output

    def test_client_error_returns_failure(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        class _ErrorWs:
            async def get_system_log(self):
                raise RuntimeError("connection refused")

            async def get_device_registry(self):
                return []

            async def get_persistent_notifications(self):
                return []

            async def get_repair_issues(self):
                return []

            async def get_config_entries(self):
                return []

            async def get_all_config_entries(self):
                return []

            async def get_ha_components(self):
                return []

            async def get_entity_registry(self):
                return []

            async def list_orphaned_database_entities(self):
                return {}

            async def get_lovelace_dashboards(self):
                return []

            async def get_lovelace_config(self, url_path=None):
                return {}

            async def get_states(self):
                return []

            async def dismiss_notification(self, nid):
                pass

        executor = self._make_executor(ws_client=_ErrorWs())
        result = asyncio.run(
            executor.execute(ToolCall(name="get_system_error_log", arguments={}))
        )
        assert not result.success
        assert "system_log fetch failed" in result.error


class TestFakeHAWebSocketClientSystemLog:
    """FakeHAWebSocketClient correctly handles the system_log parameter."""

    def test_get_system_log_returns_entries(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entries = [
            {
                "logger": "homeassistant.loader",
                "level": "ERROR",
                "message": ["Module not found"],
                "timestamp": 1000.0,
                "first_occurred": 900.0,
                "count": 1,
            }
        ]
        fake = FakeHAWebSocketClient(system_log=entries)
        result = asyncio.run(fake.get_system_log())
        assert result == entries
        assert "get_system_log" in fake.calls

    def test_get_system_log_default_empty(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        fake = FakeHAWebSocketClient()
        result = asyncio.run(fake.get_system_log())
        assert result == []


class TestGetAreaLayout:
    """Tests for the get_area_layout tool."""

    def _make_executor(self, ws_client=None):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        if ws_client is not None:
            ex.set_ws_client(ws_client)
        return ex

    def test_no_client_returns_error(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(ToolCall(name="get_area_layout", arguments={}))
        )
        assert not result.success
        assert "WS client" in result.error

    def test_overview_groups_by_floor(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            area_registry=[
                {"area_id": "kitchen", "name": "Kitchen", "floor_id": "ground"},
                {"area_id": "lounge", "name": "Lounge", "floor_id": "ground"},
                {"area_id": "bedroom", "name": "Bedroom", "floor_id": "upper"},
            ],
            floor_registry=[
                {"floor_id": "ground", "name": "Ground Floor", "level": 0},
                {"floor_id": "upper", "name": "Upper Floor", "level": 1},
            ],
            label_registry=[],
            devices=[
                {"id": "d1", "name": "Light", "area_id": "kitchen"},
                {"id": "d2", "name": "Sensor", "area_id": "kitchen"},
            ],
            entity_registry=[
                {"entity_id": "light.kitchen_main", "area_id": "kitchen"},
            ],
        )
        executor = self._make_executor(ws_client=ws)
        result = asyncio.run(
            executor.execute(ToolCall(name="get_area_layout", arguments={}))
        )
        assert result.success
        assert "Ground Floor" in result.output
        assert "Kitchen" in result.output
        assert "devices=2" in result.output
        assert "entities=1" in result.output
        assert "Upper Floor" in result.output
        assert "Bedroom" in result.output

    def test_area_filter_returns_members(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            area_registry=[
                {
                    "area_id": "kitchen",
                    "name": "Kitchen",
                    "floor_id": "ground",
                    "labels": ["cooking"],
                }
            ],
            floor_registry=[{"floor_id": "ground", "name": "Ground Floor"}],
            label_registry=[{"label_id": "cooking", "name": "Cooking"}],
            devices=[
                {"id": "d1", "name": "Oven", "area_id": "kitchen"},
                {"id": "d2", "name": "Fridge", "area_id": "kitchen"},
                {"id": "d3", "name": "Sofa", "area_id": "lounge"},
            ],
            entity_registry=[
                {
                    "entity_id": "sensor.kitchen_temp",
                    "area_id": "kitchen",
                    "labels": ["cooking"],
                },
                {"entity_id": "light.lounge", "area_id": "lounge", "labels": []},
            ],
        )
        executor = self._make_executor(ws_client=ws)
        result = asyncio.run(
            executor.execute(
                ToolCall(name="get_area_layout", arguments={"area": "Kitchen"})
            )
        )
        assert result.success
        assert "Kitchen" in result.output
        assert "Ground Floor" in result.output
        assert "Cooking" in result.output  # area label resolved
        assert "Oven" in result.output
        assert "Fridge" in result.output
        assert "Sofa" not in result.output  # different area
        assert "sensor.kitchen_temp" in result.output
        assert "light.lounge" not in result.output

    def test_area_filter_case_insensitive(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            area_registry=[{"area_id": "kitchen", "name": "Kitchen", "labels": []}],
            floor_registry=[],
            label_registry=[],
            devices=[],
            entity_registry=[],
        )
        executor = self._make_executor(ws_client=ws)
        result = asyncio.run(
            executor.execute(
                ToolCall(name="get_area_layout", arguments={"area": "kitchen"})
            )
        )
        assert result.success
        assert "Kitchen" in result.output

    def test_unknown_area_returns_not_found(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            area_registry=[{"area_id": "kitchen", "name": "Kitchen", "labels": []}],
            floor_registry=[],
            label_registry=[],
            devices=[],
            entity_registry=[],
        )
        executor = self._make_executor(ws_client=ws)
        result = asyncio.run(
            executor.execute(
                ToolCall(name="get_area_layout", arguments={"area": "Garage"})
            )
        )
        assert result.success
        assert "Garage" in result.output
        assert "No area named" in result.output

    def test_empty_registry_returns_no_areas_message(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            area_registry=[],
            floor_registry=[],
            label_registry=[],
            devices=[],
            entity_registry=[],
        )
        executor = self._make_executor(ws_client=ws)
        result = asyncio.run(
            executor.execute(ToolCall(name="get_area_layout", arguments={}))
        )
        assert result.success
        assert "No areas" in result.output

    def test_unassigned_areas_shown_without_floor(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            area_registry=[{"area_id": "garage", "name": "Garage", "labels": []}],
            floor_registry=[],
            label_registry=[],
            devices=[],
            entity_registry=[],
        )
        executor = self._make_executor(ws_client=ws)
        result = asyncio.run(
            executor.execute(ToolCall(name="get_area_layout", arguments={}))
        )
        assert result.success
        assert "Garage" in result.output

    def test_client_error_returns_failure(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        class _BrokenWS(FakeHAWebSocketClient):
            async def get_area_registry(self) -> list[dict]:
                raise RuntimeError("connection refused")

        executor = self._make_executor(ws_client=_BrokenWS())
        result = asyncio.run(
            executor.execute(ToolCall(name="get_area_layout", arguments={}))
        )
        assert not result.success
        assert "registry fetch failed" in result.error


class TestFakeHAWebSocketClientAreaRegistry:
    """FakeHAWebSocketClient handles area/floor/label_registry params."""

    def test_area_registry_returns_entries(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        areas = [{"area_id": "kitchen", "name": "Kitchen"}]
        fake = FakeHAWebSocketClient(area_registry=areas)
        result = asyncio.run(fake.get_area_registry())
        assert result == areas
        assert "get_area_registry" in fake.calls

    def test_floor_registry_returns_entries(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        floors = [{"floor_id": "ground", "name": "Ground Floor"}]
        fake = FakeHAWebSocketClient(floor_registry=floors)
        result = asyncio.run(fake.get_floor_registry())
        assert result == floors
        assert "get_floor_registry" in fake.calls

    def test_label_registry_returns_entries(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        labels = [{"label_id": "cooking", "name": "Cooking"}]
        fake = FakeHAWebSocketClient(label_registry=labels)
        result = asyncio.run(fake.get_label_registry())
        assert result == labels
        assert "get_label_registry" in fake.calls

    def test_defaults_are_empty(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        fake = FakeHAWebSocketClient()
        assert asyncio.run(fake.get_area_registry()) == []
        assert asyncio.run(fake.get_floor_registry()) == []
        assert asyncio.run(fake.get_label_registry()) == []


class TestGetAutomationTracesExecutor:
    """Tests for the get_automation_traces tool."""

    def _make_executor(self, ws_client=None):
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        if ws_client is not None:
            ex.set_ws_client(ws_client)
        return ex

    def test_no_client_returns_error(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_automation_traces",
                    arguments={"entity_id": "automation.test"},
                )
            )
        )
        assert not result.success
        assert "WS client" in result.error

    def test_invalid_domain_returns_error(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        executor = self._make_executor(ws_client=FakeHAWebSocketClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_automation_traces",
                    arguments={"entity_id": "light.bedroom"},
                )
            )
        )
        assert not result.success
        assert "automation.*" in result.error

    def test_missing_entity_id_returns_error(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        executor = self._make_executor(ws_client=FakeHAWebSocketClient())
        result = asyncio.run(
            executor.execute(ToolCall(name="get_automation_traces", arguments={}))
        )
        assert not result.success

    def test_list_empty_traces(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        executor = self._make_executor(ws_client=FakeHAWebSocketClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_automation_traces",
                    arguments={"entity_id": "automation.turn_on_lights"},
                )
            )
        )
        assert result.success
        assert "No trace runs" in result.output

    def test_list_runs_shows_summary(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        traces = [
            {
                "run_id": "abc123",
                "state": "stopped",
                "script_execution": "finished",
                "timestamp": {"start": "2026-10-02T10:00:00.000"},
                "error": None,
            },
            {
                "run_id": "def456",
                "state": "stopped",
                "script_execution": "aborted",
                "timestamp": {"start": "2026-10-02T09:00:00.000"},
                "error": "condition not met",
            },
        ]
        executor = self._make_executor(ws_client=FakeHAWebSocketClient(traces=traces))
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_automation_traces",
                    arguments={"entity_id": "automation.turn_on_lights"},
                )
            )
        )
        assert result.success
        assert "abc123" in result.output
        assert "def456" in result.output
        assert "aborted" in result.output
        assert "condition not met" in result.output

    def test_list_sorted_most_recent_first(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        traces = [
            {
                "run_id": "old",
                "state": "stopped",
                "script_execution": "finished",
                "timestamp": {"start": "2026-10-01T08:00:00.000"},
            },
            {
                "run_id": "new",
                "state": "stopped",
                "script_execution": "finished",
                "timestamp": {"start": "2026-10-02T10:00:00.000"},
            },
        ]
        executor = self._make_executor(ws_client=FakeHAWebSocketClient(traces=traces))
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_automation_traces",
                    arguments={"entity_id": "automation.test"},
                )
            )
        )
        assert result.success
        assert result.output.index("new") < result.output.index("old")

    def test_get_run_detail_no_trace_returns_message(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        executor = self._make_executor(ws_client=FakeHAWebSocketClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_automation_traces",
                    arguments={
                        "entity_id": "automation.test",
                        "run_id": "abc123",
                    },
                )
            )
        )
        assert result.success
        assert "No trace found" in result.output

    def test_get_run_detail_shows_steps(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        trace_detail = {
            "run_id": "abc123",
            "state": "stopped",
            "script_execution": "finished",
            "error": None,
            "trace": {
                "trigger/0": {
                    "result": {"platform": "state", "entity_id": "binary_sensor.motion"}
                },
                "condition/0": {"result": {"result": True}},
                "action/0": {"result": {"domain": "light", "service": "turn_on"}},
            },
        }
        executor = self._make_executor(
            ws_client=FakeHAWebSocketClient(trace_detail=trace_detail)
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_automation_traces",
                    arguments={
                        "entity_id": "automation.test",
                        "run_id": "abc123",
                    },
                )
            )
        )
        assert result.success
        assert "trigger/0" in result.output
        assert "condition/0" in result.output
        assert "action/0" in result.output
        assert "abc123" in result.output

    def test_variables_stripped_from_output(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        trace_detail = {
            "run_id": "abc123",
            "state": "stopped",
            "trace": {
                "action/0": {
                    "result": {
                        "domain": "light",
                        "variables": {"x": "should_not_appear"},
                        "context": {"id": "ctx123"},
                    }
                },
            },
        }
        executor = self._make_executor(
            ws_client=FakeHAWebSocketClient(trace_detail=trace_detail)
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_automation_traces",
                    arguments={
                        "entity_id": "automation.test",
                        "run_id": "abc123",
                    },
                )
            )
        )
        assert result.success
        assert "should_not_appear" not in result.output
        assert "ctx123" not in result.output

    def test_script_domain_accepted(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        traces = [
            {
                "run_id": "s1",
                "state": "stopped",
                "script_execution": "finished",
                "timestamp": {"start": "2026-10-02T10:00:00.000"},
            }
        ]
        executor = self._make_executor(ws_client=FakeHAWebSocketClient(traces=traces))
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_automation_traces",
                    arguments={"entity_id": "script.morning_routine"},
                )
            )
        )
        assert result.success
        assert "s1" in result.output

    def test_list_traces_fake_records_call(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        fake = FakeHAWebSocketClient(traces=[{"run_id": "r1", "state": "stopped"}])
        result = asyncio.run(fake.list_traces("automation", "automation.test"))
        assert result == [{"run_id": "r1", "state": "stopped"}]
        assert "list_traces:automation:automation.test" in fake.calls

    def test_get_trace_fake_records_call(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        detail = {"run_id": "r1", "state": "stopped", "trace": {}}
        fake = FakeHAWebSocketClient(trace_detail=detail)
        result = asyncio.run(fake.get_trace("automation", "automation.test", "r1"))
        assert result == detail
        assert "get_trace:automation:automation.test:r1" in fake.calls

    def test_fake_defaults_empty(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        fake = FakeHAWebSocketClient()
        assert asyncio.run(fake.list_traces("automation")) == []
        assert asyncio.run(fake.get_trace("automation", "automation.test", "r")) == {}


# ---------------------------------------------------------------------------
# TestGetIntegrationDiagnostics
# ---------------------------------------------------------------------------


class TestGetIntegrationDiagnostics:
    """Tests for the get_integration_diagnostics tool."""

    def _make_executor(self, rest_client=None, ws_client=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        if rest_client is not None:
            ex.set_rest_client(rest_client)
        if ws_client is not None:
            ex.set_ws_client(ws_client)
        return ex

    def test_no_rest_client_returns_error(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_integration_diagnostics",
                    arguments={"domain_or_entry_id": "hue"},
                )
            )
        )
        assert not result.success
        assert "REST client" in result.error

    def test_missing_argument_returns_error(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        executor = self._make_executor(rest_client=FakeHARestClient())
        result = asyncio.run(
            executor.execute(ToolCall(name="get_integration_diagnostics", arguments={}))
        )
        assert not result.success
        assert "required" in result.error

    def test_entry_not_found_returns_error(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        executor = self._make_executor(
            rest_client=FakeHARestClient(),
            ws_client=FakeHAWebSocketClient(),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_integration_diagnostics",
                    arguments={"domain_or_entry_id": "unknown_domain"},
                )
            )
        )
        assert not result.success
        assert "No config entry" in result.error

    def test_returns_diagnostics_on_success(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entry_id = "abc123"
        diag_data = {"host": "192.168.1.100", "version": "1.2.3"}
        fake_rest = FakeHARestClient(diagnostics_responses={entry_id: diag_data})
        fake_ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "hue", "entry_id": entry_id, "state": "loaded"}]
        )
        executor = self._make_executor(rest_client=fake_rest, ws_client=fake_ws)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_integration_diagnostics",
                    arguments={"domain_or_entry_id": "hue"},
                )
            )
        )
        assert result.success
        assert "192.168.1.100" in result.output

    def test_sensitive_keys_are_redacted(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entry_id = "abc123"
        diag_data = {
            "api_key": "super_secret",
            "token": "bearer_xyz",
            "password": "hunter2",
            "host": "192.168.1.100",
            "nested": {"api_key": "also_secret", "name": "visible"},
        }
        fake_rest = FakeHARestClient(diagnostics_responses={entry_id: diag_data})
        fake_ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "hue", "entry_id": entry_id, "state": "loaded"}]
        )
        executor = self._make_executor(rest_client=fake_rest, ws_client=fake_ws)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_integration_diagnostics",
                    arguments={"domain_or_entry_id": "hue"},
                )
            )
        )
        assert result.success
        assert "super_secret" not in result.output
        assert "bearer_xyz" not in result.output
        assert "hunter2" not in result.output
        assert "also_secret" not in result.output
        assert "[REDACTED]" in result.output
        assert "192.168.1.100" in result.output
        assert "visible" in result.output

    def test_direct_entry_id_lookup(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        entry_id = "abcdef1234567890abcdef1234567890"
        diag_data = {"status": "ok"}
        fake_rest = FakeHARestClient(diagnostics_responses={entry_id: diag_data})
        executor = self._make_executor(rest_client=fake_rest)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_integration_diagnostics",
                    arguments={"domain_or_entry_id": entry_id},
                )
            )
        )
        assert result.success
        assert "ok" in result.output

    def test_rest_error_returns_failure(self):
        import httpx
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        class ErrorRestClient(FakeHARestClient):
            async def get_config_entry_diagnostics(self, entry_id: str) -> dict:
                raise httpx.HTTPStatusError(
                    "500",
                    request=httpx.Request("GET", "http://fake"),
                    response=httpx.Response(500),
                )

        entry_id = "abc123"
        executor = self._make_executor(
            rest_client=ErrorRestClient(),
            ws_client=FakeHAWebSocketClient(
                config_entries=[
                    {"domain": "hue", "entry_id": entry_id, "state": "loaded"}
                ]
            ),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_integration_diagnostics",
                    arguments={"domain_or_entry_id": "hue"},
                )
            )
        )
        assert not result.success
        assert "Diagnostics fetch failed" in result.error


# ---------------------------------------------------------------------------
# TestReloadIntegration
# ---------------------------------------------------------------------------


class TestReloadIntegration:
    """Tests for the reload_integration tool (gated write)."""

    def _make_executor(self, rest_client=None, ws_client=None, auto_execute=True):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=auto_execute),
            notifier=FakeNotifier(),
        )
        if rest_client is not None:
            ex.set_rest_client(rest_client)
        if ws_client is not None:
            ex.set_ws_client(ws_client)
        return ex

    def test_no_rest_client_returns_error(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="reload_integration",
                    arguments={"domain_or_entry_id": "hue", "reason": "stuck"},
                )
            )
        )
        assert not result.success
        assert "REST client" in result.error

    def test_missing_argument_returns_error(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        executor = self._make_executor(rest_client=FakeHARestClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(name="reload_integration", arguments={"reason": "stuck"})
            )
        )
        assert not result.success
        assert "required" in result.error

    def test_entry_not_found_returns_error(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        executor = self._make_executor(
            rest_client=FakeHARestClient(),
            ws_client=FakeHAWebSocketClient(),
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="reload_integration",
                    arguments={
                        "domain_or_entry_id": "unknown_domain",
                        "reason": "stuck",
                    },
                )
            )
        )
        assert not result.success
        assert "No config entry" in result.error

    def test_queues_for_approval_when_gate_denies(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entry_id = "abc123"
        fake_rest = FakeHARestClient()
        fake_ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "hue", "entry_id": entry_id, "state": "loaded"}]
        )
        # auto_execute=False → gate returns not-approved
        executor = self._make_executor(
            rest_client=fake_rest, ws_client=fake_ws, auto_execute=False
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="reload_integration",
                    arguments={"domain_or_entry_id": "hue", "reason": "stuck"},
                )
            )
        )
        assert not result.success
        assert result.awaiting_approval
        assert fake_rest.reloaded == []

    def test_reloads_when_gate_approves(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entry_id = "abc123"
        fake_rest = FakeHARestClient()
        fake_ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "hue", "entry_id": entry_id, "state": "loaded"}]
        )
        executor = self._make_executor(
            rest_client=fake_rest, ws_client=fake_ws, auto_execute=True
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="reload_integration",
                    arguments={"domain_or_entry_id": "hue", "reason": "stuck"},
                )
            )
        )
        assert result.success
        assert entry_id in fake_rest.reloaded

    def test_multi_entry_domain_prefers_subject_entry(self):
        """When a domain has several entries the subject entry (from finding) wins."""
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        from utils.ha.device_availability import OfflineFinding

        subject_id = "bulb1"
        other_id = "bulb2"
        fake_rest = FakeHARestClient()
        fake_ws = FakeHAWebSocketClient(
            config_entries=[
                {
                    "domain": "lifx",
                    "entry_id": subject_id,
                    "state": "loaded",
                    "title": "Candle 1",
                },
                {
                    "domain": "lifx",
                    "entry_id": other_id,
                    "state": "loaded",
                    "title": "Candle 2",
                },
            ]
        )
        executor = self._make_executor(
            rest_client=fake_rest, ws_client=fake_ws, auto_execute=True
        )
        # Inject a device-availability finding that names subject_id.
        finding = OfflineFinding(
            config_entry_id=subject_id,
            domain="lifx",
            devices=[],
        )
        executor.set_device_availability_finding(finding)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="reload_integration",
                    arguments={"domain_or_entry_id": "lifx", "reason": "dropped"},
                )
            )
        )
        assert result.success
        assert subject_id in fake_rest.reloaded
        assert other_id not in fake_rest.reloaded

    def test_multi_entry_domain_no_subject_returns_error(self):
        """When a domain has multiple entries and no subject, return an error listing them."""
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        fake_rest = FakeHARestClient()
        fake_ws = FakeHAWebSocketClient(
            config_entries=[
                {
                    "domain": "lifx",
                    "entry_id": "bulb1",
                    "state": "loaded",
                    "title": "Candle 1",
                },
                {
                    "domain": "lifx",
                    "entry_id": "bulb2",
                    "state": "loaded",
                    "title": "Candle 2",
                },
            ]
        )
        executor = self._make_executor(
            rest_client=fake_rest, ws_client=fake_ws, auto_execute=True
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="reload_integration",
                    arguments={"domain_or_entry_id": "lifx", "reason": "dropped"},
                )
            )
        )
        assert not result.success
        assert "2 config entries" in result.error
        assert "bulb1" in result.error
        assert "bulb2" in result.error

    def test_read_back_state_included_in_output(self):
        """Entry state is read back and included in the result output."""
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entry_id = "abc123"
        fake_rest = FakeHARestClient()
        fake_ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "hue", "entry_id": entry_id, "state": "loaded"}]
        )
        executor = self._make_executor(
            rest_client=fake_rest, ws_client=fake_ws, auto_execute=True
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="reload_integration",
                    arguments={"domain_or_entry_id": "hue", "reason": "test"},
                )
            )
        )
        assert result.success
        assert "loaded" in result.output

    def test_setup_error_state_reported_as_failure(self):
        """A reload that leaves the entry in setup_error reports success=False."""
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entry_id = "abc123"
        fake_rest = FakeHARestClient()
        # WS client returns setup_error state after reload.
        fake_ws = FakeHAWebSocketClient(
            config_entries=[
                {"domain": "lifx", "entry_id": entry_id, "state": "setup_error"}
            ]
        )
        executor = self._make_executor(
            rest_client=fake_rest, ws_client=fake_ws, auto_execute=True
        )
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="reload_integration",
                    arguments={"domain_or_entry_id": "lifx", "reason": "test"},
                )
            )
        )
        assert not result.success
        assert "setup_error" in (result.error or result.output)
        assert entry_id in fake_rest.reloaded

    def test_stale_guard_skips_reload_when_device_already_recovered(self):
        """reload_integration returns an error (not a reload) when subject entities are online."""
        from utils.agent.tool_registry import ToolCall
        from utils.ha.device_availability import OfflineFinding
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entry_id = "entry-wiz"
        fake_rest = FakeHARestClient()
        fake_ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "wiz", "entry_id": entry_id, "state": "loaded"}],
            states=[
                {
                    "entity_id": "light.masthead",
                    "state": "on",
                    "last_changed": "2023-11-16T09:22:03Z",
                }
            ],
        )
        executor = self._make_executor(
            rest_client=fake_rest, ws_client=fake_ws, auto_execute=True
        )
        # Attach a finding whose entity_ids are all online in fake_ws
        finding = OfflineFinding(
            domain="wiz",
            config_entry_id=entry_id,
            devices=[
                {
                    "name": "Masthead",
                    "device_id": "dev-wiz",
                    "offline_since": 0.0,
                    "entity_ids": ["light.masthead"],
                }
            ],
        )
        executor.set_device_availability_finding(finding)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="reload_integration",
                    arguments={"domain_or_entry_id": "wiz", "reason": "offline"},
                )
            )
        )
        assert not result.success
        assert "recovered" in result.error
        assert fake_rest.reloaded == []

    def test_stale_guard_does_not_skip_when_no_finding(self):
        """When no finding is set, the stale guard is a no-op and reload proceeds."""
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        entry_id = "entry-hue"
        fake_rest = FakeHARestClient()
        fake_ws = FakeHAWebSocketClient(
            config_entries=[{"domain": "hue", "entry_id": entry_id, "state": "loaded"}],
            states=[{"entity_id": "light.office", "state": "on", "last_changed": ""}],
        )
        executor = self._make_executor(
            rest_client=fake_rest, ws_client=fake_ws, auto_execute=True
        )
        # No finding set → stale guard does not fire
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="reload_integration",
                    arguments={"domain_or_entry_id": "hue", "reason": "test"},
                )
            )
        )
        assert result.success
        assert entry_id in fake_rest.reloaded


# TestCallService
# ---------------------------------------------------------------------------


class TestCallService:
    """Tests for the call_service tool (gated write)."""

    def _make_executor(self, rest_client=None, auto_execute=True):
        import asyncio

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=auto_execute),
            notifier=FakeNotifier(),
        )
        if rest_client is not None:
            ex.set_rest_client(rest_client)
        return ex

    def test_no_rest_client_returns_error(self):
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="call_service",
                    arguments={
                        "domain": "light",
                        "service": "turn_on",
                        "reason": "test",
                    },
                )
            )
        )
        assert not result.success
        assert "REST client" in result.error

    def test_missing_domain_returns_error(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        executor = self._make_executor(rest_client=FakeHARestClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="call_service",
                    arguments={"domain": "", "service": "turn_on", "reason": "test"},
                )
            )
        )
        assert not result.success
        assert "required" in result.error

    def test_blocked_service_returns_error(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        executor = self._make_executor(rest_client=FakeHARestClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="call_service",
                    arguments={
                        "domain": "homeassistant",
                        "service": "restart",
                        "reason": "test",
                    },
                )
            )
        )
        assert not result.success
        assert "blocked" in result.error.lower()

    def test_low_risk_auto_executes_when_gate_approves(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        fake_rest = FakeHARestClient()
        executor = self._make_executor(rest_client=fake_rest, auto_execute=True)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="call_service",
                    arguments={
                        "domain": "light",
                        "service": "turn_on",
                        "data": {"brightness_pct": 80},
                        "target": {"entity_id": "light.living_room"},
                        "reason": "dim for movie",
                    },
                )
            )
        )
        assert result.success
        assert any(
            d == "light" and s == "turn_on" for d, s, _ in fake_rest.service_calls
        )

    def test_queues_for_approval_when_gate_denies(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        fake_rest = FakeHARestClient()
        executor = self._make_executor(rest_client=fake_rest, auto_execute=False)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="call_service",
                    arguments={
                        "domain": "light",
                        "service": "turn_on",
                        "reason": "test",
                    },
                )
            )
        )
        assert not result.success
        assert result.awaiting_approval
        assert fake_rest.service_calls == []

    def test_high_risk_produces_card_when_gate_denies(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_rest_client import FakeHARestClient

        fake_rest = FakeHARestClient()
        executor = self._make_executor(rest_client=fake_rest, auto_execute=False)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="call_service",
                    arguments={
                        "domain": "lock",
                        "service": "unlock",
                        "reason": "test",
                    },
                )
            )
        )
        assert not result.success
        assert result.awaiting_approval
        assert fake_rest.service_calls == []


class TestGetRecentEvents:
    """get_recent_events tool routes to _event_subscriber and filters correctly."""

    def _make_executor(self, subscriber=None):
        import asyncio

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        if subscriber is not None:
            ex.set_event_subscriber(subscriber)
        return ex

    def _events(self, *types):
        import time

        return [
            {"event_type": t, "time": time.time(), "data": {}, "entity_id": f"e.{i}"}
            for i, t in enumerate(types)
        ]

    def test_no_subscriber_returns_error(self):
        import asyncio

        from utils.agent.tool_registry import ToolCall

        ex = self._make_executor()
        result = asyncio.run(
            ex.execute(ToolCall(name="get_recent_events", arguments={}))
        )
        assert not result.success
        assert "not available" in result.output.lower()

    def test_empty_buffer_returns_success_message(self):
        import asyncio

        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_event_subscriber import FakeHAEventSubscriber

        ex = self._make_executor(subscriber=FakeHAEventSubscriber(events=[]))
        result = asyncio.run(
            ex.execute(ToolCall(name="get_recent_events", arguments={}))
        )
        assert result.success
        assert "no events" in result.output.lower()

    def test_returns_formatted_events(self):
        import asyncio

        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_event_subscriber import FakeHAEventSubscriber

        events = self._events("automation_triggered", "repairs_issue_registry_updated")
        ex = self._make_executor(subscriber=FakeHAEventSubscriber(events=events))
        result = asyncio.run(
            ex.execute(ToolCall(name="get_recent_events", arguments={}))
        )
        assert result.success
        assert "automation_triggered" in result.output
        assert "repairs_issue_registry_updated" in result.output

    def test_filter_by_event_type(self):
        import asyncio

        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_event_subscriber import FakeHAEventSubscriber

        events = self._events("state_changed", "automation_triggered")
        ex = self._make_executor(subscriber=FakeHAEventSubscriber(events=events))
        result = asyncio.run(
            ex.execute(
                ToolCall(
                    name="get_recent_events",
                    arguments={"event_type": "state_changed"},
                )
            )
        )
        assert result.success
        assert "state_changed" in result.output
        assert "automation_triggered" not in result.output

    def test_limit_clamped_to_100(self):
        import asyncio

        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_event_subscriber import FakeHAEventSubscriber

        ex = self._make_executor(
            subscriber=FakeHAEventSubscriber(events=self._events("state_changed"))
        )
        result = asyncio.run(
            ex.execute(
                ToolCall(
                    name="get_recent_events",
                    arguments={"limit": 9999},
                )
            )
        )
        assert result.success

    def test_disconnected_subscriber_shows_warning(self):
        import asyncio

        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_event_subscriber import FakeHAEventSubscriber

        events = self._events("automation_triggered")
        ex = self._make_executor(
            subscriber=FakeHAEventSubscriber(events=events, connected=False)
        )
        result = asyncio.run(
            ex.execute(ToolCall(name="get_recent_events", arguments={}))
        )
        assert result.success
        assert "disconnected" in result.output.lower()

    def test_set_event_subscriber_stores_reference(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ha_event_subscriber import FakeHAEventSubscriber

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        fake_sub = FakeHAEventSubscriber()
        ex.set_event_subscriber(fake_sub)
        assert ex._event_subscriber is fake_sub


# ---------------------------------------------------------------------------
# TestGetStatistics
# ---------------------------------------------------------------------------


class TestGetStatistics:
    """_get_statistics fetches recorder long-term statistics via WS client."""

    def _make_executor(self, ws=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
            ha_ws_client=ws,
        )

    def test_no_ws_client_returns_error(self):
        import asyncio

        executor = self._make_executor(ws=None)
        result = asyncio.run(
            executor._get_statistics(
                statistic_ids=["sensor.energy"],
                start_time="2026-01-01 00:00:00",
                end_time=None,
                period="hour",
                types=["mean"],
            )
        )
        assert result.success is False
        assert "WS client" in (result.error or "")

    def test_empty_statistic_ids_returns_error(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient()
        executor = self._make_executor(ws=ws)
        result = asyncio.run(
            executor._get_statistics(
                statistic_ids=[],
                start_time="2026-01-01 00:00:00",
                end_time=None,
                period="hour",
                types=["mean"],
            )
        )
        assert result.success is False
        assert "statistic_ids" in (result.error or "")

    def test_returns_formatted_buckets(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        data = {
            "sensor.energy": [
                {"start": 1700000000000, "mean": 1.5},
                {"start": 1700003600000, "mean": 2.3},
            ]
        }
        ws = FakeHAWebSocketClient()
        ws.set_statistics(data)
        executor = self._make_executor(ws=ws)
        result = asyncio.run(
            executor._get_statistics(
                statistic_ids=["sensor.energy"],
                start_time="2026-01-01 00:00:00",
                end_time=None,
                period="hour",
                types=["mean"],
            )
        )
        assert result.success is True
        assert "sensor.energy" in result.output
        assert "2 buckets" in result.output

    def test_empty_response_returns_no_statistics_found(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient()  # set_statistics not called → {}
        executor = self._make_executor(ws=ws)
        result = asyncio.run(
            executor._get_statistics(
                statistic_ids=["sensor.energy"],
                start_time="2026-01-01 00:00:00",
                end_time=None,
                period="hour",
                types=["mean"],
            )
        )
        assert result.success is True
        assert "No statistics" in result.output

    def test_ws_exception_returns_error(self):
        import asyncio
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        class _BrokenWS(FakeHAWebSocketClient):
            async def get_statistics(self, **kwargs):  # type: ignore[override]
                raise RuntimeError("connection refused")

        executor = self._make_executor(ws=_BrokenWS())
        result = asyncio.run(
            executor._get_statistics(
                statistic_ids=["sensor.energy"],
                start_time="2026-01-01 00:00:00",
                end_time=None,
                period="hour",
                types=["mean"],
            )
        )
        assert result.success is False
        assert "connection refused" in (result.error or "")

    def test_dispatch_via_execute(self):
        """get_statistics is reachable through ToolExecutor.execute."""
        import asyncio
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        data = {"sensor.energy": [{"start": 1700000000000, "mean": 5.0}]}
        ws = FakeHAWebSocketClient()
        ws.set_statistics(data)
        executor = self._make_executor(ws=ws)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_statistics",
                    arguments={
                        "statistic_ids": ["sensor.energy"],
                        "start_time": "2026-01-01 00:00:00",
                        "period": "hour",
                        "types": ["mean"],
                    },
                )
            )
        )
        assert result.success is True
        assert "sensor.energy" in result.output


# ── _propose_automation ───────────────────────────────────────────────────────


class TestProposeAutomation:
    """Tests for the propose_automation tool."""

    def _make_executor(self, ws_client=None, auto_execute=True):
        import asyncio

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=auto_execute),
            notifier=FakeNotifier(),
        )
        if ws_client is not None:
            ex.set_ws_client(ws_client)
        return ex

    def test_missing_ws_client_returns_error(self):
        import asyncio

        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="propose_automation",
                    arguments={
                        "alias": "Turn off lights",
                        "description": "Test",
                        "mode": "single",
                        "trigger": [{"platform": "time", "at": "00:00:00"}],
                        "action": [{"service": "light.turn_off"}],
                    },
                )
            )
        )
        assert not result.success
        assert "WebSocket" in (result.error or "")

    def test_missing_alias_returns_error(self):
        import asyncio

        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        executor = self._make_executor(ws_client=FakeHAWebSocketClient())
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="propose_automation",
                    arguments={
                        "alias": "",
                        "description": "Test",
                        "mode": "single",
                        "trigger": [{"platform": "time", "at": "00:00:00"}],
                        "action": [{"service": "light.turn_off"}],
                    },
                )
            )
        )
        assert not result.success
        assert "required" in (result.error or "").lower()

    def test_validation_error_stops_before_card(self):
        """When validate_config returns an invalid component, no card is raised."""
        import asyncio

        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient()
        ws.set_validate_automation_result(
            {
                "trigger": {"valid": True, "error": None},
                "action": {"valid": False, "error": "Invalid service format"},
            }
        )
        executor = self._make_executor(ws_client=ws)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="propose_automation",
                    arguments={
                        "alias": "Bad automation",
                        "description": "Test",
                        "mode": "single",
                        "trigger": [{"platform": "time", "at": "00:00:00"}],
                        "action": [{"service": "bad"}],
                    },
                )
            )
        )
        assert not result.success
        assert "action" in (result.error or "")
        assert "Invalid service format" in (result.error or "")

    def test_happy_path_raises_card_when_gate_queues(self):
        """Valid automation → gate queues for approval → awaiting_approval result."""
        import asyncio

        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient()
        ws.set_validate_automation_result(
            {
                "trigger": {"valid": True, "error": None},
                "action": {"valid": True, "error": None},
            }
        )
        executor = self._make_executor(ws_client=ws, auto_execute=False)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="propose_automation",
                    arguments={
                        "alias": "Turn off lights at midnight",
                        "description": "Saves energy",
                        "mode": "single",
                        "trigger": [{"platform": "time", "at": "00:00:00"}],
                        "action": [{"service": "light.turn_off"}],
                    },
                )
            )
        )
        assert not result.success
        assert result.awaiting_approval is True
        assert "queued for approval" in (result.output or "")


class TestProposeDashboardEdit:
    """Tests for the propose_dashboard_edit tool."""

    def _make_db(self, tmp_path: "Path") -> str:
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "test.db")
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.init_local_database()
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]
        return db_path

    def _make_executor(self, ws_client=None, auto_execute=False, db_path=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=auto_execute),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        if ws_client is not None:
            ex.set_ws_client(ws_client)
        return ex

    def _make_ws(
        self,
        entity_registry=None,
        lovelace_configs=None,
        lovelace_dashboards=None,
        states=None,
    ):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        return FakeHAWebSocketClient(
            entity_registry=entity_registry or [],
            lovelace_configs=lovelace_configs or {None: {"views": []}},
            lovelace_dashboards=lovelace_dashboards or [],
            states=states or [],
        )

    def test_missing_ws_client_returns_error(self, tmp_path):
        import asyncio

        executor = self._make_executor()
        result = asyncio.run(
            executor._propose_dashboard_edit(
                old_entity_id="fan.kasa",
                reason="stale",
            )
        )
        assert not result.success
        assert "WebSocket" in (result.error or "")

    def test_empty_old_entity_id_returns_error(self, tmp_path):
        import asyncio

        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        executor = self._make_executor(ws_client=FakeHAWebSocketClient())
        result = asyncio.run(
            executor._propose_dashboard_edit(
                old_entity_id="",
                reason="stale",
            )
        )
        assert not result.success
        assert "old_entity_id" in (result.error or "").lower()

    def test_unknown_dashboard_returns_error(self, tmp_path):
        import asyncio

        ws = self._make_ws(
            lovelace_dashboards=[{"url_path": "dashboard-dashy", "title": "Dashy"}],
            lovelace_configs={"dashboard-dashy": {"views": []}},
        )
        executor = self._make_executor(ws_client=ws)
        result = asyncio.run(
            executor._propose_dashboard_edit(
                dashboard="NoSuchDash",
                old_entity_id="fan.kasa",
                reason="stale",
            )
        )
        assert not result.success
        assert "not found" in (result.error or "").lower()

    def test_entity_not_in_config_returns_error(self, tmp_path):
        import asyncio

        cfg = {"views": [{"title": "Home", "cards": [{"entity": "light.other"}]}]}
        ws = self._make_ws(lovelace_configs={None: cfg})
        executor = self._make_executor(ws_client=ws)
        result = asyncio.run(
            executor._propose_dashboard_edit(
                old_entity_id="fan.kasa",
                reason="stale",
            )
        )
        assert not result.success
        assert "not found" in (result.error or "").lower()

    def test_replacement_not_in_registry_returns_error(self, tmp_path):
        import asyncio

        cfg = {"views": [{"title": "Home", "cards": [{"entity": "fan.kasa"}]}]}
        ws = self._make_ws(
            entity_registry=[{"entity_id": "light.other"}],
            lovelace_configs={None: cfg},
            states=[],
        )
        executor = self._make_executor(ws_client=ws)
        result = asyncio.run(
            executor._propose_dashboard_edit(
                old_entity_id="fan.kasa",
                new_entity_id="switch.nonexistent",
                reason="stale",
            )
        )
        assert not result.success
        assert "not found" in (result.error or "").lower()

    def test_remove_queues_card(self, tmp_path):
        """Remove (no new_entity_id) → awaiting_approval when gate queues."""
        import asyncio

        cfg = {"views": [{"title": "Home", "cards": [{"entity": "fan.kasa"}]}]}
        ws = self._make_ws(lovelace_configs={None: cfg})
        executor = self._make_executor(
            ws_client=ws, auto_execute=False, db_path=self._make_db(tmp_path)
        )
        result = asyncio.run(
            executor._propose_dashboard_edit(
                old_entity_id="fan.kasa",
                reason="entity removed",
            )
        )
        assert not result.success
        assert result.awaiting_approval is True
        assert "queued for approval" in (result.output or "")
        # Card payload should have action=remove
        notifier = executor._notifier
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["action"] == "remove"
        assert payload["entity_id"] == "fan.kasa"

    def test_replace_queues_card_with_proposed_entity(self, tmp_path):
        """Replace → awaiting_approval; payload contains proposed_entity_id."""
        import asyncio

        cfg = {"views": [{"title": "Home", "cards": [{"entity": "fan.kasa"}]}]}
        ws = self._make_ws(
            entity_registry=[{"entity_id": "switch.vornado"}],
            lovelace_configs={None: cfg},
        )
        executor = self._make_executor(
            ws_client=ws, auto_execute=False, db_path=self._make_db(tmp_path)
        )
        result = asyncio.run(
            executor._propose_dashboard_edit(
                old_entity_id="fan.kasa",
                new_entity_id="switch.vornado",
                reason="Matter switch replaced helper",
                was_switch_as_x=True,
            )
        )
        assert not result.success
        assert result.awaiting_approval is True
        payload = executor._notifier.sent[0]["payload"]
        assert payload["action"] == "replace"
        assert payload["proposed_entity_id"] == "switch.vornado"
        assert payload["was_switch_as_x"] is True

    def test_replacement_found_via_state_not_registry(self, tmp_path):
        """Replacement exists in states (YAML entity) even if not in registry."""
        import asyncio

        cfg = {"views": [{"title": "Home", "cards": [{"entity": "fan.kasa"}]}]}
        ws = self._make_ws(
            entity_registry=[],
            lovelace_configs={None: cfg},
            states=[{"entity_id": "switch.vornado"}],
        )
        executor = self._make_executor(
            ws_client=ws, auto_execute=False, db_path=self._make_db(tmp_path)
        )
        result = asyncio.run(
            executor._propose_dashboard_edit(
                old_entity_id="fan.kasa",
                new_entity_id="switch.vornado",
                reason="via state",
            )
        )
        assert result.awaiting_approval is True

    def test_auto_approved_replace_applies_edit(self, tmp_path, monkeypatch, pueo_dirs):
        """At FULL_AUTONOMOUS (auto_execute=True) the edit is written to HA immediately."""
        import asyncio

        cfg = {"views": [{"title": "Home", "cards": [{"entity": "fan.kasa"}]}]}
        ws = self._make_ws(
            entity_registry=[{"entity_id": "switch.vornado"}],
            lovelace_configs={None: cfg},
        )
        executor = self._make_executor(
            ws_client=ws, auto_execute=True, db_path=self._make_db(tmp_path)
        )
        result = asyncio.run(
            executor._propose_dashboard_edit(
                old_entity_id="fan.kasa",
                new_entity_id="switch.vornado",
                reason="Matter re-add",
            )
        )
        assert result.success
        assert result.awaiting_approval is not True
        assert "applied" in (result.output or "").lower()
        # The WS client should have recorded a save call.
        assert any("save_lovelace_config" in c for c in ws.calls)
        # No HITL notification sent — was auto-applied.
        assert len(executor._notifier.sent) == 0

    def test_auto_approved_remove_applies_edit(self, tmp_path, monkeypatch, pueo_dirs):
        """At FULL_AUTONOMOUS (auto_execute=True) a remove edit is written immediately."""
        import asyncio

        cfg = {"views": [{"title": "Home", "cards": [{"entity": "fan.kasa"}]}]}
        ws = self._make_ws(lovelace_configs={None: cfg})
        executor = self._make_executor(
            ws_client=ws, auto_execute=True, db_path=self._make_db(tmp_path)
        )
        result = asyncio.run(
            executor._propose_dashboard_edit(
                old_entity_id="fan.kasa",
                reason="entity deleted",
            )
        )
        assert result.success
        assert "applied" in (result.output or "").lower()
        assert any("save_lovelace_config" in c for c in ws.calls)


class TestFinishLovelaceInvestigationReplacement:
    """finish_lovelace_investigation sends dashboard_entity card when replacement matches."""

    def _make_db(self, tmp_path: "Path") -> str:
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "test.db")
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.init_local_database()
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]
        return db_path

    def _make_executor(self, db_path):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),  # type: ignore[arg-type]
            notifier=FakeNotifier(),
            db_path=db_path,
        )

    def test_exact_replacement_sends_dashboard_entity_card(self, tmp_path):
        """When replacement_entity_id matches an exact-name candidate, send dashboard_entity."""
        import asyncio

        from utils.ha.lovelace_utils import EntityReplacement

        db_path = self._make_db(tmp_path)
        ex = self._make_executor(db_path)
        ex.set_lovelace_suspicious(["fan.kasa"])
        ex.set_lovelace_replacements(
            {
                "fan.kasa": [
                    EntityReplacement(
                        entity_id="switch.vornado",
                        reason="entity name 'Vornado' matches",
                        confidence="exact_name",
                        was_switch_as_x=True,
                    )
                ]
            }
        )

        asyncio.run(
            ex._finish_lovelace_investigation(
                findings=[
                    {
                        "entity_ids": ["fan.kasa"],
                        "title": "Stale fan entity",
                        "description": "Old helper replaced by Matter switch",
                        "suggested_actions": [],
                        "chat_needed": False,
                        "initial_chat_message": "",
                        "replacement_entity_id": "switch.vornado",
                    }
                ]
            )
        )

        notifier = ex._notifier
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["card_type"] == "dashboard_entity"
        assert payload["entity_id"] == "fan.kasa"
        assert payload["proposed_entity_id"] == "switch.vornado"
        assert payload["action"] == "replace"
        assert payload["was_switch_as_x"] is True
        # Note in body
        assert "helper" in notifier.sent[0]["body"].lower()

    def test_no_replacement_sends_advisory_card(self, tmp_path):
        """When no replacement_entity_id, send standard ha_config_issue advisory."""
        import asyncio

        db_path = self._make_db(tmp_path)
        ex = self._make_executor(db_path)
        ex.set_lovelace_suspicious(["fan.kasa"])

        asyncio.run(
            ex._finish_lovelace_investigation(
                findings=[
                    {
                        "entity_ids": ["fan.kasa"],
                        "title": "Missing entity",
                        "description": "Cannot find this entity",
                        "suggested_actions": ["Update your dashboard"],
                        "chat_needed": False,
                        "initial_chat_message": "",
                    }
                ]
            )
        )

        notifier = ex._notifier
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["card_type"] == "ha_config_issue"

    def test_fuzzy_replacement_sends_advisory_card(self, tmp_path):
        """Fuzzy (not exact_name) replacement → advisory card, not dashboard_entity."""
        import asyncio

        from utils.ha.lovelace_utils import EntityReplacement

        db_path = self._make_db(tmp_path)
        ex = self._make_executor(db_path)
        ex.set_lovelace_suspicious(["fan.kasa"])
        ex.set_lovelace_replacements(
            {
                "fan.kasa": [
                    EntityReplacement(
                        entity_id="switch.maybe",
                        reason="fuzzy match",
                        confidence="fuzzy",
                    )
                ]
            }
        )

        asyncio.run(
            ex._finish_lovelace_investigation(
                findings=[
                    {
                        "entity_ids": ["fan.kasa"],
                        "title": "Missing entity",
                        "description": "Cannot find",
                        "suggested_actions": [],
                        "chat_needed": False,
                        "initial_chat_message": "",
                        "replacement_entity_id": "switch.maybe",
                    }
                ]
            )
        )

        notifier = ex._notifier
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        # Fuzzy → advisory, not dashboard_entity
        assert payload["card_type"] == "ha_config_issue"

    def test_unknown_replacement_entity_id_sends_advisory(self, tmp_path):
        """replacement_entity_id not in pre-fetched replacements → advisory."""
        import asyncio

        from utils.ha.lovelace_utils import EntityReplacement

        db_path = self._make_db(tmp_path)
        ex = self._make_executor(db_path)
        ex.set_lovelace_suspicious(["fan.kasa"])
        ex.set_lovelace_replacements(
            {
                "fan.kasa": [
                    EntityReplacement(
                        entity_id="switch.other",
                        reason="exact match",
                        confidence="exact_name",
                    )
                ]
            }
        )

        asyncio.run(
            ex._finish_lovelace_investigation(
                findings=[
                    {
                        "entity_ids": ["fan.kasa"],
                        "title": "Missing entity",
                        "description": "Cannot find",
                        "suggested_actions": [],
                        "chat_needed": False,
                        "initial_chat_message": "",
                        # Model returned a different entity_id — not in our exact list
                        "replacement_entity_id": "switch.hallucinated",
                    }
                ]
            )
        )

        notifier = ex._notifier
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["card_type"] == "ha_config_issue"


class TestRunbookUsageTracking:
    """Tests for record_runbook_usage, _get_strategy_success_rates, and auto-validate."""

    def _make_db(self, tmp_path):
        import sqlite3

        db_path = str(tmp_path / "test.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE agent_strategies ("
                "id TEXT PRIMARY KEY, title TEXT, trigger_pattern TEXT, "
                "approach TEXT, runbook_state TEXT DEFAULT 'candidate', "
                "created_at TEXT, signature TEXT)"
            )
            conn.execute(
                "CREATE TABLE runbook_usage ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "strategy_id TEXT NOT NULL, episode_id TEXT, "
                "signature TEXT, outcome TEXT NOT NULL, "
                "verified_at TEXT, verification TEXT, "
                "incident_key VARCHAR, "
                "created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')))"
            )
            conn.execute(
                "CREATE TABLE session_outcomes ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "episode_id TEXT, session_type TEXT, subject_key TEXT, "
                "created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')))"
            )
            conn.commit()
        return db_path

    def _make_executor(self, tmp_path):
        import sqlite3

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db_path = self._make_db(tmp_path)
        store = FakeKnowledgeStore()
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}, command_results={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
            knowledge_store=store,
            db_path=db_path,
        )
        return executor, store, db_path

    def _insert_strategy(self, db_path, sid, state="candidate"):
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_strategies (id, title, trigger_pattern, approach, runbook_state, created_at)"
                " VALUES (?, 'T', 'trig', 'approach', ?, datetime('now'))",
                (sid, state),
            )
            conn.commit()

    def test_record_runbook_usage_writes_rows(self, tmp_path):
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "s1")
        # No declared_runbook_id → falls back to all seen ids; outcome='pending'.
        executor.record_runbook_usage({"s1"}, "success", "ep1", "update:core:x")
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT strategy_id, outcome, episode_id, signature"
                " FROM runbook_usage WHERE strategy_id='s1'"
            ).fetchone()
        assert row == ("s1", "pending", "ep1", "update:core:x")

    def test_record_runbook_usage_declared_id_only(self, tmp_path):
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "s1")
        self._insert_strategy(db_path, "s2")
        # Declared s1 — only s1 should be written.
        executor.record_runbook_usage(
            {"s1", "s2"}, "success", "ep1", "repair:x:y", declared_runbook_id="s1"
        )
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT strategy_id FROM runbook_usage ORDER BY strategy_id"
            ).fetchall()
        assert rows == [("s1",)]

    def test_record_runbook_usage_none_declaration_writes_nothing(self, tmp_path):
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "s1")
        # Explicitly declaring "none" writes nothing.
        executor.record_runbook_usage(
            {"s1"}, "success", "ep1", "repair:x:y", declared_runbook_id="none"
        )
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM runbook_usage").fetchone()[0]
        assert count == 0

    def _usage_ids(self, db_path):
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            return [
                r[0]
                for r in conn.execute(
                    "SELECT strategy_id FROM runbook_usage ORDER BY strategy_id"
                ).fetchall()
            ]

    def _add_signatures(self, db_path, sigs):
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            existing = {
                row[1] for row in conn.execute("PRAGMA table_info(agent_strategies)")
            }
            if "signature" not in existing:
                conn.execute("ALTER TABLE agent_strategies ADD COLUMN signature TEXT")
            for sid, sig in sigs.items():
                conn.execute(
                    "UPDATE agent_strategies SET signature = ? WHERE id = ?", (sig, sid)
                )
            conn.commit()

    def test_declared_bare_seed_name_gets_seed_prefix(self, tmp_path):
        """runbook_followed='seed_x.md' resolves to the seen id 'seed:seed_x.md'."""
        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "seed:seed_x.md", state="seed")
        executor.record_runbook_usage(
            {"seed:seed_x.md"},
            "success",
            "ep1",
            "notification:http_login",
            declared_runbook_id="seed_x.md",
        )
        assert self._usage_ids(db_path) == ["seed:seed_x.md"]

    def test_declared_id_not_seen_but_in_db(self, tmp_path):
        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "seed:seed_y.md", state="seed")
        executor.record_runbook_usage(
            set(), "success", "ep1", "sig:a", declared_runbook_id="seed_y.md"
        )
        assert self._usage_ids(db_path) == ["seed:seed_y.md"]

    def test_declared_unknown_falls_back_to_signature_match(self, tmp_path):
        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "seed:wild.md", state="seed")
        self._insert_strategy(db_path, "seed:exact.md", state="seed")
        self._insert_strategy(db_path, "seed:other.md", state="seed")
        self._add_signatures(
            db_path,
            {
                "seed:wild.md": "notification:*",
                "seed:exact.md": "notification:http_login",
                "seed:other.md": "update:core:*",
            },
        )
        executor.record_runbook_usage(
            {"seed:wild.md", "seed:exact.md", "seed:other.md"},
            "success",
            "ep1",
            "notification:http_login",
            declared_runbook_id="made_up_runbook.md",
        )
        assert self._usage_ids(db_path) == ["seed:exact.md"]

    def test_declared_unknown_without_match_writes_nothing(self, tmp_path):
        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "seed:other.md", state="seed")
        self._add_signatures(db_path, {"seed:other.md": "update:core:*"})
        executor.record_runbook_usage(
            {"seed:other.md"},
            "success",
            "ep1",
            "notification:http_login",
            declared_runbook_id="made_up_runbook.md",
        )
        assert self._usage_ids(db_path) == []

    def test_declared_unknown_with_no_seen_ids_writes_nothing(self, tmp_path):
        executor, _, db_path = self._make_executor(tmp_path)
        executor.record_runbook_usage(
            set(), "success", "ep1", "sig:a", declared_runbook_id="seed:ghost.md"
        )
        assert self._usage_ids(db_path) == []

    def test_record_runbook_usage_no_rows_on_empty_ids(self, tmp_path):
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        executor.record_runbook_usage(set(), "success", "ep1", "sig")
        with sqlite3.connect(db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM runbook_usage").fetchone()[0]
        assert count == 0

    def test_get_strategy_success_rates_empty(self, tmp_path):
        executor, _, _ = self._make_executor(tmp_path)
        rates = executor._get_strategy_success_rates(["nonexistent"])
        assert rates == {}

    def test_get_strategy_success_rates_with_data(self, tmp_path):
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "s1")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO runbook_usage (strategy_id, episode_id, outcome)"
                " VALUES ('s1', 'e1', 'success'), ('s1', 'e2', 'success'),"
                " ('s1', 'e3', 'failed')"
            )
            conn.commit()
        rates = executor._get_strategy_success_rates(["s1"])
        assert abs(rates["s1"] - 2 / 3) < 0.01

    def test_auto_validate_promotes_candidate_after_threshold(self, tmp_path):
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "s1")
        # Auto-validate counts distinct incident_key (deduped by sig+subject+day).
        with sqlite3.connect(db_path) as conn:
            for ep in ("ep1", "ep2", "ep3"):
                conn.execute(
                    "INSERT INTO runbook_usage"
                    " (strategy_id, episode_id, outcome, verification, incident_key)"
                    " VALUES ('s1', ?, 'pending', 'success', ?)",
                    (ep, f"repair:x:y|sensor1|2024-01-0{ep[-1]}"),
                )
            conn.commit()
        # Trigger auto-validate by calling _auto_validate_if_eligible directly.
        with sqlite3.connect(db_path) as conn:
            executor._auto_validate_if_eligible(
                conn, "s1", min_successes=3  # type: ignore[arg-type]
            )
            conn.commit()
            state = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id='s1'"
            ).fetchone()[0]
        assert state == "validated"

    def test_auto_validate_does_not_promote_with_mixed_outcomes(self, tmp_path):
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "s1")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO runbook_usage"
                " (strategy_id, episode_id, outcome, verification, incident_key)"
                " VALUES ('s1', 'ep0', 'pending', 'failure', 'repair:x:y|s|2024-01-01')"
            )
            for ep in ("ep1", "ep2", "ep3"):
                conn.execute(
                    "INSERT INTO runbook_usage"
                    " (strategy_id, episode_id, outcome, verification, incident_key)"
                    " VALUES ('s1', ?, 'pending', 'success', ?)",
                    (ep, f"repair:x:y|sensor1|2024-01-0{ep[-1]}"),
                )
            conn.commit()
        with sqlite3.connect(db_path) as conn:
            executor._auto_validate_if_eligible(conn, "s1", min_successes=3)  # type: ignore[arg-type]
            conn.commit()
            state = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id='s1'"
            ).fetchone()[0]
        assert state == "candidate"

    def test_auto_validate_skips_seed_runbooks(self, tmp_path):
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "s1", state="seed")
        with sqlite3.connect(db_path) as conn:
            for ep in ("ep1", "ep2", "ep3"):
                conn.execute(
                    "INSERT INTO runbook_usage"
                    " (strategy_id, episode_id, outcome, verification, incident_key)"
                    " VALUES ('s1', ?, 'pending', 'success', ?)",
                    (ep, f"repair:x:y|sensor1|2024-01-0{ep[-1]}"),
                )
            conn.commit()
        with sqlite3.connect(db_path) as conn:
            executor._auto_validate_if_eligible(conn, "s1", min_successes=3)  # type: ignore[arg-type]
            conn.commit()
            state = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id='s1'"
            ).fetchone()[0]
        assert state == "seed"  # not promoted; auto-validate is candidate-only

    def test_auto_validate_family_pattern_counts_across_siblings(self, tmp_path):
        """A family-pattern runbook (sig ends with ':*') uses LIKE-based counting
        so sibling-signature sessions contribute to the validation threshold."""
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_strategies"
                " (id, title, trigger_pattern, approach, runbook_state, created_at, signature)"
                " VALUES ('sfam', 'T', 'trig', 'approach', 'candidate',"
                " datetime('now'), 'update:addon:*')",
            )
            # Three successes spread across different sibling signatures
            for ep, sig in (
                ("ep1", "update:addon:matter_server"),
                ("ep2", "update:addon:mosquitto"),
                ("ep3", "update:addon:tasmota"),
            ):
                conn.execute(
                    "INSERT INTO runbook_usage (strategy_id, episode_id, outcome,"
                    " verification, signature, incident_key)"
                    " VALUES ('sfam', ?, 'pending', 'success', ?, ?)",
                    (ep, sig, f"{sig}|addon1|2024-01-0{ep[-1]}"),
                )
            conn.commit()

        with sqlite3.connect(db_path) as conn:
            executor._auto_validate_if_eligible(conn, "sfam", min_successes=3)
            conn.commit()
            state = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id='sfam'"
            ).fetchone()[0]
        assert state == "validated"

    def test_auto_validate_standalone_syncs_chroma_when_store_provided(
        self, tmp_path, monkeypatch
    ):
        """_auto_validate_if_eligible_standalone syncs Chroma when knowledge_store is passed."""
        import sqlite3
        import sys
        from unittest.mock import MagicMock

        monkeypatch.setitem(sys.modules, "structlog", MagicMock())

        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db.sqlite")
        monkeypatch.setattr(adv, "DB_PATH", db_path)
        adv.init_local_database()

        from agents.ha_agent_advanced import _auto_validate_if_eligible_standalone

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_strategies"
                " (id, title, trigger_pattern, approach, runbook_state, created_at)"
                " VALUES ('s-chroma', 'T', 'pat', 'approach text', 'candidate', datetime('now'))"
            )
            for ep in ("e1", "e2", "e3"):
                conn.execute(
                    "INSERT INTO runbook_usage"
                    " (strategy_id, episode_id, outcome, verification, incident_key)"
                    " VALUES ('s-chroma', ?, 'success', 'success', ?)",
                    (ep, f"repair:x:y|sensor1|2024-01-0{ep[-1]}"),
                )
            conn.commit()

        store = MagicMock()
        with sqlite3.connect(db_path) as conn:
            _auto_validate_if_eligible_standalone(conn, "s-chroma", 3, store)

        store.upsert.assert_called_once()
        call_args = store.upsert.call_args
        collection = call_args[0][0] if call_args[0] else call_args[1].get("collection")
        assert collection == "strategies"

    def test_auto_validate_standalone_no_sync_without_store(
        self, tmp_path, monkeypatch
    ):
        """Without knowledge_store, validation still happens but no Chroma call."""
        import sqlite3
        import sys
        from unittest.mock import MagicMock

        monkeypatch.setitem(sys.modules, "structlog", MagicMock())

        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "db2.sqlite")
        monkeypatch.setattr(adv, "DB_PATH", db_path)
        adv.init_local_database()

        from agents.ha_agent_advanced import _auto_validate_if_eligible_standalone

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_strategies"
                " (id, title, trigger_pattern, approach, runbook_state, created_at)"
                " VALUES ('s-ns', 'T', 'pat', 'approach text', 'candidate', datetime('now'))"
            )
            for ep in ("e1", "e2", "e3"):
                conn.execute(
                    "INSERT INTO runbook_usage"
                    " (strategy_id, episode_id, outcome, verification, incident_key)"
                    " VALUES ('s-ns', ?, 'success', 'success', ?)",
                    (ep, f"repair:x:y|sensor1|2024-01-0{ep[-1]}"),
                )
            conn.commit()

        with sqlite3.connect(db_path) as conn:
            _auto_validate_if_eligible_standalone(conn, "s-ns", 3)
            state = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id='s-ns'"
            ).fetchone()[0]
        assert state == "validated"

    def test_incident_dedup_same_day_counts_once(self, tmp_path):
        """Three rows with the same incident_key count as one incident — not three."""
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "s1")
        with sqlite3.connect(db_path) as conn:
            for ep in ("ep1", "ep2", "ep3"):
                conn.execute(
                    "INSERT INTO runbook_usage"
                    " (strategy_id, episode_id, outcome, verification, incident_key)"
                    " VALUES ('s1', ?, 'pending', 'success', 'repair:sensor:x|sensor1|2024-01-01')",
                    (ep,),
                )
            conn.commit()
        with sqlite3.connect(db_path) as conn:
            executor._auto_validate_if_eligible(conn, "s1", min_successes=3)  # type: ignore[arg-type]
            conn.commit()
            state = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id='s1'"
            ).fetchone()[0]
        assert state == "candidate"  # only 1 distinct incident — not enough

    def test_incident_dedup_different_days_counts_separately(self, tmp_path):
        """Rows with the same sig+subject but different days count as separate incidents."""
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "s1")
        with sqlite3.connect(db_path) as conn:
            for i, day in enumerate(("2024-01-01", "2024-01-02", "2024-01-03"), 1):
                conn.execute(
                    "INSERT INTO runbook_usage"
                    " (strategy_id, episode_id, outcome, verification, incident_key)"
                    " VALUES ('s1', ?, 'pending', 'success', ?)",
                    (f"ep{i}", f"repair:sensor:x|sensor1|{day}"),
                )
            conn.commit()
        with sqlite3.connect(db_path) as conn:
            executor._auto_validate_if_eligible(conn, "s1", min_successes=3)  # type: ignore[arg-type]
            conn.commit()
            state = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id='s1'"
            ).fetchone()[0]
        assert state == "validated"  # 3 distinct incidents on different days

    def test_incident_dedup_null_incident_key_excluded(self, tmp_path):
        """Rows with NULL incident_key (chat sessions) are excluded from counts."""
        import sqlite3

        executor, _, db_path = self._make_executor(tmp_path)
        self._insert_strategy(db_path, "s1")
        with sqlite3.connect(db_path) as conn:
            for ep in ("ep1", "ep2", "ep3"):
                conn.execute(
                    "INSERT INTO runbook_usage"
                    " (strategy_id, episode_id, outcome, verification, incident_key)"
                    " VALUES ('s1', ?, 'pending', 'success', NULL)",
                    (ep,),
                )
            conn.commit()
        with sqlite3.connect(db_path) as conn:
            executor._auto_validate_if_eligible(conn, "s1", min_successes=3)  # type: ignore[arg-type]
            conn.commit()
            state = conn.execute(
                "SELECT runbook_state FROM agent_strategies WHERE id='s1'"
            ).fetchone()[0]
        assert state == "candidate"  # NULL incident_keys excluded → 0 counted

    def test_injected_strategy_ids_reset_on_reset(self, tmp_path):
        executor, _, _ = self._make_executor(tmp_path)
        executor._injected_strategy_ids.add("s1")
        executor.reset()
        assert executor._injected_strategy_ids == set()

    def test_query_knowledge_collects_strategy_ids(self, tmp_path):
        executor, store, _ = self._make_executor(tmp_path)
        store.upsert(
            "strategies",
            ids=["sid-abc"],
            documents=["runbook about disk space"],
            metadatas=[
                {
                    "source": "agent_learned",
                    "runbook_type": "candidate",
                    "strategy_id": "sid-abc",
                }
            ],
        )
        asyncio.run(executor._query_knowledge("disk space"))
        assert "sid-abc" in executor._injected_strategy_ids

    def test_capture_declared_runbook_stores_value(self, tmp_path):
        executor, _, _ = self._make_executor(tmp_path)
        executor._capture_declared_runbook({"runbook_followed": "rb_abc123"})
        assert executor._declared_runbook_id == "rb_abc123"

    def test_capture_declared_runbook_none_literal(self, tmp_path):
        executor, _, _ = self._make_executor(tmp_path)
        executor._capture_declared_runbook({"runbook_followed": "none"})
        assert executor._declared_runbook_id == "none"

    def test_capture_declared_runbook_missing_key(self, tmp_path):
        executor, _, _ = self._make_executor(tmp_path)
        executor._capture_declared_runbook({})
        assert executor._declared_runbook_id is None

    def test_capture_declared_runbook_reset_clears(self, tmp_path):
        executor, _, _ = self._make_executor(tmp_path)
        executor._capture_declared_runbook({"runbook_followed": "rb_abc123"})
        executor.reset()
        assert executor._declared_runbook_id is None

    def _make_adv_db(self, tmp_path):
        """Create a minimal DB matching ha_agent_advanced schema for verifier tests."""
        import sqlite3

        db_path = str(tmp_path / "adv_test.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE runbook_usage ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "strategy_id TEXT NOT NULL, episode_id TEXT, "
                "signature TEXT, outcome TEXT NOT NULL, "
                "verified_at TEXT, verification TEXT, "
                "created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')))"
            )
            conn.execute(
                "CREATE TABLE agent_strategies ("
                "id TEXT PRIMARY KEY, title TEXT, trigger_pattern TEXT,"
                " approach TEXT, runbook_state TEXT, kb_id TEXT)"
            )
            conn.execute(
                "CREATE TABLE session_outcomes ("
                "episode_id TEXT PRIMARY KEY, signature TEXT, session_type TEXT,"
                " subject_key TEXT, conclusion_json TEXT, distill_payload_json TEXT,"
                " created_at TEXT, verification TEXT, verified_at TEXT,"
                " verified_by TEXT, correction TEXT, distilled_at TEXT, card_id TEXT,"
                " conclusion_key TEXT)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_session_outcomes_subject_key"
                " ON session_outcomes(subject_key)"
            )
            conn.commit()
        return db_path

    def test_write_session_outcome(self, tmp_path):
        import sqlite3

        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.write_session_outcome(
                "ep1",
                "repair:hacs:restart_required",
                "repair_issue",
                "hacs/restart_required_123/v1.0",
                '{"summary": "restart needed"}',
                '{"steps": []}',
                "nid_abc",
            )
            with sqlite3.connect(db_path) as conn:
                row = conn.execute(
                    "SELECT signature, session_type, subject_key, verification, card_id"
                    " FROM session_outcomes WHERE episode_id='ep1'"
                ).fetchone()
            assert row[0] == "repair:hacs:restart_required"
            assert row[1] == "repair_issue"
            assert row[2] == "hacs/restart_required_123/v1.0"
            assert row[3] == "pending"
            assert row[4] == "nid_abc"
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_resolve_session_outcome_updates_runbook_usage(self, tmp_path):
        import sqlite3
        import time

        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "INSERT INTO session_outcomes"
                    " (episode_id, signature, session_type, subject_key, created_at, verification)"
                    " VALUES ('ep1', 'repair:hacs:restart_required', 'repair_issue',"
                    "  'hacs/restart_required_123/v1.0', ?, 'pending')",
                    (now_iso,),
                )
                conn.execute(
                    "INSERT INTO runbook_usage (strategy_id, episode_id, signature, outcome, created_at)"
                    " VALUES ('s1', 'ep1', 'repair:hacs:restart_required', 'pending', ?)",
                    (now_iso,),
                )
                conn.commit()
            adv.resolve_session_outcome(
                "hacs/restart_required_123/v1.0", "success", "system"
            )
            with sqlite3.connect(db_path) as conn:
                so_row = conn.execute(
                    "SELECT verification, verified_by FROM session_outcomes WHERE episode_id='ep1'"
                ).fetchone()
                ru_row = conn.execute(
                    "SELECT verification, outcome FROM runbook_usage WHERE episode_id='ep1'"
                ).fetchone()
            assert so_row[0] == "success"
            assert so_row[1] == "system"
            assert ru_row == ("success", "success")
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_resolve_session_outcome_no_op_when_already_resolved(self, tmp_path):
        import sqlite3
        import time

        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "INSERT INTO session_outcomes"
                    " (episode_id, subject_key, created_at, verification)"
                    " VALUES ('ep2', 'some_key', ?, 'success')",
                    (now_iso,),
                )
                conn.commit()
            # Second resolve should not change the already-resolved row.
            adv.resolve_session_outcome("some_key", "failure", "system")
            with sqlite3.connect(db_path) as conn:
                row = conn.execute(
                    "SELECT verification FROM session_outcomes WHERE episode_id='ep2'"
                ).fetchone()
            assert row[0] == "success"  # unchanged
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_sweep_stale_pending_usage(self, tmp_path):
        import sqlite3
        import time

        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            stale_iso = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 50 * 3600)
            )
            fresh_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "INSERT INTO runbook_usage (strategy_id, episode_id, signature, outcome, created_at)"
                    " VALUES ('s1', 'ep_stale', 'sig', 'pending', ?)",
                    (stale_iso,),
                )
                conn.execute(
                    "INSERT INTO runbook_usage (strategy_id, episode_id, signature, outcome, created_at)"
                    " VALUES ('s1', 'ep_fresh', 'sig', 'pending', ?)",
                    (fresh_iso,),
                )
                conn.execute(
                    "INSERT INTO session_outcomes"
                    " (episode_id, subject_key, created_at, verification, distill_payload_json)"
                    " VALUES ('so_stale', 'k', ?, 'pending', 'payload')",
                    (stale_iso,),
                )
                conn.execute(
                    "INSERT INTO session_outcomes"
                    " (episode_id, subject_key, created_at, verification, distill_payload_json)"
                    " VALUES ('so_fresh', 'k2', ?, 'pending', 'payload')",
                    (fresh_iso,),
                )
                conn.commit()
            adv.sweep_stale_pending_usage()
            with sqlite3.connect(db_path) as conn:
                stale_v = conn.execute(
                    "SELECT verification FROM runbook_usage WHERE episode_id='ep_stale'"
                ).fetchone()[0]
                fresh_v = conn.execute(
                    "SELECT verification FROM runbook_usage WHERE episode_id='ep_fresh'"
                ).fetchone()[0]
                so_stale = conn.execute(
                    "SELECT verification, distill_payload_json FROM session_outcomes"
                    " WHERE episode_id='so_stale'"
                ).fetchone()
                so_fresh = conn.execute(
                    "SELECT verification FROM session_outcomes WHERE episode_id='so_fresh'"
                ).fetchone()
            assert stale_v == "unverified"
            assert fresh_v is None  # still pending
            assert so_stale[0] == "unverified"
            assert so_stale[1] is None  # payload dropped
            assert so_fresh[0] == "pending"  # fresh row untouched
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def _seed_stale_session(self, db_path, episode_id, *, hours_ago=50.0, card_id=None):
        import sqlite3
        import time

        created = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours_ago * 3600)
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, subject_key, created_at, verification,"
                "  distill_payload_json, card_id)"
                " VALUES (?, 'k', ?, 'pending', 'payload', ?)",
                (episode_id, created, card_id),
            )
            conn.execute(
                "INSERT INTO runbook_usage"
                " (strategy_id, episode_id, signature, outcome, created_at)"
                " VALUES ('s1', ?, 'sig', 'pending', ?)",
                (episode_id, created),
            )
            conn.commit()

    @staticmethod
    def _write_card(watch_dir, nid, episode_id="", suffix=None):
        import json

        watch_dir.mkdir(parents=True, exist_ok=True)
        (watch_dir / f"{nid}.json").write_text(
            json.dumps({"notification_id": nid, "payload": {"episode_id": episode_id}})
        )
        if suffix:
            (watch_dir / f"{nid}{suffix}").touch()

    def _session_row(self, db_path, episode_id):
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            so = conn.execute(
                "SELECT verification, distill_payload_json FROM session_outcomes"
                " WHERE episode_id = ?",
                (episode_id,),
            ).fetchone()
            ru = conn.execute(
                "SELECT verification, outcome FROM runbook_usage WHERE episode_id = ?",
                (episode_id,),
            ).fetchone()
        return so, ru

    def test_sweep_holds_session_with_open_card_by_card_id(self, tmp_path):
        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        watch = tmp_path / "hitl"
        self._write_card(watch, "nid_open")
        self._seed_stale_session(db_path, "ep_open", card_id="nid_open")
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.sweep_stale_pending_usage(str(watch))
            so, ru = self._session_row(db_path, "ep_open")
            assert so == ("pending", "payload")
            assert ru == (None, "pending")
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_sweep_holds_session_with_open_card_by_payload_episode(self, tmp_path):
        """Rows written before V41 have no card_id; the card payload's episode_id holds them."""
        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        watch = tmp_path / "hitl"
        self._write_card(watch, "nid_x", episode_id="ep_legacy")
        self._seed_stale_session(db_path, "ep_legacy", card_id=None)
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.sweep_stale_pending_usage(str(watch))
            so, _ = self._session_row(db_path, "ep_legacy")
            assert so == ("pending", "payload")
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_sweep_clears_session_whose_card_was_resolved(self, tmp_path):
        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        watch = tmp_path / "hitl"
        self._write_card(watch, "nid_done", suffix=".approved")
        self._seed_stale_session(db_path, "ep_done", card_id="nid_done")
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.sweep_stale_pending_usage(str(watch))
            so, ru = self._session_row(db_path, "ep_done")
            assert so == ("unverified", None)
            assert ru == ("unverified", "unverified")
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_sweep_clears_open_card_session_past_hard_cap(self, tmp_path):
        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        watch = tmp_path / "hitl"
        self._write_card(watch, "nid_old")
        self._seed_stale_session(
            db_path, "ep_old", hours_ago=15 * 24, card_id="nid_old"
        )
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.sweep_stale_pending_usage(str(watch))
            so, _ = self._session_row(db_path, "ep_old")
            assert so == ("unverified", None)
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_sweep_holds_sibling_rows_when_newer_episode_has_open_card(self, tmp_path):
        """Fix 3b: if any sibling row (same subject_key) has an open card, hold all rows."""
        import sqlite3
        import time

        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        watch = tmp_path / "hitl"
        watch.mkdir(parents=True, exist_ok=True)

        stale_iso = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 50 * 3600)
        )
        # Old episode (no open card) — would normally be swept.
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, subject_key, created_at, verification,"
                "  distill_payload_json, card_id)"
                " VALUES ('ep_old', 'subj:update.mosquitto', ?, 'pending', 'payload', NULL)",
                (stale_iso,),
            )
            conn.commit()

        # Newer episode for the same subject_key has an open card.
        newer_iso = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 30 * 3600)
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, subject_key, created_at, verification,"
                "  distill_payload_json, card_id)"
                " VALUES ('ep_new', 'subj:update.mosquitto', ?, 'pending', 'payload', 'nid_new')",
                (newer_iso,),
            )
            conn.commit()
        # Write the open card file.
        import json

        (watch / "nid_new.json").write_text(
            json.dumps({"notification_id": "nid_new", "payload": {}})
        )

        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.sweep_stale_pending_usage(str(watch))
            with sqlite3.connect(db_path) as conn:
                old_row = conn.execute(
                    "SELECT verification, distill_payload_json FROM session_outcomes"
                    " WHERE episode_id='ep_old'"
                ).fetchone()
            # Old row must NOT be swept — its sibling has an open card.
            assert old_row[0] == "pending"
            assert old_row[1] == "payload"
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_sweep_defaults_watch_dir_to_config(self, tmp_path, monkeypatch):
        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        watch = tmp_path / "cfg_hitl"
        self._write_card(watch, "nid_cfg")
        self._seed_stale_session(db_path, "ep_cfg", card_id="nid_cfg")
        monkeypatch.setattr(adv._config, "NOTIFY_WATCH_DIR", str(watch))
        monkeypatch.setattr(adv, "DB_PATH", db_path)
        adv.sweep_stale_pending_usage()
        so, _ = self._session_row(db_path, "ep_cfg")
        assert so == ("pending", "payload")

    def test_open_card_refs(self, tmp_path):
        import agents.ha_agent_advanced as adv

        watch = tmp_path / "hitl"
        self._write_card(watch, "open1", episode_id="ep1")
        self._write_card(watch, "deferred1", episode_id="ep2", suffix=".deferred")
        self._write_card(watch, "rejected1", episode_id="ep3", suffix=".rejected")
        self._write_card(watch, "resolved1", suffix=".resolved")
        self._write_card(watch, "no_ep")
        (watch / "corrupt.json").write_text("{not json")
        nids, eps = adv.open_card_refs(str(watch))
        assert nids == {"open1", "deferred1", "no_ep"}
        assert eps == {"ep1", "ep2"}

    def test_open_card_refs_missing_dir(self, tmp_path):
        import agents.ha_agent_advanced as adv

        assert adv.open_card_refs(str(tmp_path / "nope")) == (set(), set())
        assert adv.open_card_refs("") == (set(), set())

    def test_get_pending_distillation_recoveries_skips_distilled(self, tmp_path):
        import sqlite3
        import time

        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, subject_key, created_at, verification,"
                "  verified_at, distill_payload_json, distilled_at)"
                " VALUES ('done_ep', 'k', ?, 'success', ?, 'payload', ?)",
                (now, now, now),
            )
            conn.commit()
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            assert adv.get_pending_distillation_recoveries() == []
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_get_pending_distillation_recoveries_returns_verified_with_payload(
        self, tmp_path
    ):
        """get_pending_distillation_recoveries returns verified sessions with payloads."""
        import sqlite3
        import time

        import agents.ha_agent_advanced as adv

        db_path = self._make_adv_db(tmp_path)
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            with sqlite3.connect(db_path) as conn:
                # Verified success with payload → should be returned
                conn.execute(
                    "INSERT INTO session_outcomes"
                    " (episode_id, subject_key, created_at, verification,"
                    "  verified_at, distill_payload_json)"
                    " VALUES ('verified_ep', 'k', ?, 'success', ?, 'payload')",
                    (now, now),
                )
                # Verified but no payload (already distilled) → should NOT be returned
                conn.execute(
                    "INSERT INTO session_outcomes"
                    " (episode_id, subject_key, created_at, verification, verified_at)"
                    " VALUES ('verified_no_payload', 'k2', ?, 'success', ?)",
                    (now, now),
                )
                # Pending (not yet verified) with payload → should NOT be returned
                conn.execute(
                    "INSERT INTO session_outcomes"
                    " (episode_id, subject_key, created_at, verification, distill_payload_json)"
                    " VALUES ('pending_ep', 'k3', ?, 'pending', 'payload')",
                    (now,),
                )
                conn.commit()
            result = adv.get_pending_distillation_recoveries()
            assert result == [("verified_ep", "success")]
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]


class TestRunbookAuthorityScores:
    """Tests for updated authority scores in knowledge_store._authority_score."""

    def test_validated_runbook_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("strategies", {"runbook_type": "validated"}) == 0.75

    def test_seed_runbook_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("strategies", {"source": "seed_prompt"}) == 0.85

    def test_candidate_runbook_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("strategies", {"runbook_type": "candidate"}) == 0.50

    def test_pueo_kb_runbook_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert _authority_score("strategies", {"source": "pueo_kb"}) == 0.70

    def test_pueo_kb_validated_runbook_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert (
            _authority_score(
                "strategies", {"source": "pueo_kb", "kb_state": "validated"}
            )
            == 0.70
        )

    def test_pueo_kb_candidate_runbook_score(self):
        from utils.knowledge.knowledge_store import _authority_score

        assert (
            _authority_score(
                "strategies", {"source": "pueo_kb", "kb_state": "candidate"}
            )
            == 0.45
        )

    def test_validated_label_in_output(self, tmp_path):
        import sqlite3

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db_path = str(tmp_path / "test.db")
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE agent_memory "
                "(key TEXT, content TEXT, source TEXT, ts REAL)"
            )
            conn.commit()
        store = FakeKnowledgeStore()
        store.upsert(
            "strategies",
            ids=["val-1"],
            documents=["validated runbook for disk space"],
            metadatas=[
                {
                    "source": "agent_learned",
                    "runbook_type": "validated",
                    "strategy_id": "val-1",
                }
            ],
        )
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}, command_results={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
            knowledge_store=store,
            db_path=db_path,
        )
        result = asyncio.run(executor._query_knowledge("disk space"))
        assert result.success is True
        assert "[VALIDATED RUNBOOK]" in result.output

    def test_authority_label_method_validated(self):
        from utils.agent.tool_executor import ToolExecutor

        assert (
            ToolExecutor._knowledge_authority_label(
                "strategies", {"runbook_type": "validated"}
            )
            == "[VALIDATED RUNBOOK]"
        )


class TestResolveSessionOutcomeByEpisodeId:
    """resolve_session_outcome_by_episode_id resolves by episode_id, not subject_key."""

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

    def _make_db(self, tmp_path) -> str:
        import sqlite3

        db_path = str(tmp_path / "db.sqlite")
        with sqlite3.connect(db_path) as conn:
            conn.execute(self.SESSION_OUTCOMES_DDL)
            conn.execute(self.RUNBOOK_USAGE_DDL)
            conn.commit()
        return db_path

    def test_resolves_pending_row_to_success(self, tmp_path):
        import sqlite3
        import time
        import agents.ha_agent_advanced as adv

        db_path = self._make_db(tmp_path)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, subject_key, created_at, verification)"
                " VALUES ('ep-a', 'subj/1', ?, 'pending')",
                (now,),
            )
            conn.execute(
                "INSERT INTO runbook_usage (strategy_id, episode_id, signature, outcome)"
                " VALUES ('s1', 'ep-a', 'sig', 'pending')"
            )
            conn.commit()

        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.resolve_session_outcome_by_episode_id("ep-a", "success", "user")
            with sqlite3.connect(db_path) as conn:
                row = conn.execute(
                    "SELECT verification, verified_by FROM session_outcomes"
                    " WHERE episode_id='ep-a'"
                ).fetchone()
                ru = conn.execute(
                    "SELECT verification, outcome FROM runbook_usage"
                    " WHERE episode_id='ep-a'"
                ).fetchone()
            assert row[0] == "success"
            assert row[1] == "user"
            assert ru == ("success", "success")
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_stores_correction_on_failure(self, tmp_path):
        import sqlite3
        import time
        import agents.ha_agent_advanced as adv

        db_path = self._make_db(tmp_path)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, subject_key, created_at, verification)"
                " VALUES ('ep-b', 'subj/2', ?, 'pending')",
                (now,),
            )
            conn.commit()

        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.resolve_session_outcome_by_episode_id(
                "ep-b", "failure", "user", "should have restarted"
            )
            with sqlite3.connect(db_path) as conn:
                row = conn.execute(
                    "SELECT verification, correction FROM session_outcomes"
                    " WHERE episode_id='ep-b'"
                ).fetchone()
            assert row[0] == "failure"
            assert row[1] == "should have restarted"
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_no_op_when_already_resolved(self, tmp_path):
        import sqlite3
        import time
        import agents.ha_agent_advanced as adv

        db_path = self._make_db(tmp_path)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, subject_key, created_at, verification)"
                " VALUES ('ep-c', 'subj/3', ?, 'success')",
                (now,),
            )
            conn.commit()

        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.resolve_session_outcome_by_episode_id("ep-c", "failure", "user")
            with sqlite3.connect(db_path) as conn:
                row = conn.execute(
                    "SELECT verification FROM session_outcomes WHERE episode_id='ep-c'"
                ).fetchone()
            assert row[0] == "success"  # unchanged
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]

    def test_empty_episode_id_is_no_op(self, tmp_path):
        import agents.ha_agent_advanced as adv

        db_path = self._make_db(tmp_path)
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            # Should not raise
            adv.resolve_session_outcome_by_episode_id("", "success", "user")
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]


class TestToolExecutorSetEpisodeId:
    """set_episode_id propagates to card payloads via _episode_id."""

    def test_set_episode_id_stored(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        assert ex._episode_id == ""
        ex.set_episode_id("my-ep-123")
        assert ex._episode_id == "my-ep-123"

    def test_reset_clears_episode_id(self):
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
        )
        ex.set_episode_id("some-id")
        ex.reset()
        assert ex._episode_id == ""


class TestToolExecutorSetSignature:
    """set_signature propagates to _session_signature; reset() clears it; _remember stamps it."""

    def _make_executor(self, db_path: str):
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),  # type: ignore[arg-type]
            notifier=FakeNotifier(),
            db_path=db_path,
        )

    def test_set_signature_stored(self, tmp_path, monkeypatch):
        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        ex = self._make_executor(db)
        assert ex._session_signature == ""
        ex.set_signature("repair:hacs:restart_required")
        assert ex._session_signature == "repair:hacs:restart_required"

    def test_reset_clears_session_signature(self, tmp_path, monkeypatch):
        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        ex = self._make_executor(db)
        ex.set_signature("repair:*:restart_required")
        ex.reset()
        assert ex._session_signature == ""

    def test_remember_stamps_signature(self, tmp_path, monkeypatch):
        """_remember writes _session_signature to agent_memory.signature."""
        import asyncio
        import sqlite3

        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        ex = self._make_executor(db)
        ex.set_signature("host:resolution_issue:rpi_firmware_update_blocked")

        asyncio.run(ex._remember("rpi_key", "CM4 EEPROM blocked", "agent"))

        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT signature FROM agent_memory WHERE key='rpi_key'"
            ).fetchone()
        assert row is not None
        assert row[0] == "host:resolution_issue:rpi_firmware_update_blocked"

    def test_remember_null_signature_when_not_set(self, tmp_path, monkeypatch):
        """_remember stores NULL signature when no signature is set."""
        import asyncio
        import sqlite3

        import agents.ha_agent_advanced as haa

        db = str(tmp_path / "test.db")
        monkeypatch.setattr(haa, "DB_PATH", db)
        haa.init_local_database()
        ex = self._make_executor(db)

        asyncio.run(ex._remember("chat_key", "Some chat fact", "agent"))

        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT signature FROM agent_memory WHERE key='chat_key'"
            ).fetchone()
        assert row is not None
        assert row[0] is None


class TestHitlCardQueuedFlag:
    """_hitl_card_queued tracks whether an actionable HITL card was sent this session."""

    def _make_executor(self, db_path=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )

    def _make_db(self, tmp_path):
        """Create a full DB so mark_card_sent doesn't fail."""
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "test.db")
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.init_local_database()
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]
        return db_path

    def test_flag_starts_false(self, tmp_path):
        ex = self._make_executor(self._make_db(tmp_path))
        assert ex._hitl_card_queued is False

    def test_reset_clears_flag(self, tmp_path):
        ex = self._make_executor(self._make_db(tmp_path))
        ex._hitl_card_queued = True
        ex._hitl_card_id = "nid"
        ex.reset()
        assert ex._hitl_card_queued is False
        assert ex._hitl_card_id is None

    def test_finish_host_health_informational_sets_flag(self, tmp_path):
        """ADR 046: informational cards defer too — only "Pueo was right" verifies them."""
        import asyncio

        from utils.disk.host_health import HostHealthFinding

        ex = self._make_executor(self._make_db(tmp_path))
        finding = HostHealthFinding(
            key="rpi_firmware_update_blocked",
            kind="rpi_firmware_update_blocked",
            severity="INFO",
            informational=True,
        )
        ex.set_host_health_finding(finding)
        asyncio.run(
            ex._finish_host_health(
                summary="Firmware update blocked (hardware limit)",
                root_cause="CM4 EEPROM update unavailable",
                outcome="informational",
                recommended_actions=[],
            )
        )
        assert ex._hitl_card_queued is True
        # Informational cards record their nid so the sweep holds the session.
        from utils.hitl.hitl_tracker import stable_nid

        assert ex._hitl_card_id == stable_nid("host_health:rpi_firmware_update_blocked")

    def test_finish_host_health_needs_action_sets_flag(self, tmp_path):
        """Actionable host-health cards must set _hitl_card_queued."""
        import asyncio

        from utils.disk.host_health import HostHealthFinding

        ex = self._make_executor(self._make_db(tmp_path))
        finding = HostHealthFinding(
            key="swap_pressure",
            kind="swap_pressure",
            severity="HIGH",
        )
        ex.set_host_health_finding(finding)
        asyncio.run(
            ex._finish_host_health(
                summary="Swap pressure detected",
                root_cause="High memory usage",
                outcome="needs_action",
                recommended_actions=["Restart heavy apps"],
            )
        )
        assert ex._hitl_card_queued is True

    def test_finish_host_health_malformed_prediction_drops_and_sends_card(
        self, tmp_path
    ):
        """Malformed prediction is dropped (logged); card is still sent."""
        import asyncio

        from utils.disk.host_health import HostHealthFinding

        ex = self._make_executor(self._make_db(tmp_path))
        finding = HostHealthFinding(
            key="swap_pressure",
            kind="swap_pressure",
            severity="HIGH",
        )
        ex.set_host_health_finding(finding)
        result = asyncio.run(
            ex._finish_host_health(
                summary="Swap pressure",
                root_cause="High memory usage",
                outcome="monitoring",
                recommended_actions=[],
                prediction={"recovers_without_action": False, "stays_offline": False},
            )
        )
        # Card is sent even though prediction was unparseable.
        assert result.success is True
        assert ex._hitl_card_queued is True

    def test_finish_device_availability_malformed_prediction_drops_and_sends_card(
        self, tmp_path
    ):
        """Malformed device-availability prediction is dropped; card is still sent."""
        import asyncio

        from utils.ha.device_availability import OfflineFinding

        ex = self._make_executor(self._make_db(tmp_path))
        finding = OfflineFinding(
            domain="zwave_js",
            config_entry_id="abc",
            devices=[{"name": "Sensor", "device_id": "d1", "offline_since": 0.0}],
        )
        ex.set_device_availability_finding(finding)
        result = asyncio.run(
            ex._finish_device_availability(
                summary="Offline",
                root_cause="Unknown",
                outcome="monitoring",
                recommended_actions=[],
                prediction={"recovers_without_action": False, "stays_offline": False},
            )
        )
        # Card is sent even though prediction was unparseable.
        assert result.success is True
        assert ex._hitl_card_queued is True

    def test_finish_notification_requires_hitl_sets_flag(self, tmp_path, monkeypatch):
        """finish_notification_investigation with requires_hitl=True sets _hitl_card_queued."""
        import asyncio

        monkeypatch.setattr(
            "agents.ha_notification_manager.mark_notification_hitl_sent",
            lambda *a, **kw: None,
        )
        ex = self._make_executor(self._make_db(tmp_path))
        ex._pending_notification = {
            "ha_nid": "http-login",
            "title": "Login attempt",
            "message": "Unknown IP",
            "category": "security",
            "severity": "CRITICAL",
            "db_path": ":memory:",
        }
        asyncio.run(
            ex._finish_notification_investigation(
                human_explanation="Unrecognised source IP",
                recommended_action="Block IP",
                requires_hitl=True,
                severity_override=None,
                dismiss_now=False,
            )
        )
        assert ex._hitl_card_queued is True
        assert ex._hitl_card_id == "notif_http-login"

    def test_finish_notification_no_hitl_does_not_set_flag(self, tmp_path, monkeypatch):
        """finish_notification_investigation with requires_hitl=False must NOT set flag."""
        import asyncio

        monkeypatch.setattr(
            "agents.ha_notification_manager.mark_notification_hitl_sent",
            lambda *a, **kw: None,
        )
        ex = self._make_executor(self._make_db(tmp_path))
        ex._pending_notification = {
            "ha_nid": "update_installed",
            "title": "Update installed",
            "message": "Core updated",
            "category": "other",
            "severity": "LOW",
            "db_path": ":memory:",
        }
        asyncio.run(
            ex._finish_notification_investigation(
                human_explanation="Auto-installed minor update",
                recommended_action="",
                requires_hitl=False,
                severity_override=None,
                dismiss_now=False,
            )
        )
        assert ex._hitl_card_queued is False


class TestFinishDeviceAvailabilityStaleGuard:
    """_finish_device_availability: skip card when subject entities already recovered."""

    def _make_executor(self, db_path, ws_client=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db_path,
        )
        if ws_client is not None:
            ex.set_ws_client(ws_client)
        return ex

    def _make_db(self, tmp_path):
        import agents.ha_agent_advanced as adv

        db_path = str(tmp_path / "test.db")
        original = adv.DB_PATH
        adv.DB_PATH = db_path  # type: ignore[assignment]
        try:
            adv.init_local_database()
        finally:
            adv.DB_PATH = original  # type: ignore[assignment]
        return db_path

    def test_card_suppressed_when_all_entities_online(self, tmp_path):
        """Card is not sent when every subject entity is online at finish time."""
        from utils.ha.device_availability import OfflineFinding
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        fake_ws = FakeHAWebSocketClient(
            states=[
                {
                    "entity_id": "light.masthead",
                    "state": "on",
                    "last_changed": "2023-11-16T09:22:03Z",
                }
            ]
        )
        ex = self._make_executor(self._make_db(tmp_path), ws_client=fake_ws)
        finding = OfflineFinding(
            domain="wiz",
            config_entry_id="e-wiz",
            devices=[
                {
                    "name": "Masthead",
                    "device_id": "d-wiz",
                    "offline_since": 0.0,
                    "entity_ids": ["light.masthead"],
                }
            ],
        )
        ex.set_device_availability_finding(finding)
        result = asyncio.run(
            ex._finish_device_availability(
                summary="All good now",
                root_cause="Flap",
                outcome="monitoring",
                recommended_actions=[],
            )
        )
        assert result.success
        assert ex._hitl_card_queued is False

    def test_card_sent_when_entity_still_unavailable(self, tmp_path):
        """Card is sent normally when subject entity is still unavailable at finish."""
        from utils.ha.device_availability import OfflineFinding
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        fake_ws = FakeHAWebSocketClient(
            states=[
                {
                    "entity_id": "light.masthead",
                    "state": "unavailable",
                    "last_changed": "",
                }
            ]
        )
        ex = self._make_executor(self._make_db(tmp_path), ws_client=fake_ws)
        finding = OfflineFinding(
            domain="wiz",
            config_entry_id="e-wiz",
            devices=[
                {
                    "name": "Masthead",
                    "device_id": "d-wiz",
                    "offline_since": 0.0,
                    "entity_ids": ["light.masthead"],
                }
            ],
        )
        ex.set_device_availability_finding(finding)
        result = asyncio.run(
            ex._finish_device_availability(
                summary="Still offline",
                root_cause="Unknown",
                outcome="monitoring",
                recommended_actions=[],
            )
        )
        assert result.success
        assert ex._hitl_card_queued is True


class TestFinishLogInvestigation:
    """finish_log_investigation closes a recurring-log-error session (#1132)."""

    _ERR = {
        "fp": "abcd1234abcd1234",
        "logger": "homeassistant.components.noaa_tides",
        "exc_class": "COOPSAPIError",
        "count": 3,
        "window_days": 7,
        "error_block": "Error fetching NOAA Tides data\nCOOPSAPIError: No data",
    }

    def _setup(self, tmp_path):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        db = TestHitlCardQueuedFlag()._make_db(tmp_path)
        notifier = FakeNotifier()
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=notifier,
            db_path=db,
        )
        return ex, notifier, db

    def _row(self, db, key):
        import sqlite3

        with sqlite3.connect(db) as conn:
            return conn.execute(
                "SELECT last_action, next_allowed_at, send_count, card_type"
                " FROM hitl_suppression WHERE card_key = ?",
                (key,),
            ).fetchone()

    def test_no_pending_error_fails(self, tmp_path):
        from utils.agent.tool_registry import ToolCall

        ex, notifier, _ = self._setup(tmp_path)
        result = asyncio.run(
            ex.execute(
                ToolCall(
                    name="finish_log_investigation",
                    arguments={
                        "human_explanation": "x",
                        "recommended_action": "y",
                        "requires_hitl": True,
                    },
                )
            )
        )
        assert result.success is False
        assert "No pending log error" in (result.error or "")
        assert notifier.sent == []

    def test_requires_hitl_sends_advise_only_card(self, tmp_path):
        from utils.agent.tool_registry import ToolCall
        from utils.hitl.card_types import CARD_TYPE_LOG_RECURRENCE
        from utils.hitl.hitl_tracker import stable_nid

        ex, notifier, db = self._setup(tmp_path)
        ex.set_pending_log_error(dict(self._ERR))
        ex.set_episode_id("ep-log")
        ex.set_signature("log:homeassistant_components_noaa_tides:coopsapierror")
        result = asyncio.run(
            ex.execute(
                ToolCall(
                    name="finish_log_investigation",
                    arguments={
                        "human_explanation": "Station has no MLLW datum.",
                        "recommended_action": "Change the datum option to MSL.",
                        "requires_hitl": True,
                        "verification_question": "Did changing the datum stop it?",
                        "fact_if_yes": "noaa_tides station 8467150 lacks MLLW",
                        "runbook_followed": "none",
                    },
                )
            )
        )
        assert result.success is True
        key = "log_recurrence:abcd1234abcd1234"
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert payload["card_type"] == CARD_TYPE_LOG_RECURRENCE
        assert payload["notification_id"] == stable_nid(key)
        assert payload["suppression_key"] == key
        assert payload["informational"] is True
        assert payload["episode_id"] == "ep-log"
        assert payload["signature"].startswith("log:")
        assert payload["verification_question"] == "Did changing the datum stop it?"
        assert payload["fact_if_yes"].startswith("noaa_tides")
        assert payload["occurrences"] == 3
        assert "COOPSAPIError" in payload["error_excerpt"]
        assert "Recommended action: Change the datum" in notifier.sent[0]["body"]
        assert ex._hitl_card_queued is True
        assert ex._hitl_card_id == stable_nid(key)
        row = self._row(db, key)
        assert row[2] == 1 and row[3] == CARD_TYPE_LOG_RECURRENCE

    def test_requires_hitl_default_question_no_fact(self, tmp_path):
        ex, notifier, _ = self._setup(tmp_path)
        ex.set_pending_log_error(dict(self._ERR))
        asyncio.run(
            ex._finish_log_investigation(
                human_explanation="x", recommended_action="", requires_hitl=True
            )
        )
        payload = notifier.sent[0]["payload"]
        assert "recurring log error" in payload["verification_question"]
        assert "fact_if_yes" not in payload
        assert "Recommended action" not in notifier.sent[0]["body"]

    def test_no_hitl_defers_for_cooldown(self, tmp_path, monkeypatch):
        import time as _time

        import config

        monkeypatch.setattr(config, "LOG_TRIAGE_COOLDOWN_HOURS", 24)
        ex, notifier, db = self._setup(tmp_path)
        ex.set_pending_log_error(dict(self._ERR))
        result = asyncio.run(
            ex._finish_log_investigation(
                human_explanation="Transient API outage.",
                recommended_action="none",
                requires_hitl=False,
            )
        )
        assert result.success is True
        assert notifier.sent == []
        assert ex._hitl_card_queued is False
        last_action, next_allowed_at, _, _ = self._row(
            db, "log_recurrence:abcd1234abcd1234"
        )
        assert last_action == "deferred"
        assert next_allowed_at > _time.time() + 23 * 3600

    def test_suppression_blocks_reinvestigation(self, tmp_path, monkeypatch):
        """Both verdicts make _log_recurrence_should_investigate return False."""
        import config
        from agents.ha_log_monitor import _log_recurrence_should_investigate

        for requires_hitl in (True, False):
            sub = tmp_path / str(requires_hitl)
            sub.mkdir()
            ex, _, db = self._setup(sub)
            monkeypatch.setattr(config, "DB_PATH", db)
            ex.set_pending_log_error(dict(self._ERR))
            asyncio.run(
                ex._finish_log_investigation(
                    human_explanation="x",
                    recommended_action="",
                    requires_hitl=requires_hitl,
                )
            )
            assert _log_recurrence_should_investigate("abcd1234abcd1234") is False


class TestGateQueuedCardsCarryEpisode:
    """ADR 046: gate-queued cards carry episode_id and defer the session."""

    def _executor(self):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=notifier,
        )
        ex.set_episode_id("ep-gate")
        return ex, notifier

    def test_run_ha_command_queued_card(self):
        import asyncio

        ex, notifier = self._executor()
        result = asyncio.run(ex._run_ha_command("ha core restart", "reload config"))
        assert result.awaiting_approval is True
        payload = notifier.sent[0]["payload"]
        assert payload["episode_id"] == "ep-gate"
        assert ex._hitl_card_queued is True
        assert ex._hitl_card_id == payload["notification_id"]

    def test_call_service_queued_card(self):
        import asyncio

        from utils.ha.ha_rest_client import FakeHARestClient

        ex, notifier = self._executor()
        ex.set_rest_client(FakeHARestClient())
        result = asyncio.run(
            ex._call_service("light", "turn_on", {}, {"entity_id": "light.x"}, "r")
        )
        assert result.awaiting_approval is True
        assert notifier.sent[0]["payload"]["episode_id"] == "ep-gate"
        assert ex._hitl_card_queued is True

    def test_auto_executed_command_does_not_defer(self):
        import asyncio

        from utils.agent.autonomy import FakeAutonomyGate

        ex, _ = self._executor()
        ex._gate = FakeAutonomyGate(auto_execute_result=True)
        asyncio.run(ex._run_ha_command("ha core restart", ""))
        assert ex._hitl_card_queued is False


class TestAwaitingApprovalWritesNoGap:
    """ADR 046: awaiting_approval is not a failure — no knowledge gap is written."""

    def _loop(self, tmp_path, monkeypatch, queue):
        from types import SimpleNamespace

        import agents.ha_agent_advanced as adv
        from utils.agent.agent_loop import AgentLoop
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db_path = str(tmp_path / "state.db")
        monkeypatch.setattr(adv, "DB_PATH", db_path)
        adv.init_local_database()
        monkeypatch.setattr(
            "utils.agent.work_queue.get_work_queue_or_none", lambda: queue
        )
        gaps: list = []
        monkeypatch.setattr(
            "utils.knowledge.runbook_distiller.write_gap",
            lambda *a, **kw: gaps.append(a),
        )
        executor = SimpleNamespace(_hitl_card_id="nid_cmd", _hitl_card_queued=True)
        loop = AgentLoop(
            llm_client=None,  # type: ignore[arg-type]
            tool_executor=executor,  # type: ignore[arg-type]
            tool_registry=None,  # type: ignore[arg-type]
            model="m",
            system_prompt="s",
            activity_type="repair_issue",
            db_path=db_path,
            knowledge_store=FakeKnowledgeStore(),
        )
        loop._episode_id = "ep_wait"
        loop._signature = "repair:core:restart_required"
        return loop, gaps, db_path

    def test_standalone_awaiting_approval_writes_no_gap(self, tmp_path, monkeypatch):
        import asyncio
        import sqlite3

        loop, gaps, db_path = self._loop(tmp_path, monkeypatch, None)
        asyncio.run(loop._enqueue_distillation("awaiting_approval", [], None))
        assert gaps == []
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT card_id, verification FROM session_outcomes"
                " WHERE episode_id = 'ep_wait'"
            ).fetchone()
        assert row == ("nid_cmd", "pending")

    def test_supervisor_awaiting_approval_defers(self, tmp_path, monkeypatch):
        import asyncio

        submitted: list = []

        class _Queue:
            async def submit(self, item):
                submitted.append(item)
                return True

        loop, gaps, _ = self._loop(tmp_path, monkeypatch, _Queue())
        asyncio.run(loop._enqueue_distillation("awaiting_approval", [], None))
        # ADR 049: procedural distillation fires for awaiting_approval.
        # No gap should be written (awaiting_approval is not a failure).
        assert gaps == []
        # Only the procedural distillation WorkItem is submitted (not a verdict/gap one).
        procedure_items = [i for i in submitted if "procedure" in i.description.lower()]
        verdict_items = [
            i
            for i in submitted
            if i.activity_type == "runbook_distillation"
            and "procedure" not in i.description.lower()
        ]
        assert len(procedure_items) <= 1  # at most one procedural item
        assert verdict_items == []  # no verdict / gap distillation


class TestSessionOutcomeCardId:
    """AgentLoop stores the executor's last HITL card nid on session_outcomes.card_id."""

    def test_card_id_written_to_session_outcome(self, tmp_path, monkeypatch):
        import asyncio
        import sqlite3
        from types import SimpleNamespace

        import agents.ha_agent_advanced as adv
        from utils.agent.agent_loop import AgentLoop
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db_path = str(tmp_path / "state.db")
        monkeypatch.setattr(adv, "DB_PATH", db_path)
        adv.init_local_database()
        monkeypatch.setattr(
            "utils.agent.work_queue.get_work_queue_or_none", lambda: None
        )

        executor = SimpleNamespace(_hitl_card_id="nid_update_1")
        loop = AgentLoop(
            llm_client=None,  # type: ignore[arg-type]
            tool_executor=executor,  # type: ignore[arg-type]
            tool_registry=None,  # type: ignore[arg-type]
            model="m",
            system_prompt="s",
            activity_type="update_analysis",
            db_path=db_path,
            knowledge_store=FakeKnowledgeStore(),
        )
        loop._episode_id = "ep_card"
        loop._signature = "update:core:core"
        asyncio.run(loop._enqueue_distillation("success", [], {"summary": "ok"}))

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT card_id, verification FROM session_outcomes"
                " WHERE episode_id = 'ep_card'"
            ).fetchone()
        assert row == ("nid_update_1", "pending")


# ---------------------------------------------------------------------------
# S3: auto-verify once per conclusion_key
# ---------------------------------------------------------------------------


class TestAutoVerifyOncePerConclusion:
    """Auto-verify runs once per (signature, conclusion_key); a repeat is skipped (S3)."""

    class _FakeQueue:
        async def submit(self, item):
            return True

    def _make_loop(self, tmp_path, monkeypatch, conclusion_key=""):
        from types import SimpleNamespace

        import agents.ha_agent_advanced as adv
        from utils.agent.agent_loop import AgentLoop
        from utils.knowledge.knowledge_store import FakeKnowledgeStore

        db_path = str(tmp_path / "state.db")
        monkeypatch.setattr(adv, "DB_PATH", db_path)
        adv.init_local_database()
        # Use a real queue-like object so the supervisor path is taken.
        monkeypatch.setattr(
            "utils.agent.work_queue.get_work_queue_or_none",
            lambda: self._FakeQueue(),
        )

        verified_eps: list = []

        def _fake_resolve(ep, verification, by, correction, store):
            verified_eps.append(ep)

        monkeypatch.setattr(
            "agents.ha_agent_advanced.resolve_session_outcome_by_episode_id",
            _fake_resolve,
        )

        enqueued: list = []

        async def _fake_enqueue(**kw):
            enqueued.append(kw)
            return True

        monkeypatch.setattr(
            "utils.knowledge.runbook_distiller.enqueue_distillation_after_verification",
            _fake_enqueue,
        )

        executor = SimpleNamespace(_hitl_card_id=None, _hitl_card_queued=False)
        loop = AgentLoop(
            llm_client=None,  # type: ignore[arg-type]
            tool_executor=executor,  # type: ignore[arg-type]
            tool_registry=None,  # type: ignore[arg-type]
            model="m",
            system_prompt="s",
            activity_type="repair_issue",
            db_path=db_path,
            knowledge_store=FakeKnowledgeStore(),
        )
        loop._episode_id = "ep1"
        loop._signature = "repair:sensor:state_class_removed"
        loop._conclusion_key = conclusion_key
        return loop, verified_eps, enqueued, db_path, adv

    def test_first_session_auto_verifies(self, tmp_path, monkeypatch):
        import asyncio

        loop, verified_eps, enqueued, db_path, adv = self._make_loop(
            tmp_path,
            monkeypatch,
            conclusion_key="issue/abc#fp1",
        )
        asyncio.run(loop._enqueue_distillation("success", [], {"summary": "ok"}))
        assert "ep1" in verified_eps

    def test_repeat_conclusion_key_skips_auto_verify(self, tmp_path, monkeypatch):
        import asyncio
        import sqlite3

        loop, verified_eps, enqueued, db_path, adv = self._make_loop(
            tmp_path,
            monkeypatch,
            conclusion_key="issue/abc#fp1",
        )
        # Pre-populate a verified row with the same (signature, conclusion_key).
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, signature, session_type, subject_key,"
                "  conclusion_json, distill_payload_json, created_at,"
                "  verification, conclusion_key)"
                " VALUES ('prev_ep', 'repair:sensor:state_class_removed', 'repair_issue',"
                "  'issue/abc', '{}', '{}', '2026-01-01T00:00:00Z',"
                "  'success', 'issue/abc#fp1')",
            )
        loop._episode_id = "ep2"
        asyncio.run(loop._enqueue_distillation("success", [], {"summary": "ok"}))
        # Auto-verify must NOT have fired for ep2.
        assert "ep2" not in verified_eps

    def test_different_conclusion_key_still_verifies(self, tmp_path, monkeypatch):
        import asyncio
        import sqlite3

        loop, verified_eps, enqueued, db_path, adv = self._make_loop(
            tmp_path,
            monkeypatch,
            conclusion_key="issue/abc#fp2",
        )
        # Row for a different fp should not block this session.
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO session_outcomes"
                " (episode_id, signature, session_type, subject_key,"
                "  conclusion_json, distill_payload_json, created_at,"
                "  verification, conclusion_key)"
                " VALUES ('prev_ep', 'repair:sensor:state_class_removed', 'repair_issue',"
                "  'issue/abc', '{}', '{}', '2026-01-01T00:00:00Z',"
                "  'success', 'issue/abc#fp1')",
            )
        loop._episode_id = "ep3"
        loop._conclusion_key = "issue/abc#fp2"
        asyncio.run(loop._enqueue_distillation("success", [], {"summary": "ok"}))
        assert "ep3" in verified_eps


# ---------------------------------------------------------------------------
# Tool quirk fixes (#991)
# ---------------------------------------------------------------------------


class _Status404(Exception):
    def __init__(self):
        super().__init__("Client error '404 Not Found' for url 'http://ha/x'")
        self.response = type("R", (), {"status_code": 404})()


class TestDiagnosticsQuirks:
    def _executor(self, entries, exc=None):
        from utils.ha.ha_rest_client import FakeHARestClient
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        class _Rest(FakeHARestClient):
            async def get_config_entry_diagnostics(self, entry_id):
                if exc is not None:
                    raise exc
                return {"entry": entry_id}

        return TestGetIntegrationDiagnostics()._make_executor(
            rest_client=_Rest(), ws_client=FakeHAWebSocketClient(config_entries=entries)
        )

    def _call(self, ex, arg):
        from utils.agent.tool_registry import ToolCall

        return asyncio.run(
            ex.execute(
                ToolCall(
                    name="get_integration_diagnostics",
                    arguments={"domain_or_entry_id": arg},
                )
            )
        )

    def test_404_by_domain_says_no_diagnostics(self):
        ex = self._executor(
            [{"domain": "cast", "entry_id": "c4b1385a6bc7e64281c7b659ca3f7d04"}],
            exc=_Status404(),
        )
        r = self._call(ex, "cast")
        assert not r.success
        assert r.error.startswith("cast does not provide diagnostics (HTTP 404)")

    def test_404_by_entry_id_looks_up_domain(self):
        ex = self._executor(
            [{"domain": "dlna_dmr", "entry_id": "01JJ5506C3JCZNYTNHMPBZRD9T"}],
            exc=_Status404(),
        )
        r = self._call(ex, "01JJ5506C3JCZNYTNHMPBZRD9T")
        assert r.error.startswith("dlna_dmr does not provide diagnostics")

    def test_404_unknown_hex_entry_falls_back_to_generic_name(self):
        ex = self._executor([], exc=_Status404())
        r = self._call(ex, "c4b1385a6bc7e64281c7b659ca3f7d04")
        assert r.error.startswith("This integration does not provide diagnostics")

    def test_404_hex_entry_without_ws_client(self):
        from utils.ha.ha_rest_client import FakeHARestClient

        class _Rest(FakeHARestClient):
            async def get_config_entry_diagnostics(self, entry_id):
                raise _Status404()

        ex = TestGetIntegrationDiagnostics()._make_executor(rest_client=_Rest())
        r = self._call(ex, "c4b1385a6bc7e64281c7b659ca3f7d04")
        assert r.error.startswith("This integration does not provide diagnostics")

    def test_404_entry_lookup_ws_error(self):
        ex = self._executor([], exc=_Status404())

        async def _boom():
            raise RuntimeError("ws down")

        ex._ws_client.get_all_config_entries = _boom
        assert asyncio.run(ex._entry_domain("abc", "abc")) is None

    def test_other_http_error_keeps_raw_message(self):
        ex = self._executor(
            [{"domain": "hue", "entry_id": "e1"}], exc=RuntimeError("boom")
        )
        r = self._call(ex, "hue")
        assert r.error == "Diagnostics fetch failed: boom"

    def test_ulid_entry_id_resolves(self):
        ex = self._executor(
            [{"domain": "dlna_dmr", "entry_id": "01JJ5506C3JCZNYTNHMPBZRD9T"}]
        )
        r = self._call(ex, "01JJ5506C3JCZNYTNHMPBZRD9T")
        assert r.success
        assert "01JJ5506C3JCZNYTNHMPBZRD9T" in r.output

    def test_unknown_id_hints_to_pass_domain(self):
        ex = self._executor([{"domain": "tuya", "entry_id": "e1"}])
        r = self._call(ex, "01JG2MRQ5ZTSBJAK765T1XS42S")
        assert not r.success
        assert "Pass the integration domain" in r.error
        assert "device ids and entity ids are not config entry ids" in r.error


_LOG = (
    "2026-10-26 09:12:01.000 ERROR (MainThread) [homeassistant.components.noaa] boom\n"
    "Traceback (most recent call last):\n"
    '  File "x.py", line 1\n'
    "\x1b[31m2026-10-26 09:12:02.000 WARNING (MainThread) "
    "[homeassistant.components.tuya] mqtt disconnected\x1b[0m\n"
    "  tuya continuation\n"
    "2026-10-26 09:12:03.000 ERROR (MainThread) [custom_components.tuya_local] other\n"
    "2026-10-26 09:12:04.000 WARNING (MainThread) [homeassistant.bootstrap] "
    "Waiting for integrations to complete setup: {('tuya', 'x'): 1.0}\n"
)


class TestFilterLogByDomain:
    def test_keeps_matching_records_with_continuations(self):
        from utils.agent.tool_executor import _filter_log_by_domain

        out = _filter_log_by_domain(_LOG, "tuya", 100)
        assert "mqtt disconnected" in out
        assert "tuya continuation" in out
        assert "noaa" not in out
        assert "Traceback" not in out
        assert "tuya_local" not in out  # word boundary: a different domain
        assert "Waiting for integrations" not in out  # lists every domain

    def test_limit_keeps_last_lines(self):
        from utils.agent.tool_executor import _filter_log_by_domain

        out = _filter_log_by_domain(_LOG, "tuya", 1)
        assert out == "  tuya continuation"

    def test_no_match_message(self):
        from utils.agent.tool_executor import _filter_log_by_domain

        out = _filter_log_by_domain(_LOG, "vesync", 50)
        assert out.startswith("(no log records mentioning 'vesync'")


class TestReadLogsDomain:
    def _executor(self, ssh):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=ssh, gate=FakeAutonomyGate(), notifier=FakeNotifier()
        )

    def test_domain_filter_scans_3000_lines(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={"ha core logs": (0, _LOG, "")})
        ex = self._executor(ssh)
        r = asyncio.run(
            ex.execute(
                ToolCall(name="read_logs", arguments={"lines": 40, "domain": "tuya"})
            )
        )
        assert r.success
        assert "mqtt disconnected" in r.output
        assert "noaa" not in r.output
        assert any("--lines 3000" in c for c in ssh.commands_run)

    def test_domain_filter_dedup_same_output(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={"ha core logs": (0, _LOG, "")})
        ex = self._executor(ssh)
        tc = ToolCall(name="read_logs", arguments={"lines": 40, "domain": "tuya"})
        r1 = asyncio.run(ex.execute(tc))
        assert r1.success
        assert "mqtt disconnected" in r1.output
        # Second call with same log output returns dedup notice
        r2 = asyncio.run(ex.execute(tc))
        assert r2.success
        assert "[Same as call 1; no new tuya lines]" == r2.output

    def test_domain_filter_dedup_new_output_not_suppressed(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ssh_client import FakeSSHClient

        log_v1 = _LOG
        log_v2 = _LOG + "\n2026-01-02 00:00:03 ERROR (MainThread) [tuya] new error"
        ssh = FakeSSHClient(command_results={"ha core logs": (0, log_v1, "")})
        ex = self._executor(ssh)
        r1 = asyncio.run(
            ex.execute(
                ToolCall(name="read_logs", arguments={"lines": 40, "domain": "tuya"})
            )
        )
        assert r1.success
        ssh._command_results = {"ha core logs": (0, log_v2, "")}
        r2 = asyncio.run(
            ex.execute(
                ToolCall(name="read_logs", arguments={"lines": 40, "domain": "tuya"})
            )
        )
        assert r2.success
        assert "new error" in r2.output

    def test_domain_filter_dedup_reset_between_sessions(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={"ha core logs": (0, _LOG, "")})
        ex = self._executor(ssh)
        r1 = asyncio.run(
            ex.execute(
                ToolCall(name="read_logs", arguments={"lines": 40, "domain": "tuya"})
            )
        )
        assert r1.success
        ex.reset()
        # After reset the cache is cleared; same log → new result, not a dedup notice
        r2 = asyncio.run(
            ex.execute(
                ToolCall(name="read_logs", arguments={"lines": 40, "domain": "tuya"})
            )
        )
        assert r2.success
        assert "mqtt disconnected" in r2.output

    def test_invalid_domain_rejected(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient()
        ex = self._executor(ssh)
        r = asyncio.run(
            ex.execute(
                ToolCall(name="read_logs", arguments={"domain": "tuya; rm -rf /"})
            )
        )
        assert not r.success
        assert "Invalid domain" in r.error
        assert ssh.commands_run == []

    def test_no_domain_keeps_requested_lines(self):
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(command_results={"ha core logs": (0, _LOG, "")})
        ex = self._executor(ssh)
        r = asyncio.run(ex.execute(ToolCall(name="read_logs", arguments={"lines": 40})))
        assert "noaa" in r.output
        assert any("--lines 40" in c for c in ssh.commands_run)


class TestReleaseNotesStubPrefix:
    def test_stub_prefix_stripped(self, monkeypatch):
        from unittest.mock import MagicMock

        from utils.agent.tool_executor import ToolExecutor

        async def _fake_fetch(*a, **kw):
            return "STUB:- Raise aiohttp client header limits"

        monkeypatch.setattr(
            "agents.ha_update_manager.fetch_release_notes_cached", _fake_fetch
        )
        ex = ToolExecutor(
            ha_ssh_client=MagicMock(),
            gate=MagicMock(),
            notifier=MagicMock(),
            db_path=":memory:",
        )
        r = asyncio.run(ex._get_update_release_notes("2026.10.4"))
        assert r.success
        assert r.output == "- Raise aiohttp client header limits"
        assert ex._release_notes_completeness == "complete"


# ---------------------------------------------------------------------------
# #993: query_knowledge scoping, grounded remember, previous-boot host log
# ---------------------------------------------------------------------------


def _scoped_executor(tmp_path, signature: str = "", ssh=None):
    import agents.ha_agent_advanced as haa
    from utils.agent.autonomy import FakeAutonomyGate
    from utils.agent.tool_executor import ToolExecutor
    from utils.ha.ssh_client import FakeSSHClient
    from utils.hitl.notify import FakeNotifier
    from utils.knowledge.knowledge_store import FakeKnowledgeStore

    db = str(tmp_path / "test.db")
    with patch.object(haa, "DB_PATH", db):
        haa.init_local_database()
    store = FakeKnowledgeStore()
    ex = ToolExecutor(
        ha_ssh_client=ssh or FakeSSHClient(file_contents={}, command_results={}),
        gate=FakeAutonomyGate(auto_execute_result=False),  # type: ignore[arg-type]
        notifier=FakeNotifier(),
        knowledge_store=store,
        db_path=db,
    )
    ex.set_signature(signature)
    return ex, store, db


def _seed_store(store) -> None:
    rows = [
        ("seed:seed_host_health.md", {"signature": "host:*:*"}),
        ("seed:seed_update_addon.md", {"signature": "update:addon:*"}),
        ("seed:seed_device_offline.md", {"signature": "device:offline:*"}),
        ("seed:seed_supervisor_cli.md", {"filename": "seed_supervisor_cli.md"}),
        ("cand:tuya", {"signature": "device:offline:tuya"}),
    ]
    for cid, meta in rows:
        store.upsert(
            "strategies",
            ids=[cid],
            documents=[f"tuya offline runbook {cid}"],
            metadatas=[{"source": "seed_prompt", **meta}],
        )
    store.upsert(
        "ha_integration_docs",
        ids=["doc-tuya"],
        documents=["tuya offline docs"],
        metadatas=[{"source": "ha_docs/tuya"}],
    )


class TestQueryKnowledgeScoping:
    def test_device_session_drops_other_families(self, tmp_path):
        ex, store, _ = _scoped_executor(tmp_path, "device:offline:tuya")
        _seed_store(store)
        out = asyncio.run(ex._query_knowledge("tuya offline")).output
        assert "seed_host_health" not in out
        assert "seed_update_addon" not in out
        assert "seed_device_offline" in out
        assert "cand:tuya" in out
        assert "seed_supervisor_cli" in out  # general reference
        assert "tuya offline docs" in out  # other collections untouched

    def test_scoping_applies_with_integration_filter(self, tmp_path):
        ex, store, _ = _scoped_executor(tmp_path, "device:offline:tuya")
        _seed_store(store)
        out = asyncio.run(
            ex._query_knowledge("tuya offline", integration_filter=["tuya"])
        ).output
        assert "seed_host_health" not in out
        assert "seed_device_offline" in out

    def test_chat_session_sees_everything(self, tmp_path):
        ex, store, _ = _scoped_executor(tmp_path, "chat:unclassified")
        _seed_store(store)
        out = asyncio.run(ex._query_knowledge("tuya offline")).output
        assert "seed_host_health" in out
        assert "seed_update_addon" in out

    def test_unsigned_session_sees_everything(self, tmp_path):
        ex, store, _ = _scoped_executor(tmp_path, "manual")
        _seed_store(store)
        out = asyncio.run(ex._query_knowledge("tuya offline")).output
        assert "seed_host_health" in out

    def test_all_out_of_scope_reports_no_knowledge(self, tmp_path):
        ex, store, _ = _scoped_executor(tmp_path, "device:offline:tuya")
        store.upsert(
            "strategies",
            ids=["seed:seed_host_health.md"],
            documents=["swap pressure runbook"],
            metadatas=[{"signature": "host:*:*"}],
        )
        r = asyncio.run(ex._query_knowledge("swap pressure"))
        assert r.success
        assert "No relevant knowledge found" in r.output


class TestStrategyFamily:
    @pytest.mark.parametrize(
        "meta,chunk_id,expected",
        [
            ({"signature": "device:offline:*"}, "", "device"),
            ({"signature": "repair:*:restart_required"}, "", "repair"),
            ({"signature": "*:anything"}, "", None),
            # signed family seeds derive family from their signature
            ({"signature": "host:*:*"}, "", "host"),
            ({"signature": "update:*:*"}, "", "update"),
            # unsigned general reference seeds have no family
            ({"filename": "seed_supervisor_cli.md"}, "", None),
            # disk_space is still unsigned and in SEED_FAMILIES
            ({"filename": "seed_disk_space.md"}, "", "host"),
            ({"source": "pueo_kb"}, "kb_rb_abc", None),
        ],
    )
    def test_family(self, meta, chunk_id, expected):
        from utils.knowledge.strategy_seeder import strategy_family

        assert strategy_family(meta, chunk_id) == expected

    def test_mapped_seeds_exist_and_are_unsigned(self):
        """SEED_FAMILIES may only list registered seeds that have no signature."""
        from utils.knowledge.strategy_seeder import (
            _SEED_PROMPTS,
            SEED_FAMILIES,
            _parse_front_matter_signature,
        )

        registered = {f for f, _, _ in _SEED_PROMPTS}
        prompts = Path(__file__).parent.parent / "prompts"
        for filename in SEED_FAMILIES:
            assert filename in registered, filename
            text = (prompts / filename).read_text("utf-8")
            assert _parse_front_matter_signature(text) is None, filename


def _call(ex, name: str, **args):
    from utils.agent.tool_registry import ToolCall

    return asyncio.run(ex.execute(ToolCall(name=name, arguments=args)))


def _memory_rows(db: str) -> list:
    import sqlite3

    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT key, content, source, signature FROM agent_memory"
        ).fetchall()


class TestGroundedRemember:
    def _ex(self, tmp_path, signature="device:offline:tuya"):
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            file_contents={},
            command_results={
                "ha core logs": (
                    0,
                    "2026-10-26 10:53 ERROR (MainThread) [tuya] "
                    "MQTT connection lost: code 7\n",
                    "",
                )
            },
        )
        return _scoped_executor(tmp_path, signature, ssh=ssh)

    def test_grounded_fact_is_stored(self, tmp_path):
        ex, _, db = self._ex(tmp_path)
        assert _call(ex, "read_logs", lines=40).success
        r = _call(
            ex,
            "remember",
            key="tuya_quirk",
            content="tuya MQTT connection lost: code 7",
            evidence_tool="read_logs",
            source="user",
        )
        assert r.success, r.error
        assert _memory_rows(db) == [
            (
                "tuya_quirk",
                "tuya MQTT connection lost: code 7",
                "agent",
                ex._session_signature,
            )
        ]

    def test_invented_cause_is_rejected(self, tmp_path):
        ex, _, db = self._ex(tmp_path)
        _call(ex, "read_logs", lines=40)
        r = _call(
            ex,
            "remember",
            key="tuya_quirk",
            content="Tuya cloud rotates its MQTT servers daily at 07:20",
            evidence_tool="read_logs",
        )
        assert not r.success
        assert "does not show this fact" in (r.error or "")
        assert _memory_rows(db) == []

    def test_missing_evidence_tool_is_rejected(self, tmp_path):
        ex, _, db = self._ex(tmp_path)
        _call(ex, "read_logs", lines=40)
        r = _call(ex, "remember", key="k", content="tuya MQTT connection lost")
        assert not r.success
        assert "evidence_tool is required" in (r.error or "")
        assert _memory_rows(db) == []

    def test_uncalled_evidence_tool_is_rejected(self, tmp_path):
        ex, _, db = self._ex(tmp_path)
        r = _call(
            ex,
            "remember",
            key="k",
            content="tuya MQTT connection lost",
            evidence_tool="read_logs",
        )
        assert not r.success
        assert "no successful read_logs output" in (r.error or "")
        assert _memory_rows(db) == []

    def test_failed_calls_are_not_evidence(self, tmp_path):
        ex, _, db = self._ex(tmp_path)
        _call(ex, "read_logs", lines=40, domain="bad domain!")
        r = _call(
            ex, "remember", key="k", content="bad domain", evidence_tool="read_logs"
        )
        assert not r.success
        assert "no successful read_logs output" in (r.error or "")

    def test_chat_session_is_unchanged(self, tmp_path):
        ex, _, db = self._ex(tmp_path, signature="chat:unclassified")
        r = _call(ex, "remember", key="pref", content="User likes dim lights")
        assert r.success
        assert _memory_rows(db)[0][:3] == ("pref", "User likes dim lights", "agent")

    def test_reset_clears_session_outputs(self, tmp_path):
        ex, _, _ = self._ex(tmp_path)
        _call(ex, "read_logs", lines=40)
        assert ex._session_outputs
        ex.reset()
        assert ex._session_outputs == []

    def test_session_outputs_are_capped(self, tmp_path):
        ex, _, _ = self._ex(tmp_path)
        for _ in range(ex._MAX_SESSION_OUTPUTS + 5):
            _call(ex, "read_logs", lines=5)
        assert len(ex._session_outputs) == ex._MAX_SESSION_OUTPUTS

    def test_registries_use_grounded_remember(self):
        from utils.agent.tool_registry import (
            build_chat_tool_registry,
            build_device_availability_tool_registry,
            build_host_health_tool_registry,
        )

        def _params(reg):
            return reg._tools["remember"].parameters

        for reg in (
            build_device_availability_tool_registry(),
            build_host_health_tool_registry(),
        ):
            assert "evidence_tool" in _params(reg)["required"]
        assert "evidence_tool" not in _params(build_chat_tool_registry())["properties"]


class TestReadLogsPrevBoot:
    def test_prev_boot_command(self, tmp_path):
        from utils.ha.read_only_ssh import ReadOnlySSHClient
        from utils.ha.ssh_client import FakeSSHClient

        inner = FakeSSHClient(
            file_contents={},
            command_results={
                "ha host logs --boot -1 --lines 200": (
                    0,
                    "systemd[1]: Unmounted NetworkManager persistent connections.\n",
                    "",
                )
            },
        )
        ex, _, _ = _scoped_executor(
            tmp_path, "host:unexpected_reboot:none", ssh=ReadOnlySSHClient(inner)
        )
        r = asyncio.run(ex._read_logs(200, "ha_host_prev_boot"))
        assert r.success, r.error
        assert "Unmounted" in r.output

    def test_prev_boot_in_tool_enum(self):
        from utils.agent.tool_registry import READ_LOGS

        enum = READ_LOGS.parameters["properties"]["log_source"]["enum"]
        assert "ha_host_prev_boot" in enum


class TestCheckEntityStatus:
    """Tests for _check_entity_status — real ownership, not domain-wide listing."""

    def _executor_with_ws(self, ws_client):
        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient

        ssh = FakeSSHClient(
            file_contents={"/config/configuration.yaml": _VALID_YAML},
            command_results={},
        )
        ex = ToolExecutor(
            ha_ssh_client=ssh,
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
        )
        ex.set_ws_client(ws_client)
        return ex

    def test_in_registry_returns_ownership_fields(self):
        """Entity in registry: platform, entry id/title/state, device fields returned."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import json

        ws = FakeHAWebSocketClient(
            entity_registry=[
                {
                    "entity_id": "light.candle",
                    "platform": "lifx",
                    "config_entry_id": "entry_abc",
                    "device_id": "dev_xyz",
                    "area_id": "living_room",
                }
            ],
            config_entries=[
                {
                    "entry_id": "entry_abc",
                    "domain": "lifx",
                    "title": "Candle 1",
                    "state": "loaded",
                }
            ],
            devices=[
                {
                    "id": "dev_xyz",
                    "name": "Candle 1 LIFX",
                    "name_by_user": None,
                    "model": "LIFX Candle",
                    "manufacturer": "LIFX",
                    "serial_number": "D073D584E405",
                    "connections": [["mac", "d0:73:d5:84:e4:05"]],
                }
            ],
            states=[{"entity_id": "light.candle", "state": "on"}],
        )
        ex = self._executor_with_ws(ws)
        r = asyncio.run(ex._check_entity_status("light.candle"))
        assert r.success, r.error
        data = json.loads(r.output)
        assert data["in_registry"] is True
        assert data["platform"] == "lifx"
        assert data["config_entry_id"] == "entry_abc"
        assert data["config_entry_title"] == "Candle 1"
        assert data["config_entry_state"] == "loaded"
        assert data["device_id"] == "dev_xyz"
        assert data["device_name"] == "Candle 1 LIFX"
        assert data["device_model"] == "LIFX Candle"
        assert data["device_serial"] == "D073D584E405"
        assert data["device_connections"] == [["mac", "d0:73:d5:84:e4:05"]]
        assert data["area"] == "living_room"
        assert data["state_value"] == "on"
        # Old field must be gone
        assert "config_entries_with_domain" not in data

    def test_in_registry_no_device(self):
        """Entity with no device_id: device fields absent, no KeyError."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import json

        ws = FakeHAWebSocketClient(
            entity_registry=[
                {
                    "entity_id": "sensor.foo",
                    "platform": "template",
                    "config_entry_id": None,
                    "device_id": None,
                }
            ],
            config_entries=[],
            devices=[],
            states=[],
        )
        ex = self._executor_with_ws(ws)
        r = asyncio.run(ex._check_entity_status("sensor.foo"))
        assert r.success
        data = json.loads(r.output)
        assert data["in_registry"] is True
        assert data["platform"] == "template"
        assert "device_id" not in data
        assert "config_entry_id" not in data

    def test_not_in_registry_returns_name_matches(self):
        """Guessed entity_id not in registry: name_matches finds entities by slug."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import json

        ws = FakeHAWebSocketClient(
            entity_registry=[
                {
                    "entity_id": "light.lifx_d073d584e405",
                    "platform": "lifx",
                    "config_entry_id": "entry_lifx",
                    "device_id": "dev_candle",
                    "original_name": "Candle 1",
                },
                {
                    "entity_id": "light.candle",
                    "platform": "matter",
                    "config_entry_id": "entry_matter",
                    "device_id": "dev_candle",
                    "original_name": "Candle 1",
                },
                {
                    "entity_id": "light.unrelated",
                    "platform": "hue",
                    "config_entry_id": "entry_hue",
                    "device_id": "dev_hue",
                    "original_name": "Office Lamp",
                },
            ],
            devices=[
                {
                    "id": "dev_candle",
                    "name": "Candle 1",
                    "name_by_user": None,
                }
            ],
            states=[
                {"entity_id": "light.lifx_d073d584e405", "state": "unavailable"},
                {"entity_id": "light.candle", "state": "on"},
            ],
        )
        ex = self._executor_with_ws(ws)
        r = asyncio.run(ex._check_entity_status("light.candle_1"))
        assert r.success
        data = json.loads(r.output)
        assert data["in_registry"] is False
        assert "name_matches" in data
        matched_ids = [m["entity_id"] for m in data["name_matches"]]
        assert "light.lifx_d073d584e405" in matched_ids
        assert "light.candle" in matched_ids
        assert "light.unrelated" not in matched_ids
        # State is included in matches
        candle_match = next(
            m for m in data["name_matches"] if m["entity_id"] == "light.candle"
        )
        assert candle_match["state"] == "on"

    def test_not_in_registry_no_matches(self):
        """Guessed entity_id with no matching names: name_matches absent."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import json

        ws = FakeHAWebSocketClient(
            entity_registry=[
                {
                    "entity_id": "light.unrelated",
                    "platform": "hue",
                    "original_name": "Office Lamp",
                }
            ],
            devices=[],
            states=[],
        )
        ex = self._executor_with_ws(ws)
        r = asyncio.run(ex._check_entity_status("light.candle_1"))
        assert r.success
        data = json.loads(r.output)
        assert data["in_registry"] is False
        assert "name_matches" not in data

    def test_related_integrations_key_renamed(self):
        """integrations_with_light_platform replaces config_entries_with_domain."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import json

        ws = FakeHAWebSocketClient(
            entity_registry=[
                {
                    "entity_id": "light.candle",
                    "platform": "lifx",
                    "config_entry_id": "entry_lifx",
                    "device_id": None,
                }
            ],
            config_entries=[
                {
                    "entry_id": "entry_lifx",
                    "domain": "lifx",
                    "title": "Candle 1",
                    "state": "loaded",
                },
                {
                    "entry_id": "entry_lifx2",
                    "domain": "lifx",
                    "title": "Candle 2",
                    "state": "loaded",
                },
            ],
            devices=[],
            states=[],
            ha_components=["lifx.light"],
        )
        ex = self._executor_with_ws(ws)
        r = asyncio.run(ex._check_entity_status("light.candle"))
        data = json.loads(r.output)
        assert "config_entries_with_domain" not in data
        assert "integrations_with_light_platform" in data
        entries = data["integrations_with_light_platform"]
        assert any(e["entry_id"] == "entry_lifx" for e in entries)
        assert any(e["entry_id"] == "entry_lifx2" for e in entries)

    def test_device_twins_include_entity_states(self):
        """device_twins lists entity states for the twin device only (not all HA states)."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import json

        ws = FakeHAWebSocketClient(
            entity_registry=[
                {
                    "entity_id": "light.candle_lifx",
                    "platform": "lifx",
                    "config_entry_id": "entry_lifx",
                    "device_id": "dev_lifx",
                },
                {
                    "entity_id": "light.candle_matter",
                    "platform": "matter",
                    "config_entry_id": "entry_matter",
                    "device_id": "dev_matter",
                },
                {
                    "entity_id": "light.unrelated",
                    "platform": "hue",
                    "config_entry_id": "entry_hue",
                    "device_id": "dev_hue",
                },
            ],
            config_entries=[
                {
                    "entry_id": "entry_lifx",
                    "domain": "lifx",
                    "title": "Candle 1",
                    "state": "loaded",
                },
                {
                    "entry_id": "entry_matter",
                    "domain": "matter",
                    "title": "Candle 1 Matter",
                    "state": "loaded",
                },
                {
                    "entry_id": "entry_hue",
                    "domain": "hue",
                    "title": "Hue",
                    "state": "loaded",
                },
            ],
            devices=[
                {
                    "id": "dev_lifx",
                    "name": "Candle 1",
                    "name_by_user": None,
                    "serial_number": "D073D584E405",
                    "connections": [["mac", "d0:73:d5:84:e4:05"]],
                    "config_entries": ["entry_lifx"],
                },
                {
                    "id": "dev_matter",
                    "name": "Candle 1",
                    "name_by_user": None,
                    "serial_number": "",
                    "connections": [["mac", "d0:73:d5:84:e4:05"]],
                    "config_entries": ["entry_matter"],
                },
                {
                    "id": "dev_hue",
                    "name": "Office Lamp",
                    "name_by_user": None,
                    "serial_number": "",
                    "connections": [],
                    "config_entries": ["entry_hue"],
                },
            ],
            states=[
                {"entity_id": "light.candle_lifx", "state": "unavailable"},
                {"entity_id": "light.candle_matter", "state": "on"},
                {"entity_id": "light.unrelated", "state": "on"},
            ],
        )
        ex = self._executor_with_ws(ws)
        r = asyncio.run(ex._check_entity_status("light.candle_lifx"))
        assert r.success, r.error
        data = json.loads(r.output)
        twins = data.get("device_twins", [])
        assert len(twins) == 1
        twin = twins[0]
        assert twin["integration"] == "matter"
        # entity_states contains only the twin device's entities, not all HA states
        entity_states = twin["entity_states"]
        entity_ids = [e["entity_id"] for e in entity_states]
        assert "light.candle_matter" in entity_ids
        assert "light.unrelated" not in entity_ids
        matter_state = next(
            e["state"] for e in entity_states if e["entity_id"] == "light.candle_matter"
        )
        assert matter_state == "on"


# ---------------------------------------------------------------------------
# _host_health_description — human-readable one-liner for host health cards
# ---------------------------------------------------------------------------


class TestHostHealthDescription:
    def test_uses_first_sentence_of_summary(self):
        from utils.agent.tool_executor import _host_health_description

        result = _host_health_description(
            "resolution_issue", "EEPROM update blocked. See docs."
        )
        assert result == "Host health: EEPROM update blocked"

    def test_falls_back_to_humanised_kind_when_no_summary(self):
        from utils.agent.tool_executor import _host_health_description

        assert _host_health_description("resolution_issue", "") == (
            "Host health: Supervisor resolution issue"
        )

    def test_humanises_known_kind_memory_low(self):
        from utils.agent.tool_executor import _host_health_description

        assert _host_health_description("memory_low", "") == "Host health: Low memory"

    def test_humanises_unknown_kind_with_capitalise(self):
        from utils.agent.tool_executor import _host_health_description

        assert _host_health_description("disk_wear", "") == "Host health: Disk wear"

    def test_summary_longer_than_100_chars_is_truncated(self):
        from utils.agent.tool_executor import _host_health_description

        long_sentence = "A" * 150
        result = _host_health_description("memory_pressure", long_sentence)
        assert result == f"Host health: {'A' * 100}"


class TestGetDashboardConfig:
    """Tests for ToolExecutor._get_dashboard_config."""

    def _make_executor(self, ws=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(file_contents={}),
            gate=FakeAutonomyGate(auto_execute_result=False),
            notifier=FakeNotifier(),
            ha_ws_client=ws,
        )

    def _make_ws(self, url_path, cfg, dashboards=None):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        return FakeHAWebSocketClient(
            lovelace_dashboards=dashboards or [],
            lovelace_configs={url_path: cfg},
        )

    def test_no_ws_client_returns_error(self):
        executor = self._make_executor(ws=None)
        result = asyncio.run(executor._get_dashboard_config())
        assert result.success is False
        assert "HA_API_TOKEN" in result.error

    def test_default_dashboard_returned(self):
        cfg = {
            "views": [
                {"title": "Home", "cards": [{"type": "entity", "entity": "light.x"}]}
            ]
        }
        ws = self._make_ws(None, cfg)
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_config())
        assert result.success is True
        assert "light.x" in result.output

    def test_named_dashboard_by_title(self):
        cfg = {"views": [{"title": "Home", "cards": [{"entity": "switch.vornado"}]}]}
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            lovelace_dashboards=[{"url_path": "dashboard-dashy", "title": "Dashy"}],
            lovelace_configs={None: {}, "dashboard-dashy": cfg},
        )
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_config(dashboard="Dashy"))
        assert result.success is True
        assert "switch.vornado" in result.output

    def test_unknown_dashboard_returns_error_with_known_list(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        ws = FakeHAWebSocketClient(
            lovelace_dashboards=[{"url_path": "home", "title": "Home"}],
            lovelace_configs={None: {}, "home": {}},
        )
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_config(dashboard="nonexistent"))
        assert result.success is False
        assert "not found" in result.error.lower()
        assert "Home" in result.error

    def test_view_filter(self):
        cfg = {
            "views": [
                {"title": "Home", "cards": [{"entity": "light.home"}]},
                {"title": "Kitchen", "cards": [{"entity": "light.kitchen"}]},
            ]
        }
        ws = self._make_ws(None, cfg)
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_config(view="Kitchen"))
        assert result.success is True
        assert "light.kitchen" in result.output
        assert "light.home" not in result.output

    def test_unknown_view_returns_error(self):
        cfg = {"views": [{"title": "Home", "cards": []}]}
        ws = self._make_ws(None, cfg)
        executor = self._make_executor(ws=ws)
        result = asyncio.run(executor._get_dashboard_config(view="NoSuchView"))
        assert result.success is False
        assert "not found" in result.error.lower()
        assert "Home" in result.error
