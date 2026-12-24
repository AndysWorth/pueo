"""SSH client implementations: real (asyncssh) and fake (for tests)."""

from __future__ import annotations

import os
import pathlib
import sys
from contextlib import asynccontextmanager
from typing import AsyncIterator

import asyncssh

from config import HA_HOST, HA_USER, SSH_KEY_PATH
from utils.core.logging import get_logger

log = get_logger("pueo")

SSH_KEEPALIVE_INTERVAL = 30  # seconds between keepalive probes
SSH_KEEPALIVE_COUNT_MAX = 3  # probes before declaring the connection dead
SSH_CONNECT_TIMEOUT = 30  # seconds to wait for TCP + SSH handshake


async def _agent_is_empty(agent_path: str) -> bool:
    """True only when the agent answers and holds no keys."""
    try:
        async with asyncssh.connect_agent(agent_path) as agent:
            return not await agent.get_keys()
    except (OSError, asyncssh.Error, ValueError):
        return False


async def explain_permission_denied(
    exc: asyncssh.PermissionDenied, agent_path: str | None, key_path: str
) -> asyncssh.PermissionDenied:
    """Name the real cause when auth failed because the SSH agent is empty.

    macOS empties the agent on reboot, and the server's bare "Permission denied"
    wrongly points at HA's authorized keys (#1483). The exception type is kept so
    existing handlers still match.
    """
    if not agent_path or not await _agent_is_empty(agent_path):
        return exc
    fix = (
        "ssh-add --apple-load-keychain"
        if sys.platform == "darwin"
        else f"ssh-add {key_path}"
    )
    return asyncssh.PermissionDenied(
        f"SSH agent has no keys loaded (run: {fix}). {exc.reason}"
    )


class AsyncSSHClient:  # pragma: no cover
    """Wraps asyncssh behind the SSHClientProtocol interface."""

    def __init__(
        self,
        host: str = HA_HOST,
        user: str = HA_USER,
        key_path: str = SSH_KEY_PATH,
    ) -> None:
        self._host = host
        self._user = user
        self._key_path = key_path

    def _kw(self) -> dict:
        kw: dict = {
            "username": self._user,
            "known_hosts": None,
            "keepalive_interval": SSH_KEEPALIVE_INTERVAL,
            "keepalive_count_max": SSH_KEEPALIVE_COUNT_MAX,
            "connect_timeout": SSH_CONNECT_TIMEOUT,
        }
        agent_sock = os.environ.get("SSH_AUTH_SOCK")
        if agent_sock:
            # Use the SSH agent (handles passphrase-protected keys transparently)
            kw["agent_path"] = agent_sock
        else:
            kw["client_keys"] = [self._key_path]
        return kw

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[asyncssh.SSHClientConnection]:
        kw = self._kw()
        try:
            conn = await asyncssh.connect(self._host, **kw)
        except asyncssh.PermissionDenied as exc:
            raise await explain_permission_denied(
                exc, kw.get("agent_path"), self._key_path
            ) from exc
        async with conn:
            yield conn

    async def read_file(self, path: str) -> str:
        try:
            async with self._connect() as conn:
                async with conn.start_sftp_client() as sftp:
                    async with sftp.open(path, "r") as f:
                        return await f.read()
        except asyncssh.sftp.SFTPNoSuchFile as exc:
            raise FileNotFoundError(path) from exc

    async def listdir(self, path: str) -> list[str]:
        """Return filenames in ``path``, excluding ``.`` and ``..``."""
        try:
            async with self._connect() as conn:
                async with conn.start_sftp_client() as sftp:
                    return list(await sftp.listdir(path))
        except (asyncssh.sftp.SFTPNoSuchFile, asyncssh.SFTPError):
            return []

    async def write_file(self, path: str, content: str) -> None:
        async with self._connect() as conn:
            async with conn.start_sftp_client() as sftp:
                async with sftp.open(path, "w") as f:
                    await f.write(content)

    async def download_file(self, remote_path: str, local_path: str) -> None:
        async with self._connect() as conn:
            async with conn.start_sftp_client() as sftp:
                await sftp.get(remote_path, local_path)

    async def run(self, command: str, check: bool = False) -> tuple[int, str, str]:
        async with self._connect() as conn:
            result = await conn.run(command, check=check)
            exit_code = result.exit_status if result.exit_status is not None else 1
            stdout = result.stdout if isinstance(result.stdout, str) else ""
            stderr = result.stderr if isinstance(result.stderr, str) else ""
            _cmd_prefix = command.split()[0] if command.split() else command
            log.info("ssh_command", command_prefix=_cmd_prefix, exit_code=exit_code)
            import config as _ssh_cfg

            if _ssh_cfg.DEBUG_LEVEL >= 1:
                log.debug("ssh_run", command=command[:100], exit_code=exit_code)
            if _ssh_cfg.DEBUG_LEVEL >= 2:
                log.debug("ssh_run_output", stdout=stdout[:500])
            return exit_code, stdout, stderr

    async def stream_lines(self, command: str) -> AsyncIterator[str]:  # type: ignore[misc]
        async with self._connect() as conn:
            async with conn.create_process(command) as process:
                async for line in process.stdout:
                    yield line


class FakeSSHClient:
    """In-memory SSH client for tests — no real connections made."""

    def __init__(
        self,
        file_contents: dict[str, str] | None = None,
        command_results: dict[str, tuple[int, str, str]] | None = None,
        stream_data: list[str] | None = None,
        stream_error: Exception | None = None,
        download_contents: dict[str, bytes] | None = None,
        download_error: Exception | None = None,
        command_errors: dict[str, Exception] | None = None,
    ) -> None:
        self._file_contents: dict[str, str] = file_contents or {}
        self._command_results: dict[str, tuple[int, str, str]] = command_results or {}
        self._stream_data: list[str] = stream_data or []
        self._stream_error: Exception | None = stream_error
        self._download_contents: dict[str, bytes] = download_contents or {}
        self._download_error: Exception | None = download_error
        self._command_errors: dict[str, Exception] = command_errors or {}
        self.written_files: dict[str, str] = {}
        self.commands_run: list[str] = []
        self.downloaded_files: list[tuple[str, str]] = []

    async def read_file(self, path: str) -> str:
        if path not in self._file_contents:
            raise FileNotFoundError(f"Fake SSH: no file at {path}")
        return self._file_contents[path]

    async def listdir(self, path: str) -> list[str]:
        prefix = path.rstrip("/") + "/"
        names = []
        for p in self._file_contents:
            if p.startswith(prefix):
                rest = p[len(prefix) :]
                if "/" not in rest and rest:
                    names.append(rest)
        return sorted(set(names))

    async def write_file(self, path: str, content: str) -> None:
        self.written_files[path] = content

    async def download_file(self, remote_path: str, local_path: str) -> None:
        self.downloaded_files.append((remote_path, local_path))
        if self._download_error is not None:
            raise self._download_error
        content = self._download_contents.get(remote_path, b"")
        pathlib.Path(local_path).write_bytes(content)

    async def run(self, command: str, check: bool = False) -> tuple[int, str, str]:
        self.commands_run.append(command)
        for pattern, exc in self._command_errors.items():
            if pattern in command:
                raise exc
        for pattern, result in self._command_results.items():
            if pattern in command:
                exit_code, stdout, stderr = result
                if check and exit_code != 0:
                    raise RuntimeError(f"Command failed (exit {exit_code}): {command}")
                return exit_code, stdout, stderr
        return 0, "", ""

    async def stream_lines(self, command: str) -> AsyncIterator[str]:  # type: ignore[misc]
        for line in self._stream_data:
            yield line
        if self._stream_error is not None:
            raise self._stream_error
