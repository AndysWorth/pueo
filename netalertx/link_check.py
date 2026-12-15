"""Post-update check that Pueo can still talk to the NetAlertX add-on (#1426).

After an approved NetAlertX add-on update, Pueo re-reads the API token from the
add-on's ``app.db`` and calls ``/health`` and ``/devices``.  The add-on restarts
during the update, so the API calls are retried for a while before a step counts
as failed.  Read-only: nothing is written to the add-on or to ``config.yaml``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from utils.core.logging import get_logger

if TYPE_CHECKING:
    from interfaces import SSHClientProtocol

log = get_logger("netalertx.link_check")

_DEFAULT_ATTEMPTS = 6
_DEFAULT_DELAY_SECONDS = 10.0


@dataclass
class NetAlertXLinkCheck:
    """Result of the post-update NetAlertX link check."""

    ok: bool
    failed_step: str = ""  # "token" | "health" | "devices" | ""
    detail: str = ""
    device_count: Optional[int] = None
    token_changed: bool = False
    steps: list[str] = field(default_factory=list)

    def summary(self) -> str:
        """One line for the post-update card and the timeline."""
        if self.ok:
            line = f"Pueo's NetAlertX link OK ({self.device_count} devices)"
            if self.token_changed:
                line += "; the API token changed, update netalertx.api_token"
            return line
        return (
            f"Pueo's NetAlertX link broken at step '{self.failed_step}': "
            f"{self.detail}"
        )

    def as_payload(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "failed_step": self.failed_step,
            "detail": self.detail,
            "device_count": self.device_count,
            "token_changed": self.token_changed,
            "steps": list(self.steps),
        }


async def check_netalertx_link(
    ssh_client: "SSHClientProtocol",
    slug: str,
    api_client: Any,
    configured_token: str = "",
    attempts: int = _DEFAULT_ATTEMPTS,
    delay_seconds: float = _DEFAULT_DELAY_SECONDS,
    _read_token: Optional[Callable[..., Awaitable[str]]] = None,
    _sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> NetAlertXLinkCheck:
    """Re-read the API token, then call ``/health`` and ``/devices``.

    *api_client* is a ``NetAlertXAPIClient`` (or a fake with ``set_token``,
    ``get_about`` and ``get_devices``).  When the token in ``app.db`` is found it
    replaces the client's token for the check; a token that differs from
    *configured_token* is reported but not persisted.
    """
    if _read_token is None:
        from netalertx.token import read_api_token

        _read_token = read_api_token

    steps: list[str] = []
    db_token: Optional[str] = None
    try:
        db_token = await _read_token(ssh_client, slug)
    except Exception as exc:
        log.warning("netalertx_link_token_read_failed", error=str(exc)[:200])
    token = db_token or configured_token
    if not token:
        return NetAlertXLinkCheck(
            ok=False,
            failed_step="token",
            detail="no API token in app.db or config",
            steps=steps,
        )
    steps.append("token")
    token_changed = bool(configured_token) and token != configured_token
    api_client.set_token(token)

    last_error = ""
    for attempt in range(max(1, attempts)):
        if attempt:
            await _sleep(delay_seconds)
        try:
            await api_client.get_about()
            break
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
    else:
        return NetAlertXLinkCheck(
            ok=False,
            failed_step="health",
            detail=last_error,
            token_changed=token_changed,
            steps=steps,
        )
    steps.append("health")

    try:
        devices = await api_client.get_devices()
    except Exception as exc:
        return NetAlertXLinkCheck(
            ok=False,
            failed_step="devices",
            detail=f"{type(exc).__name__}: {str(exc)[:200]}",
            token_changed=token_changed,
            steps=steps,
        )
    steps.append("devices")
    result = NetAlertXLinkCheck(
        ok=True,
        device_count=len(devices),
        token_changed=token_changed,
        steps=steps,
    )
    log.info(
        "netalertx_link_check_ok",
        device_count=result.device_count,
        token_changed=token_changed,
    )
    return result
