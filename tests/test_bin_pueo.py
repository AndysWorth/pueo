"""Tests for the SSH key check in bin/pueo (#1483), using stubbed commands."""

import os
import pathlib
import re
import subprocess

import pytest

_SCRIPT = pathlib.Path(__file__).parent.parent / "bin" / "pueo"


def _run(tmp_path, *, uname="Darwin", loaded=False, in_keychain=False, sock="/s"):
    """Run _ensure_ssh_key under the script's shell options with fake tools."""
    match = re.search(
        r"^_ensure_ssh_key\(\) \{.*?^\}", _SCRIPT.read_text(), re.M | re.S
    )
    assert match
    state = tmp_path / "loaded"
    if loaded:
        state.touch()
    calls = tmp_path / "calls"
    calls.touch()
    stubs = {
        "uname": f"echo {uname}",
        "ssh-keygen": "echo '256 SHA256:abc me (ED25519)'",
        "ssh-add": (
            f'echo "$*" >> "{calls}"\n'
            f'if [ "$1" = -l ]; then [ -f "{state}" ] && '
            "echo '256 SHA256:abc me (ED25519)' && exit 0; exit 1; fi\n"
            + (f'touch "{state}"' if in_keychain else "exit 1")
        ),
        "python": 'echo "/k/${PUEO_CONFIG:-default}"',
    }
    for name, body in stubs.items():
        path = tmp_path / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "SSH_AUTH_SOCK": sock}
    script = (
        f'set -euo pipefail\nPROJECT_DIR=/p\nPYTHON="{tmp_path}/python"\n'
        f"{match.group(0)}\n_ensure_ssh_key --config my.yaml\n"
        'echo "started ${PUEO_CONFIG:-unset}"\n'
    )
    res = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, timeout=20
    )
    # Startup must always continue, without leaking PUEO_CONFIG.
    assert res.returncode == 0, res.stderr
    assert res.stdout == "started unset\n"
    return res.stderr, calls.read_text().splitlines()


def test_loaded_key_is_left_alone(tmp_path):
    err, calls = _run(tmp_path, loaded=True)
    assert err == ""
    assert calls == ["-l"]


def test_empty_agent_loads_from_keychain(tmp_path):
    err, calls = _run(tmp_path, in_keychain=True)
    assert err == ""
    assert "--apple-load-keychain" in calls


def test_warns_when_key_not_in_keychain(tmp_path):
    err, _ = _run(tmp_path)
    assert "/k/my.yaml is not loaded in the SSH agent" in err
    assert "ssh-add --apple-use-keychain" in err


@pytest.mark.parametrize("kw", [{"uname": "Linux"}, {"sock": ""}])
def test_skipped_without_macos_agent(tmp_path, kw):
    err, calls = _run(tmp_path, **kw)
    assert err == ""
    assert calls == []
