"""HA WebSocket client for device registry queries and FakeHAWebSocketClient test double."""

from __future__ import annotations

import json
import logging
from typing import Any

_log = logging.getLogger("ha_ws_client")


def extract_release_notes(result: Any) -> str | None:
    """Return the notes text from a WS ``update/release_notes`` result.

    HA before 2026.12 returns a bare string; HA 2026.12+ returns
    ``{"release_notes": str}``. Anything else, or empty text, gives ``None``.
    """
    if isinstance(result, dict):
        result = result.get("release_notes")
    if isinstance(result, str) and result:
        return result
    return None


class LovelaceConfigNotFound(Exception):
    """Raised when a named Lovelace dashboard has no stored config (file-mode or empty)."""


class MarketplaceWarningNotAcceptedError(Exception):
    """Raised when the HA Marketplace first-run warning has not been accepted.

    The user must open Settings → Marketplace and accept the notice before
    Pueo can install or manage integrations via the Marketplace API.
    """


class HAWebSocketClient:  # pragma: no cover
    """Short-lived WebSocket client for HA device registry queries.

    Opens a connection, authenticates, fetches the requested data, then closes.
    Not suitable for long-lived subscriptions.
    """

    def __init__(self, host: str, port: int, token: str) -> None:
        self._host = host
        self._port = port
        self._token = token

    async def _connect_and_auth(self):  # type: ignore[return]
        import websockets

        uri = f"ws://{self._host}:{self._port}/api/websocket"
        ws = await websockets.connect(uri, open_timeout=10)
        # Close the socket on *any* failure during auth (timeout, cancel,
        # ConnectionClosed) — otherwise the FD leaks (#769).
        try:
            msg = json.loads(await ws.recv())
            if msg.get("type") != "auth_required":
                raise RuntimeError(f"Expected auth_required, got: {msg.get('type')}")
            await ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            msg = json.loads(await ws.recv())
            if msg.get("type") == "auth_invalid":
                raise RuntimeError("HA WebSocket authentication failed")
            if msg.get("type") != "auth_ok":
                raise RuntimeError(f"Unexpected auth response: {msg.get('type')}")
        except BaseException:
            await ws.close()
            raise
        return ws

    async def _call(self, type_: str, **payload: Any) -> Any:
        """Connect, auth, send one command, check success, close. Returns result."""
        ws = await self._connect_and_auth()
        try:
            await ws.send(json.dumps({"id": 1, "type": type_, **payload}))
            msg = json.loads(await ws.recv())
            if not msg.get("success"):
                raise RuntimeError(f"{type_} request failed: {msg}")
            return msg.get("result", [])
        finally:
            await ws.close()

    async def get_device_registry(self) -> list[dict]:
        """Authenticate and fetch config/device_registry/list via HA WebSocket API."""
        return await self._call("config/device_registry/list")

    async def get_persistent_notifications(self) -> list[dict]:
        """Fetch current persistent notifications via HA WebSocket API."""
        return await self._call("persistent_notification/get")

    async def dismiss_notification(self, notification_id: str) -> None:
        """Dismiss a persistent notification via HA WebSocket call_service."""
        await self._call(
            "call_service",
            domain="persistent_notification",
            service="dismiss",
            service_data={"notification_id": notification_id},
        )

    async def get_repair_issues(self) -> list[dict]:
        """Fetch current repair issues via HA WebSocket API."""
        result = await self._call("repairs/list_issues")
        if not isinstance(result, dict):
            _log.error(
                "required_field_missing field=result source=ha_ws_repairs actual_type=%s",
                type(result).__name__,
            )
            return []
        return result.get("issues", [])

    async def get_config_entries(self) -> list[dict]:
        """Fetch loaded config entries via HA WebSocket API.

        Tries commands in order of recency:
          config_entries/get          — HA 2026.x+
          config/config_entries/all   — HA 2022–2025
          config_entries/list         — HA pre-2022
        """
        ws = await self._connect_and_auth()
        try:
            for msg_id, cmd in (
                (1, "config_entries/get"),
                (2, "config/config_entries/all"),
                (3, "config_entries/list"),
            ):
                await ws.send(json.dumps({"id": msg_id, "type": cmd}))
                msg = json.loads(await ws.recv())
                if msg.get("success"):
                    entries = msg.get("result", [])
                    return [e for e in entries if e.get("state") == "loaded"]
                if msg.get("error", {}).get("code") != "unknown_command":
                    raise RuntimeError(f"Config entries request failed: {msg}")
            raise RuntimeError("Config entries: no supported WebSocket command found")
        finally:
            await ws.close()

    async def get_all_config_entries(self) -> list[dict]:
        """Fetch all config entries including not-loaded ones via HA WebSocket API."""
        ws = await self._connect_and_auth()
        try:
            for msg_id, cmd in (
                (1, "config_entries/get"),
                (2, "config/config_entries/all"),
                (3, "config_entries/list"),
            ):
                await ws.send(json.dumps({"id": msg_id, "type": cmd}))
                msg = json.loads(await ws.recv())
                if msg.get("success"):
                    return msg.get("result", [])
                if msg.get("error", {}).get("code") != "unknown_command":
                    raise RuntimeError(f"Config entries request failed: {msg}")
            raise RuntimeError("Config entries: no supported WebSocket command found")
        finally:
            await ws.close()

    async def get_ha_components(self) -> list[str]:
        """Fetch the list of loaded HA components via REST /api/config."""
        import httpx

        url = f"http://{self._host}:{self._port}/api/config"
        headers = {"Authorization": f"Bearer {self._token}"}
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data: dict = resp.json()
        return data.get("components", [])

    async def list_orphaned_database_entities(self) -> dict:
        """Call homeassistant.list_orphaned_database_entities via WebSocket call_service.

        Returns {"count": N, "entities": [...]} or {} when the service is unavailable
        (e.g. older HA versions that don't support it).
        """
        ws = await self._connect_and_auth()
        try:
            await ws.send(
                json.dumps(
                    {
                        "id": 1,
                        "type": "call_service",
                        "domain": "homeassistant",
                        "service": "list_orphaned_database_entities",
                        "return_response": True,
                    }
                )
            )
            msg = json.loads(await ws.recv())
            if not msg.get("success"):
                code = msg.get("error", {}).get("code", "")
                if code in ("service_not_found", "unknown_error"):
                    return {}
                raise RuntimeError(f"list_orphaned_database_entities failed: {msg}")
            result = msg.get("result") or {}
            # WS call_service with return_response wraps the response:
            # {"context": {...}, "response": <service_response>}
            return result.get("response") or {}
        finally:
            await ws.close()

    async def get_entity_registry(self) -> list[dict]:
        """Fetch all entities via HA WebSocket config/entity_registry/list."""
        return await self._call("config/entity_registry/list")

    async def get_states(self) -> list[dict]:
        """Return all current HA entity states via get_states WS command."""
        return await self._call("get_states")

    async def get_system_log(self) -> list[dict]:
        """Fetch HA system log entries via system_log/list WS command."""
        result = await self._call("system_log/list")
        return result if isinstance(result, list) else []

    async def get_area_registry(self) -> list[dict]:
        """Fetch HA area registry via config/area_registry/list."""
        result = await self._call("config/area_registry/list")
        return result if isinstance(result, list) else []

    async def get_floor_registry(self) -> list[dict]:
        """Fetch HA floor registry via config/floor_registry/list."""
        result = await self._call("config/floor_registry/list")
        return result if isinstance(result, list) else []

    async def get_label_registry(self) -> list[dict]:
        """Fetch HA label registry via config/label_registry/list."""
        result = await self._call("config/label_registry/list")
        return result if isinstance(result, list) else []

    async def list_traces(self, domain: str, item_id: str | None = None) -> list[dict]:
        """List automation/script trace runs via trace/list WS command."""
        payload: dict = {"domain": domain}
        if item_id is not None:
            payload["item_id"] = item_id
        result = await self._call("trace/list", **payload)
        return result if isinstance(result, list) else []

    async def get_trace(self, domain: str, item_id: str, run_id: str) -> dict:
        """Fetch a single automation/script trace run via trace/get WS command."""
        result = await self._call(
            "trace/get", domain=domain, item_id=item_id, run_id=run_id
        )
        return result if isinstance(result, dict) else {}

    async def get_statistics(
        self,
        statistic_ids: list[str],
        start_time: str,
        end_time: str | None,
        period: str,
        types: list[str],
        units: dict | None = None,
    ) -> dict:
        """Fetch long-term recorder statistics via recorder/statistics_during_period.

        Returns a dict mapping statistic_id → list of period buckets.
        Each bucket has a start timestamp (ms since epoch) and the requested
        value types (mean, min, max, sum, state, change, last_reset).
        """
        payload: dict = {
            "statistic_ids": statistic_ids,
            "start_time": start_time,
            "period": period,
            "types": types,
        }
        if end_time is not None:
            payload["end_time"] = end_time
        if units is not None:
            payload["units"] = units
        result = await self._call("recorder/statistics_during_period", **payload)
        return result if isinstance(result, dict) else {}

    async def get_update_release_notes(self, entity_id: str) -> str | None:
        """Fetch release notes for an update entity via WS ``update/release_notes``.

        Returns the notes string, or ``None`` when the command fails or returns
        nothing (e.g. no notes available for this update). Since HA 2026.12 the
        result is ``{"release_notes": str}``; older versions return a bare string.
        """
        ws = await self._connect_and_auth()
        try:
            await ws.send(
                json.dumps(
                    {"id": 1, "type": "update/release_notes", "entity_id": entity_id}
                )
            )
            msg = json.loads(await ws.recv())
            if not msg.get("success"):
                return None
            return extract_release_notes(msg.get("result"))
        finally:
            await ws.close()

    async def validate_automation_config(
        self,
        trigger: list | None = None,
        condition: list | None = None,
        action: list | None = None,
    ) -> dict[str, dict]:
        """Validate automation components via HA WS validate_config.

        Returns a dict mapping component name to {"valid": bool, "error": str|None}.
        Only components passed (non-None) are included in the request and response.
        """
        payload: dict = {}
        if trigger is not None:
            payload["trigger"] = trigger
        if condition is not None:
            payload["condition"] = condition
        if action is not None:
            payload["action"] = action
        ws = await self._connect_and_auth()
        try:
            await ws.send(json.dumps({"id": 1, "type": "validate_config", **payload}))
            msg = json.loads(await ws.recv())
            if not msg.get("success"):
                raise RuntimeError(f"validate_config failed: {msg}")
            return msg.get("result", {})
        finally:
            await ws.close()

    async def list_conversation_agents(self) -> list[dict]:
        """List available HA conversation agents, excluding the built-in one.

        Returns a list of dicts with at least id and name fields.
        """
        result = await self._call("conversation/agent/list")
        agents = result if isinstance(result, list) else result.get("agents", [])
        return [a for a in agents if a.get("id") != "conversation.home_assistant"]

    async def marketplace_info(self) -> dict | None:
        """Return Marketplace info dict, or None when HA < 2026.11 (unknown_command).

        Relevant fields: warning_accepted (bool), disabled_reason (str | None).
        """
        import asyncio as _asyncio

        return await _asyncio.to_thread(self._marketplace_info_sync)

    def _marketplace_info_sync(self) -> dict | None:  # pragma: no cover
        from websockets.sync.client import connect as ws_connect

        uri = f"ws://{self._host}:{self._port}/api/websocket"
        with ws_connect(uri, max_size=None) as ws:
            msg = json.loads(ws.recv())
            if msg.get("type") != "auth_required":
                return None
            ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            msg = json.loads(ws.recv())
            if msg.get("type") != "auth_ok":
                return None
            ws.send(json.dumps({"id": 1, "type": "marketplace/info"}))
            msg = json.loads(ws.recv())
            if not msg.get("success"):
                if (msg.get("error") or {}).get("code") == "unknown_command":
                    return None
                return None
            return msg.get("result") or {}

    async def hacs_list_repositories(self) -> list[dict]:
        """List HACS repositories via hacs/repositories/list.

        Uses the sync websockets client wrapped in asyncio.to_thread so it is
        safe to call from async context without a nested event loop (ADR 036 pattern).
        """
        import asyncio as _asyncio

        return await _asyncio.to_thread(self._hacs_list_sync)

    def _hacs_list_sync(self) -> list[dict]:  # pragma: no cover
        from websockets.sync.client import connect as ws_connect

        uri = f"ws://{self._host}:{self._port}/api/websocket"
        with ws_connect(uri, max_size=None) as ws:
            msg = json.loads(ws.recv())
            if msg.get("type") != "auth_required":
                return []
            ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            msg = json.loads(ws.recv())
            if msg.get("type") != "auth_ok":
                return []
            # HA 2026.11+: built-in Marketplace replaces HACS (probe, then fallback)
            ws.send(json.dumps({"id": 1, "type": "marketplace/repositories/list"}))
            msg = json.loads(ws.recv())
            if not msg.get("success"):
                if (msg.get("error") or {}).get("code") == "unknown_command":
                    ws.send(json.dumps({"id": 2, "type": "hacs/repositories/list"}))
                    msg = json.loads(ws.recv())
                    if not msg.get("success"):
                        return []
                else:
                    return []
            return msg.get("result", [])

    async def hacs_add_repository(self, repository: str) -> None:
        """Add a custom HACS repository via hacs/repositories/add.

        repository is the GitHub full_name, e.g. "frenck/spook".
        """
        import asyncio as _asyncio

        await _asyncio.to_thread(self._hacs_add_sync, repository)

    def _hacs_add_sync(self, repository: str) -> None:  # pragma: no cover
        from websockets.sync.client import connect as ws_connect

        uri = f"ws://{self._host}:{self._port}/api/websocket"
        with ws_connect(uri, max_size=None) as ws:
            msg = json.loads(ws.recv())
            if msg.get("type") != "auth_required":
                raise RuntimeError("Expected auth_required")
            ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            msg = json.loads(ws.recv())
            if msg.get("type") != "auth_ok":
                raise RuntimeError("WS authentication failed")
            # HA 2026.11+: built-in Marketplace replaces HACS (probe, then fallback)
            ws.send(
                json.dumps(
                    {
                        "id": 1,
                        "type": "marketplace/repositories/add",
                        "repository": repository,
                        "category": "integration",
                    }
                )
            )
            msg = json.loads(ws.recv())
            if not msg.get("success"):
                if (msg.get("error") or {}).get("code") == "unknown_command":
                    ws.send(
                        json.dumps(
                            {
                                "id": 2,
                                "type": "hacs/repositories/add",
                                "repository": repository,
                                "category": "integration",
                            }
                        )
                    )
                    msg = json.loads(ws.recv())
                    if not msg.get("success"):
                        raise RuntimeError(f"hacs/repositories/add failed: {msg}")
                else:
                    raise RuntimeError(f"marketplace/repositories/add failed: {msg}")

    async def hacs_download(self, repository_id: str) -> None:
        """Download (install) a HACS repository by numeric repo id.

        repository_id is the HACS numeric id returned by hacs_list_repositories.
        """
        import asyncio as _asyncio

        await _asyncio.to_thread(self._hacs_download_sync, repository_id)

    def _hacs_download_sync(self, repository_id: str) -> None:  # pragma: no cover
        from websockets.sync.client import connect as ws_connect

        uri = f"ws://{self._host}:{self._port}/api/websocket"
        with ws_connect(uri, max_size=None) as ws:
            msg = json.loads(ws.recv())
            if msg.get("type") != "auth_required":
                raise RuntimeError("Expected auth_required")
            ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            msg = json.loads(ws.recv())
            if msg.get("type") != "auth_ok":
                raise RuntimeError("WS authentication failed")
            # HA 2026.11+: built-in Marketplace replaces HACS (probe, then fallback)
            ws.send(
                json.dumps(
                    {
                        "id": 1,
                        "type": "marketplace/repository/install",
                        "repository": repository_id,
                    }
                )
            )
            msg = json.loads(ws.recv())
            if not msg.get("success"):
                err_code = (msg.get("error") or {}).get("code", "")
                if err_code == "unknown_command":
                    ws.send(
                        json.dumps(
                            {
                                "id": 2,
                                "type": "hacs/repository/download",
                                "repository": repository_id,
                            }
                        )
                    )
                    msg = json.loads(ws.recv())
                    if not msg.get("success"):
                        raise RuntimeError(f"hacs/repository/download failed: {msg}")
                elif err_code == "warning_not_accepted":
                    raise MarketplaceWarningNotAcceptedError(
                        "Accept the Marketplace notice in Settings → Marketplace "
                        "before Pueo can install integrations."
                    )
                else:
                    raise RuntimeError(f"marketplace/repository/install failed: {msg}")

    async def list_config_flows_in_progress(self) -> list[dict]:
        """List in-progress config flows via config_entries/flow/progress.

        REST GET /api/config/config_entries/flow returns 405 on HA 2026.x,
        so WebSocket is the canonical source.
        """
        return await self._call("config_entries/flow/progress")  # type: ignore[return-value]

    async def integration_known(self, domain: str) -> bool:
        """Return True if HA can serve the integration manifest (found after a restart).

        Uses WS manifest/get. Returns False on any error or if the integration is not found.
        Fail-safe: an error means we cannot confirm the integration is known, so we return False
        to ensure the restart step is not skipped when it may still be needed.
        """
        try:
            await self._call("manifest/get", integration=domain)
            return True
        except Exception:  # nosec B110
            return False

    async def list_manifests(self) -> list[dict]:
        """Return all integration manifests via manifest/list."""
        return await self._call("manifest/list")  # type: ignore[return-value]

    async def disable_config_entry(
        self, entry_id: str, disabled_by: str | None
    ) -> None:
        """Enable or disable a config entry via WS config_entries/disable.

        Pass disabled_by=None to enable the entry; pass "user" to disable it.
        """
        await self._call(
            "config_entries/disable",
            entry_id=entry_id,
            disabled_by=disabled_by,
        )

    async def ignore_repair_issue(
        self, domain: str, issue_id: str, ignore: bool = True
    ) -> None:
        """Ignore (or un-ignore) a repair issue via WS repairs/ignore_issue."""
        await self._call(
            "repairs/ignore_issue",
            domain=domain,
            issue_id=issue_id,
            ignore=ignore,
        )

    async def get_statistics_metadata(
        self, statistic_ids: list[str]
    ) -> dict[str, dict]:
        """Fetch statistics metadata via recorder/list_statistic_ids.

        Returns a dict mapping statistic_id → metadata dict with keys:
        ``statistic_id``, ``source``, ``unit_of_measurement``, ``has_mean``,
        ``has_sum``.  Filters the full list to the requested IDs.
        """
        result = await self._call("recorder/list_statistic_ids")
        wanted = set(statistic_ids)
        out: dict[str, dict] = {}
        if isinstance(result, list):
            for entry in result:
                sid = entry.get("statistic_id", "")
                if sid in wanted:
                    out[sid] = entry
        return out

    async def validate_statistics(self) -> dict[str, list[dict]]:
        """Read-only WS ``recorder/validate_statistics``.

        Returns statistic_id → list of ``{"type": ..., "data": {...}}`` problems.
        A statistic with no current problem is absent from the result.
        """
        result = await self._call("recorder/validate_statistics")
        return result if isinstance(result, dict) else {}

    async def update_statistics_metadata(
        self, statistic_id: str, unit_of_measurement: str, unit_class: str | None
    ) -> None:
        """WS ``recorder/update_statistics_metadata``: replace the stored unit.

        Writes the recorder DB.  Historic values are not converted.  HA requires
        ``unit_class`` since 2026.11 (``None`` is valid for units with no converter).
        Callers must run the backup chain first (ADR 002).
        """
        await self._call(
            "recorder/update_statistics_metadata",
            statistic_id=statistic_id,
            unit_class=unit_class,
            unit_of_measurement=unit_of_measurement,
        )

    async def get_lovelace_dashboards(self) -> list[dict]:
        """List all named dashboards via lovelace/dashboards/list."""
        ws = await self._connect_and_auth()
        try:
            await ws.send(json.dumps({"id": 1, "type": "lovelace/dashboards/list"}))
            msg = json.loads(await ws.recv())
            if not msg.get("success"):
                return []
            return msg.get("result", [])
        finally:
            await ws.close()

    async def get_lovelace_config(self, url_path: str | None = None) -> dict:
        """Fetch a Lovelace dashboard config. url_path=None fetches the default dashboard."""
        ws = await self._connect_and_auth()
        try:
            payload: dict = {"id": 1, "type": "lovelace/config"}
            if url_path is not None:
                payload["url_path"] = url_path
            await ws.send(json.dumps(payload))
            msg = json.loads(await ws.recv())
            if not msg.get("success"):
                if msg.get("error", {}).get("code") == "config_not_found":
                    if url_path is not None:
                        raise LovelaceConfigNotFound(
                            f"Dashboard '{url_path}' has no stored config (file-mode or empty)"
                        )
                    # Default dashboard in auto/storage mode — nothing to scan.
                    return {}
                raise RuntimeError(f"lovelace/config request failed: {msg}")
            return msg.get("result", {})
        finally:
            await ws.close()

    async def save_lovelace_config(
        self, config: dict, url_path: str | None = None
    ) -> None:
        """Save a Lovelace dashboard config via lovelace/config/save.

        url_path=None writes the default dashboard.
        Raises RuntimeError if the WS call reports failure.
        """
        ws = await self._connect_and_auth()
        try:
            payload: dict = {"id": 1, "type": "lovelace/config/save", "config": config}
            if url_path is not None:
                payload["url_path"] = url_path
            await ws.send(json.dumps(payload))
            msg = json.loads(await ws.recv())
            if not msg.get("success"):
                raise RuntimeError(
                    f"lovelace/config/save failed for url_path={url_path!r}: {msg}"
                )
        finally:
            await ws.close()


class FakeHAWebSocketClient:
    """Test double for HAWebSocketClientProtocol."""

    def __init__(
        self,
        devices: list[dict] | None = None,
        notifications: list[dict] | None = None,
        repair_issues: list[dict] | None = None,
        config_entries: list[dict] | None = None,
        entity_registry: list[dict] | None = None,
        lovelace_dashboards: list[dict] | None = None,
        lovelace_configs: dict | None = None,
        lovelace_config_not_found: set[str] | None = None,
        states: list[dict] | None = None,
        ha_components: list[str] | None = None,
        orphaned_entities: dict | None = None,
        system_log: list[dict] | None = None,
        area_registry: list[dict] | None = None,
        floor_registry: list[dict] | None = None,
        label_registry: list[dict] | None = None,
        traces: list[dict] | None = None,
        trace_detail: dict | None = None,
        update_release_notes: dict[str, str | dict | None] | None = None,
        conversation_agents: list[dict] | None = None,
        hacs_repositories: list[dict] | None = None,
        flows_in_progress: list[dict] | None = None,
        known_integrations: set[str] | None = None,
        manifests: list[dict] | None = None,
    ) -> None:
        self._devices: list[dict] = devices or []
        self._notifications: list[dict] = notifications or []
        self._repair_issues: list[dict] = repair_issues or []
        self._config_entries: list[dict] = config_entries or []
        self._entity_registry: list[dict] = entity_registry or []
        self._lovelace_dashboards: list[dict] = lovelace_dashboards or []
        # Keys are url_path strings or None for the default dashboard.
        self._lovelace_configs: dict = lovelace_configs or {}
        # url_path values for which get_lovelace_config should raise LovelaceConfigNotFound.
        self._lovelace_config_not_found: set[str] = lovelace_config_not_found or set()
        self._states: list[dict] = states or []
        self._ha_components: list[str] = ha_components or []
        self._orphaned_entities: dict = orphaned_entities or {}
        self._system_log: list[dict] = system_log or []
        self._area_registry: list[dict] = area_registry or []
        self._floor_registry: list[dict] = floor_registry or []
        self._label_registry: list[dict] = label_registry or []
        # traces: list of run summaries returned by list_traces
        self._traces: list[dict] = traces or []
        # trace_detail: full trace dict returned by get_trace (same for all run_ids)
        self._trace_detail: dict = trace_detail or {}
        # update_release_notes: entity_id → raw WS result: a notes string (pre-2026.12),
        # {"release_notes": str} (HA 2026.12+), or None
        self._update_release_notes: dict[str, str | dict | None] = (
            update_release_notes or {}
        )
        # statistics: statistic_id → list of buckets (keyed by the joined statistic_ids)
        self._statistics: dict = {}
        # statistics_metadata: statistic_id → metadata dict (has_mean, has_sum, unit…)
        self._statistics_metadata: dict[str, dict] = {}
        # validate_statistics: statistic_id → list of problems
        self._statistics_validation: dict[str, list[dict]] = {}
        self.statistics_metadata_updates: list[tuple[str, str, str | None]] = []
        self._update_statistics_metadata_error: Exception | None = None
        # True: a successful update clears the statistic's validation problems.
        self._update_statistics_metadata_clears: bool = True
        self.calls: list[str] = []
        # validate_automation_config: pre-loaded validation result per call index
        self._validate_automation_result: dict = {}
        self.validate_automation_calls: list[dict] = []
        # companion provisioning test doubles
        self._conversation_agents: list[dict] = conversation_agents or []
        self._hacs_repositories: list[dict] = hacs_repositories or []
        self.hacs_add_calls: list[str] = []
        self.hacs_download_calls: list[str] = []
        self._flows_in_progress: list[dict] = flows_in_progress or []
        self._known_integrations: set[str] = known_integrations or set()
        self._manifests: list[dict] = manifests or []
        self.disable_entry_calls: list[tuple[str, str | None]] = []
        self.ignored_repairs: list[tuple[str, str, bool]] = []
        self._raise_marketplace_warning: bool = False
        self._marketplace_info: dict | None = {}

    async def get_device_registry(self) -> list[dict]:
        self.calls.append("get_device_registry")
        return list(self._devices)

    async def get_persistent_notifications(self) -> list[dict]:
        self.calls.append("get_persistent_notifications")
        return list(self._notifications)

    async def get_repair_issues(self) -> list[dict]:
        self.calls.append("get_repair_issues")
        return list(self._repair_issues)

    async def get_config_entries(self) -> list[dict]:
        self.calls.append("get_config_entries")
        return [e for e in self._config_entries if e.get("state") == "loaded"]

    async def get_all_config_entries(self) -> list[dict]:
        self.calls.append("get_all_config_entries")
        return list(self._config_entries)

    async def get_ha_components(self) -> list[str]:
        self.calls.append("get_ha_components")
        return list(self._ha_components)

    async def list_orphaned_database_entities(self) -> dict:
        self.calls.append("list_orphaned_database_entities")
        return dict(self._orphaned_entities)

    async def get_entity_registry(self) -> list[dict]:
        self.calls.append("get_entity_registry")
        return list(self._entity_registry)

    async def get_states(self) -> list[dict]:
        self.calls.append("get_states")
        return list(self._states)

    async def dismiss_notification(self, notification_id: str) -> None:
        self.calls.append(f"dismiss_notification:{notification_id}")

    async def get_lovelace_dashboards(self) -> list[dict]:
        self.calls.append("get_lovelace_dashboards")
        return list(self._lovelace_dashboards)

    async def get_lovelace_config(self, url_path: str | None = None) -> dict:
        self.calls.append(f"get_lovelace_config:{url_path}")
        if url_path is not None and url_path in self._lovelace_config_not_found:
            raise LovelaceConfigNotFound(
                f"Dashboard '{url_path}' has no stored config (file-mode or empty)"
            )
        if url_path not in self._lovelace_configs:
            raise RuntimeError(f"No lovelace config for url_path={url_path!r}")
        return dict(self._lovelace_configs[url_path])

    async def save_lovelace_config(
        self, config: dict, url_path: str | None = None
    ) -> None:
        self.calls.append(f"save_lovelace_config:{url_path}")
        self._lovelace_configs[url_path] = dict(config)

    async def get_system_log(self) -> list[dict]:
        self.calls.append("get_system_log")
        return list(self._system_log)

    async def get_area_registry(self) -> list[dict]:
        self.calls.append("get_area_registry")
        return list(self._area_registry)

    async def get_floor_registry(self) -> list[dict]:
        self.calls.append("get_floor_registry")
        return list(self._floor_registry)

    async def get_label_registry(self) -> list[dict]:
        self.calls.append("get_label_registry")
        return list(self._label_registry)

    async def list_traces(self, domain: str, item_id: str | None = None) -> list[dict]:
        self.calls.append(f"list_traces:{domain}:{item_id}")
        return list(self._traces)

    async def get_trace(self, domain: str, item_id: str, run_id: str) -> dict:
        self.calls.append(f"get_trace:{domain}:{item_id}:{run_id}")
        return dict(self._trace_detail)

    async def get_statistics(
        self,
        statistic_ids: list[str],
        start_time: str,
        end_time: str | None,
        period: str,
        types: list[str],
        units: dict | None = None,
    ) -> dict:
        key = ",".join(sorted(statistic_ids))
        self.calls.append(f"get_statistics:{key}:{period}")
        return dict(self._statistics)

    def set_statistics(self, data: dict) -> None:
        """Pre-load statistics response data for tests."""
        self._statistics = data

    async def get_update_release_notes(self, entity_id: str) -> str | None:
        self.calls.append(f"get_update_release_notes:{entity_id}")
        return extract_release_notes(self._update_release_notes.get(entity_id))

    async def validate_automation_config(
        self,
        trigger: list | None = None,
        condition: list | None = None,
        action: list | None = None,
    ) -> dict[str, dict]:
        self.calls.append("validate_automation_config")
        self.validate_automation_calls.append(
            {"trigger": trigger, "condition": condition, "action": action}
        )
        return dict(self._validate_automation_result)

    def set_validate_automation_result(self, result: dict) -> None:
        """Pre-load the validation result for tests."""
        self._validate_automation_result = result

    async def list_conversation_agents(self) -> list[dict]:
        self.calls.append("list_conversation_agents")
        return list(self._conversation_agents)

    async def hacs_list_repositories(self) -> list[dict]:
        self.calls.append("hacs_list_repositories")
        return list(self._hacs_repositories)

    async def hacs_add_repository(self, repository: str) -> None:
        self.calls.append(f"hacs_add_repository:{repository}")
        self.hacs_add_calls.append(repository)

    async def hacs_download(self, repository_id: str) -> None:
        self.calls.append(f"hacs_download:{repository_id}")
        self.hacs_download_calls.append(repository_id)
        if self._raise_marketplace_warning:
            raise MarketplaceWarningNotAcceptedError(
                "Accept the Marketplace notice in Settings → Marketplace "
                "before Pueo can install integrations."
            )

    def set_raise_marketplace_warning(self, raise_it: bool = True) -> None:
        """Configure hacs_download to raise MarketplaceWarningNotAcceptedError."""
        self._raise_marketplace_warning = raise_it

    async def marketplace_info(self) -> dict | None:
        self.calls.append("marketplace_info")
        return self._marketplace_info

    def set_marketplace_info(self, info: dict | None) -> None:
        """Set the marketplace_info return value. None simulates HA < 2026.11."""
        self._marketplace_info = info

    async def list_config_flows_in_progress(self) -> list[dict]:
        self.calls.append("list_config_flows_in_progress")
        return list(self._flows_in_progress)

    async def disable_config_entry(
        self, entry_id: str, disabled_by: str | None
    ) -> None:
        self.calls.append(f"disable_config_entry:{entry_id}:{disabled_by}")
        self.disable_entry_calls.append((entry_id, disabled_by))

    async def integration_known(self, domain: str) -> bool:
        self.calls.append(f"integration_known:{domain}")
        return domain in self._known_integrations

    async def list_manifests(self) -> list[dict]:
        self.calls.append("list_manifests")
        return list(self._manifests)

    async def ignore_repair_issue(
        self, domain: str, issue_id: str, ignore: bool = True
    ) -> None:
        self.calls.append(f"ignore_repair_issue:{domain}/{issue_id}:ignore={ignore}")
        self.ignored_repairs.append((domain, issue_id, ignore))

    async def get_statistics_metadata(
        self, statistic_ids: list[str]
    ) -> dict[str, dict]:
        self.calls.append(f"get_statistics_metadata:{','.join(sorted(statistic_ids))}")
        wanted = set(statistic_ids)
        return {k: v for k, v in self._statistics_metadata.items() if k in wanted}

    def set_statistics_metadata(self, data: dict[str, dict]) -> None:
        """Pre-load statistics metadata for tests."""
        self._statistics_metadata = data

    async def validate_statistics(self) -> dict[str, list[dict]]:
        self.calls.append("validate_statistics")
        return dict(self._statistics_validation)

    def set_statistics_validation(self, data: dict[str, list[dict]]) -> None:
        """Pre-load recorder/validate_statistics output for tests."""
        self._statistics_validation = data

    async def update_statistics_metadata(
        self, statistic_id: str, unit_of_measurement: str, unit_class: str | None
    ) -> None:
        self.calls.append(
            f"update_statistics_metadata:{statistic_id}:{unit_of_measurement}:{unit_class}"
        )
        if self._update_statistics_metadata_error is not None:
            raise self._update_statistics_metadata_error
        self.statistics_metadata_updates.append(
            (statistic_id, unit_of_measurement, unit_class)
        )
        if self._update_statistics_metadata_clears:
            self._statistics_validation.pop(statistic_id, None)
