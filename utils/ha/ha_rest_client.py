"""HA REST API client, update entity polling, and FakeHARestClient test double."""

import datetime
import hashlib
import json
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlencode

import httpx

from interfaces import HARestClientProtocol, HAWebSocketClientProtocol


@dataclass
class UpdateStatus:
    component: str
    entity_id: str
    installed_version: str
    latest_version: str
    update_available: bool
    release_url: Optional[str]
    release_summary: Optional[str]
    in_progress: bool
    # False when the entity state is unavailable/unknown (e.g. during an HA restart):
    # update_available then carries no information (#976).
    state_known: bool = True
    # /api/hassio/addons/<slug>/icon for Supervisor add-ons; brands URL for HACS integrations.
    entity_picture: Optional[str] = None
    # Supervisor add-ons only: where the release notes live, derived from the
    # add-on's `url` metadata at analysis time (#1422).  None = unknown.
    changelog_url: Optional[str] = None


_COMPONENT_MAP = {
    "home_assistant_core": "core",
    "home_assistant_os": "os",
    "home_assistant_operating_system": "os",  # actual entity name on modern HAOS
    "home_assistant_supervisor": "supervisor",
}


def _entity_to_update_status(entity: dict) -> Optional[UpdateStatus]:
    entity_id = entity.get("entity_id")
    if not entity_id:
        from utils.core.logging import get_logger

        get_logger("ha_rest_client").error(
            "required_field_missing", field="entity_id", source="ha_rest"
        )
        return None
    attrs = entity.get("attributes", {})
    name = entity_id.removeprefix("update.")
    if name.endswith("_update"):
        name = name[: -len("_update")]
    component = _COMPONENT_MAP.get(name, name)
    state = entity.get("state", "off")
    return UpdateStatus(
        component=component,
        entity_id=entity_id,
        installed_version=attrs.get("installed_version", ""),
        latest_version=attrs.get("latest_version", ""),
        update_available=(state == "on"),
        release_url=attrs.get("release_url"),
        release_summary=attrs.get("release_summary"),
        in_progress=bool(attrs.get("in_progress", False)),
        state_known=state not in ("unavailable", "unknown"),
        entity_picture=attrs.get("entity_picture"),
    )


async def get_update_status(
    ha_rest_client: HARestClientProtocol,
) -> list[UpdateStatus]:
    """Return UpdateStatus for every update.* entity visible via the HA REST API."""
    entities = await ha_rest_client.get_states(prefix="update.")
    return [s for e in entities if (s := _entity_to_update_status(e)) is not None]


class HARestClient:  # pragma: no cover
    """Real HA REST API client using httpx."""

    def __init__(self, host: str, port: int, token: str, timeout: float = 10.0) -> None:
        self._base_url = f"http://{host}:{port}/api"
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        self._timeout = timeout

    async def get_states(self, prefix: str | None = None) -> list[dict]:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(
                f"{self._base_url}/states",
                headers=self._headers,
            )
            resp.raise_for_status()
            states: list[dict] = resp.json()
        if prefix:
            return [s for s in states if s.get("entity_id", "").startswith(prefix)]
        return states

    async def get_state(self, entity_id: str) -> dict:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(
                f"{self._base_url}/states/{entity_id}",
                headers=self._headers,
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def call_service(self, domain: str, service: str, payload: dict) -> dict:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{self._base_url}/services/{domain}/{service}",
                headers=self._headers,
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def get_raw(self, path: str) -> dict:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(f"{base}{path}", headers=self._headers)
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def get_text(self, path: str) -> str:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(f"{base}{path}", headers=self._headers)
            resp.raise_for_status()
            return resp.text

    async def post(self, path: str, payload: dict) -> dict:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{base}{path}", headers=self._headers, json=payload
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def delete(self, path: str) -> None:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.delete(f"{base}{path}", headers=self._headers)
            resp.raise_for_status()

    async def get_history(self, entity_id: str, hours: float) -> list[dict]:
        start = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(hours=hours)
        ).isoformat()
        params = urlencode(
            {
                "filter_entity_id": entity_id,
                "minimal_response": "true",
                "no_attributes": "true",
            }
        )
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(
                f"{self._base_url}/history/period/{start}?{params}",
                headers=self._headers,
            )
            resp.raise_for_status()
            data: list[list[dict]] = resp.json()
        # Flatten: the API returns a list-of-lists (one per entity)
        if not data:
            return []
        return data[0] if data else []

    async def get_last_friendly_name(
        self, entity_id: str, days: int = 30
    ) -> str | None:
        """Return the last known friendly_name from recorder history, or None."""
        start = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
        ).isoformat()
        params = urlencode({"filter_entity_id": entity_id})
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(
                f"{self._base_url}/history/period/{start}?{params}",
                headers=self._headers,
            )
            resp.raise_for_status()
            data: list[list[dict]] = resp.json()
        if not data or not data[0]:
            return None
        for entry in reversed(data[0]):
            name = entry.get("attributes", {}).get("friendly_name")
            if name:
                return str(name)
        return None

    async def get_logbook(self, entity_id: str, hours: float) -> list[dict]:
        start = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(hours=hours)
        ).isoformat()
        params = urlencode({"entity": entity_id, "duration": str(int(hours * 3600))})
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(
                f"{self._base_url}/logbook/{start}?{params}",
                headers=self._headers,
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def render_template(self, template: str) -> str:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{self._base_url}/template",
                headers=self._headers,
                json={"template": template},
            )
            resp.raise_for_status()
            return resp.text

    async def get_services(self) -> list[dict]:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(
                f"{self._base_url}/services",
                headers=self._headers,
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def get_config_entry_diagnostics(self, entry_id: str) -> dict:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(
                f"{base}/api/diagnostics/config_entry/{entry_id}",
                headers=self._headers,
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def reload_config_entry(
        self, entry_id: str, stuck_seconds: float = 10.0
    ) -> None:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=stuck_seconds) as client:
            resp = await client.post(
                f"{base}/api/config/config_entries/entry/{entry_id}/reload",
                headers=self._headers,
            )
            resp.raise_for_status()

    async def create_automation(self, unique_id: str, config: dict) -> None:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{base}/api/config/automation/config/{unique_id}",
                headers=self._headers,
                json=config,
            )
            resp.raise_for_status()

    async def delete_automation(self, unique_id: str) -> None:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.delete(
                f"{base}/api/config/automation/config/{unique_id}",
                headers=self._headers,
            )
            resp.raise_for_status()

    async def delete_config_entry(self, entry_id: str) -> None:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.delete(
                f"{base}/api/config/config_entries/entry/{entry_id}",
                headers=self._headers,
            )
            resp.raise_for_status()

    async def start_config_flow(self, handler: str) -> dict:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{base}/api/config/config_entries/flow",
                headers=self._headers,
                json={"handler": handler},
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def submit_config_flow(self, flow_id: str, data: dict) -> dict:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{base}/api/config/config_entries/flow/{flow_id}",
                headers=self._headers,
                json=data,
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def abort_config_flow(self, flow_id: str) -> None:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.delete(
                f"{base}/api/config/config_entries/flow/{flow_id}",
                headers=self._headers,
            )
            resp.raise_for_status()

    async def start_options_flow(self, entry_id: str) -> dict:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{base}/api/config/config_entries/options/flow",
                headers=self._headers,
                json={"handler": entry_id},
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def submit_options_flow(self, flow_id: str, data: dict) -> dict:
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{base}/api/config/config_entries/options/flow/{flow_id}",
                headers=self._headers,
                json=data,
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def start_repair_flow(self, domain: str, issue_id: str) -> dict:
        """POST /api/repairs/issues/fix — start a repair fix flow."""
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{base}/api/repairs/issues/fix",
                headers=self._headers,
                json={"handler": domain, "issue_id": issue_id},
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def submit_repair_flow(self, flow_id: str, data: dict) -> dict:
        """POST /api/repairs/issues/fix/{flow_id} — advance a repair fix flow."""
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{base}/api/repairs/issues/fix/{flow_id}",
                headers=self._headers,
                json=data,
            )
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    async def abort_repair_flow(self, flow_id: str) -> None:
        """DELETE /api/repairs/issues/fix/{flow_id} — abort a repair fix flow."""
        base = self._base_url.removesuffix("/api")
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.delete(
                f"{base}/api/repairs/issues/fix/{flow_id}",
                headers=self._headers,
            )
            resp.raise_for_status()


@dataclass
class HARepairIssue:
    domain: str
    issue_id: str
    severity: str
    issue_key: str
    breaks_in_ha_version: Optional[str]
    translation_key: Optional[str] = None
    data: dict = field(default_factory=dict)


def repair_issue_fingerprint(issue: "HARepairIssue") -> str:
    """Stable sha256 over the issue's identity fields.

    Changes when placeholders, severity, is_fixable, or breaks_in_ha_version
    change — meaning the underlying problem has shifted and re-investigation is
    warranted.  Stays stable across HA restarts (which reassign issue_id UUIDs).
    """
    placeholders = issue.data.get("translation_placeholders") or {}
    payload = {
        "domain": issue.domain,
        "translation_key": issue.translation_key or "",
        "placeholders": json.dumps(sorted(placeholders.items())),
        "severity": issue.severity,
        "is_fixable": str(issue.data.get("is_fixable")),
        "breaks_in_ha_version": issue.breaks_in_ha_version or "",
    }
    raw = json.dumps(payload, sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


async def get_ha_repair_issues(
    ws_client: HAWebSocketClientProtocol,
) -> list[HARepairIssue]:
    """Fetch active repair issues via the HA WebSocket API (repairs/list_issues).

    The REST endpoint /api/repairs/issues does not exist on all HA versions;
    WebSocket is the canonical source for repair data.
    """
    result: list[HARepairIssue] = []
    items = await ws_client.get_repair_issues()
    for item in items:
        domain = item.get("domain", "")
        issue_id = item.get("issue_id", "")
        if not domain or not issue_id:
            continue
        if item.get("ignored"):
            continue
        result.append(
            HARepairIssue(
                domain=domain,
                issue_id=issue_id,
                severity=item.get("severity", "warning"),
                issue_key=f"{domain}/{issue_id}",
                breaks_in_ha_version=item.get("breaks_in_ha_version"),
                translation_key=item.get("translation_key"),
                data=item,
            )
        )
    return result


async def dismiss_ha_repair_issue(
    rest: HARestClientProtocol,
    domain: str,
    issue_id: str,
) -> None:
    """DELETE /api/repairs/issues/{domain}/{issue_id} — dismiss the repair."""
    await rest.delete(f"/api/repairs/issues/{domain}/{issue_id}")


class FakeHARestClient:
    """Test double for HARestClientProtocol."""

    def __init__(
        self,
        states: list[dict] | None = None,
        raw_responses: dict[str, dict] | None = None,
        text_responses: dict[str, str] | None = None,
        history_responses: dict[str, list[dict]] | None = None,
        logbook_responses: dict[str, list[dict]] | None = None,
        template_responses: dict[str, str] | None = None,
        services: list[dict] | None = None,
        diagnostics_responses: dict[str, dict] | None = None,
        flow_responses: dict[str, dict] | None = None,
        friendly_names: dict[str, str] | None = None,
    ) -> None:
        self._states: list[dict] = states or []
        self._raw: dict[str, dict] = raw_responses or {}
        self._text: dict[str, str] = text_responses or {}
        self._history: dict[str, list[dict]] = history_responses or {}
        self._logbook: dict[str, list[dict]] = logbook_responses or {}
        self._templates: dict[str, str] = template_responses or {}
        self._services: list[dict] = services or []
        self._diagnostics: dict[str, dict] = diagnostics_responses or {}
        # flow_responses: keyed "start:<handler>", "submit:<flow_id>",
        # "options_start:<entry_id>", "options_submit:<flow_id>"
        self._flow_responses: dict[str, dict] = flow_responses or {}
        self._friendly_names: dict[str, str] = friendly_names or {}
        self.service_calls: list[tuple[str, str, dict]] = []
        self.deleted: list[str] = []
        self.posted: list[tuple[str, dict]] = []
        self.reloaded: list[str] = []

    async def get_states(self, prefix: str | None = None) -> list[dict]:
        if prefix:
            return [
                s for s in self._states if s.get("entity_id", "").startswith(prefix)
            ]
        return list(self._states)

    async def get_state(self, entity_id: str) -> dict:
        for s in self._states:
            if s.get("entity_id") == entity_id:
                return s
        raise httpx.HTTPStatusError(
            message=f"404 Not Found: {entity_id}",
            request=httpx.Request("GET", f"http://fake/api/states/{entity_id}"),
            response=httpx.Response(404),
        )

    async def call_service(self, domain: str, service: str, payload: dict) -> dict:
        self.service_calls.append((domain, service, payload))
        return {}

    async def get_raw(self, path: str) -> dict:
        return self._raw.get(path, {})

    async def get_text(self, path: str) -> str:
        return self._text.get(path, "")

    async def post(self, path: str, payload: dict) -> dict:
        self.posted.append((path, payload))
        return {}

    async def delete(self, path: str) -> None:
        self.deleted.append(path)

    async def get_history(self, entity_id: str, hours: float) -> list[dict]:
        return list(self._history.get(entity_id, []))

    async def get_last_friendly_name(
        self, entity_id: str, days: int = 30
    ) -> str | None:
        return self._friendly_names.get(entity_id)

    async def get_logbook(self, entity_id: str, hours: float) -> list[dict]:
        return list(self._logbook.get(entity_id, []))

    async def render_template(self, template: str) -> str:
        return self._templates.get(template, "")

    async def get_services(self) -> list[dict]:
        return list(self._services)

    async def get_config_entry_diagnostics(self, entry_id: str) -> dict:
        return dict(self._diagnostics.get(entry_id, {}))

    async def reload_config_entry(
        self, entry_id: str, stuck_seconds: float = 10.0
    ) -> None:
        self.reloaded.append(entry_id)

    async def create_automation(self, unique_id: str, config: dict) -> None:
        self.posted.append((f"/api/config/automation/config/{unique_id}", config))

    async def delete_automation(self, unique_id: str) -> None:
        self.deleted.append(f"/api/config/automation/config/{unique_id}")

    async def start_config_flow(self, handler: str) -> dict:
        self.posted.append(("/api/config/config_entries/flow", {"handler": handler}))
        return self._flow_responses.get(
            f"start:{handler}", {"flow_id": f"flow-{handler}", "type": "form"}
        )

    async def submit_config_flow(self, flow_id: str, data: dict) -> dict:
        self.posted.append((f"/api/config/config_entries/flow/{flow_id}", data))
        return self._flow_responses.get(
            f"submit:{flow_id}",
            {"type": "create_entry", "result": {"entry_id": f"entry-{flow_id}"}},
        )

    async def delete_config_entry(self, entry_id: str) -> None:
        self.deleted.append(f"/api/config/config_entries/entry/{entry_id}")

    async def abort_config_flow(self, flow_id: str) -> None:
        self.deleted.append(f"/api/config/config_entries/flow/{flow_id}")

    async def start_options_flow(self, entry_id: str) -> dict:
        self.posted.append(
            ("/api/config/config_entries/options/flow", {"handler": entry_id})
        )
        return self._flow_responses.get(
            f"options_start:{entry_id}",
            {"flow_id": f"options-flow-{entry_id}", "type": "form"},
        )

    async def submit_options_flow(self, flow_id: str, data: dict) -> dict:
        self.posted.append((f"/api/config/config_entries/options/flow/{flow_id}", data))
        return self._flow_responses.get(
            f"options_submit:{flow_id}", {"type": "create_entry"}
        )

    async def start_repair_flow(self, domain: str, issue_id: str) -> dict:
        self.posted.append(
            ("/api/repairs/issues/fix", {"handler": domain, "issue_id": issue_id})
        )
        return self._flow_responses.get(
            f"repair_start:{domain}:{issue_id}",
            {
                "flow_id": f"repair-flow-{issue_id}",
                "type": "form",
                "step_id": "confirm",
            },
        )

    async def submit_repair_flow(self, flow_id: str, data: dict) -> dict:
        self.posted.append((f"/api/repairs/issues/fix/{flow_id}", data))
        return self._flow_responses.get(
            f"repair_submit:{flow_id}", {"type": "create_entry"}
        )

    async def abort_repair_flow(self, flow_id: str) -> None:
        self.deleted.append(f"/api/repairs/issues/fix/{flow_id}")
