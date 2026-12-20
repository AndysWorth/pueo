"""Federated KB contribution: submit reviewed runbooks/cases/gaps to pueo-kb."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess  # nosec B404 — fixed gh/git commands; repo validated before use
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml

_SAFE_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# ── gap severity ──────────────────────────────────────────────────────────────

_SEVERITY_WEIGHTS: dict[str, int] = {"high": 3, "medium": 2, "low": 1}


def _severity_weight(severity: str) -> int:
    return _SEVERITY_WEIGHTS.get(severity, 1)


def _derive_severity(approach: str) -> str:
    """Derive a gap severity level from the approach text's 'Outcome:' line."""
    for line in (approach or "").splitlines():
        lower = line.lower().strip()
        if lower.startswith("outcome:"):
            outcome = lower[len("outcome:") :].strip()
            if outcome in ("failed", "finish_invalid"):
                return "high"
            if outcome in ("stuck", "timeout", "error"):
                return "medium"
            return "low"
    return "low"


# ── federation-stable entry ID ────────────────────────────────────────────────
# Matches pueo-kb's compute_entry_id(text, signature) in scripts/schemas.py so
# contributions from different instances merge by ID, not by overwriting prose.


def _normalize_entry_text(text: str) -> str:
    return " ".join(text.lower().split())


def _compute_federation_id(text: str, signature: str) -> str:
    """Stable cross-instance entry ID: sha256(normalize(text)|signature)[:16]."""
    norm = _normalize_entry_text(text)
    return hashlib.sha256(f"{norm}|{signature}".encode()).hexdigest()[:16]


class KbContributeError(Exception):
    pass


@dataclass
class ContributionFile:
    filename: str
    content: str
    item_id: str
    item_type: str  # "runbook" | "case" | "gap" | "evidence"


# user_prefs key prefix recording which gap content has already been submitted,
# so an unchanged gap is not resent in every contribution PR (#1414).
GAP_CONTRIBUTED_PREFIX = "kb:gap_contributed:"


def gap_contribution_key(gap_file: ContributionFile) -> str:
    """Key for one gap at one content version: ``kb:gap_contributed:<id>:<sha>``."""
    sha = hashlib.sha256(gap_file.content.encode("utf-8")).hexdigest()[:16]
    return f"{GAP_CONTRIBUTED_PREFIX}{gap_file.item_id}:{sha}"


def load_contributed_gap_keys(conn: sqlite3.Connection) -> set[str]:
    """Return every gap contribution key already recorded in ``user_prefs``."""
    rows = conn.execute(
        "SELECT key FROM user_prefs WHERE key LIKE ?",
        (GAP_CONTRIBUTED_PREFIX + "%",),
    ).fetchall()
    return {r[0] for r in rows}


def mark_gaps_contributed(
    conn: sqlite3.Connection, batch: list[ContributionFile], pr_url: str
) -> int:
    """Record each gap file in *batch* as submitted. Returns the count marked."""
    keys = [gap_contribution_key(f) for f in batch if f.item_type == "gap"]
    conn.executemany(
        "INSERT OR REPLACE INTO user_prefs (key, value) VALUES (?, ?)",
        [(k, pr_url) for k in keys],
    )
    conn.commit()
    return len(keys)


def _validate_repo(repo: str) -> None:
    if not repo or not _SAFE_REPO.match(repo):
        raise KbContributeError(
            f"Invalid PUEO_KB_REPO: {repo!r}. Must be 'owner/repo'."
        )


def _run(cmd: list[str], cwd: Optional[str] = None, timeout: int = 60) -> str:
    result = subprocess.run(  # nosec B603 — cmd is always a hardcoded list
        cmd,
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=timeout,
    )
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        raise KbContributeError(
            f"Command failed ({result.returncode}): {' '.join(cmd)}\n{output}"
        )
    return output


def compute_kb_id(signature: str) -> str:
    """'rb_' + first 12 hex chars of SHA-256(signature)."""
    return "rb_" + hashlib.sha256(signature.encode()).hexdigest()[:12]


def _is_federatable(signature: Optional[str]) -> bool:
    """True if signature is present and not a chat: signature."""
    return bool(signature) and not (signature or "").startswith("chat:")


def _anonymize_text(text: str) -> str:
    from utils.repair.anonymizer import Anonymizer

    return Anonymizer().text(text)


def _runbook_to_markdown(runbook: dict, approach_text: str) -> str:
    """Serialize a runbook to markdown with pueo-kb frontmatter format."""
    signature = runbook.get("signature") or runbook.get("runbook_signature")
    kb_id = compute_kb_id(signature) if signature else str(runbook.get("id", "unknown"))
    state = runbook.get("runbook_state") or runbook.get("state", "candidate")

    frontmatter: dict = {
        "id": kb_id,
        "type": "runbook",
        "state": state,
    }
    if signature:
        frontmatter["signature"] = signature
    if runbook.get("tags"):
        frontmatter["tags"] = runbook["tags"]
    if runbook.get("integrations"):
        frontmatter["integrations"] = runbook["integrations"]
    if runbook.get("ha_version_min"):
        frontmatter["ha_version_min"] = runbook["ha_version_min"]
    if runbook.get("contributed_at"):
        frontmatter["contributed_at"] = runbook["contributed_at"]

    # Anonymize title and trigger_pattern before including in the body
    title_raw = runbook.get("title", "")
    title_anon = _anonymize_text(title_raw) if title_raw else ""
    trigger_raw = runbook.get("trigger_pattern", "")
    trigger_anon = _anonymize_text(trigger_raw) if trigger_raw else ""

    fm = yaml.dump(frontmatter, default_flow_style=False, sort_keys=False)
    body = ""
    if title_anon:
        body += f"# {title_anon}\n\n"
    if trigger_anon:
        body += f"Trigger: {trigger_anon}\n\n"
    body += approach_text + "\n"

    return f"---\n{fm}---\n\n{body}"


def prepare_contribution_batch(
    reviewed_runbooks: list[dict],
    gap_reports: Optional[list[dict]] = None,
    candidates: Optional[list[dict]] = None,
    skip_gap_keys: Optional[set[str]] = None,
) -> list[ContributionFile]:
    """Assemble anonymized contribution files ready for submission.

    reviewed_runbooks: validated/seed runbooks (each dict must have at least
        'id', 'approach', and ideally 'signature').
    candidates: candidate runbooks to federate (same shape; state forced to
        'candidate').
    gap_reports: open gap dicts.
    skip_gap_keys: ``gap_contribution_key`` values already submitted; a gap
        whose anonymized content is unchanged since then is left out.
    Returns one ContributionFile per item (runbooks + candidates by kb_id, gaps
    by local id). Runbooks/candidates whose signature is missing or starts with
    'chat:' are skipped.
    """
    files: list[ContributionFile] = []

    def _add_runbook(rb: dict, forced_state: Optional[str] = None) -> None:
        signature = rb.get("signature") or rb.get("runbook_signature")
        if not _is_federatable(signature):
            return
        kb_id = compute_kb_id(signature)  # type: ignore[arg-type]
        slug = kb_id[:48]
        filename = f"runbooks/{slug}.md"
        approach_raw = rb.get("approach", "")
        approach_anon = _anonymize_text(approach_raw)
        rb_copy = dict(rb)
        if forced_state:
            rb_copy["state"] = forced_state
        content = _runbook_to_markdown(rb_copy, approach_anon)
        files.append(
            ContributionFile(
                filename=filename,
                content=content,
                item_id=kb_id,
                item_type="runbook",
            )
        )

    for rb in reviewed_runbooks:
        _add_runbook(rb)

    for rb in candidates or []:
        _add_runbook(rb, forced_state="candidate")

    for gap in gap_reports or []:
        gap_id = str(gap.get("id", "unknown"))
        slug = re.sub(r"[^A-Za-z0-9_-]", "_", gap_id)[:48]
        filename = f"gaps/{slug}.yaml"
        anon_gap = {
            k: _anonymize_text(v) if isinstance(v, str) else v for k, v in gap.items()
        }
        content = yaml.dump(
            anon_gap, default_flow_style=False, sort_keys=False, allow_unicode=True
        )
        gap_file = ContributionFile(
            filename=filename,
            content=content,
            item_id=gap_id,
            item_type="gap",
        )
        if skip_gap_keys and gap_contribution_key(gap_file) in skip_gap_keys:
            continue
        files.append(gap_file)

    return files


def build_evidence(
    conn: sqlite3.Connection,
    instance_id: str,
    pueo_version: str,
    runbook_files: Optional[list[ContributionFile]] = None,
) -> Optional[ContributionFile]:
    """Build the evidence/instance_id.json file from local runbook_usage rows.

    Aggregates successes/failures/episodes per kb_id (computed from signature).
    Skips usage rows with no signature or a chat: signature.
    Returns None if there are no eligible usage rows.
    runbook_files: if provided, the sha256 of each runbook file is used for the
        evidence stats (keyed by kb_id derived from the file's item_id).
    """
    rows = conn.execute(
        "SELECT strategy_id, signature, outcome, episode_id, incident_key "
        "FROM runbook_usage "
        "WHERE signature IS NOT NULL"
    ).fetchall()

    sha256_map: dict[str, str] = {}
    if runbook_files:
        for cf in runbook_files:
            if cf.item_type == "runbook":
                sha256_map[cf.item_id] = hashlib.sha256(cf.content.encode()).hexdigest()

    stats: dict[str, dict] = {}
    # Use incident_key sets for dedup: one count per unique (sig, subject_key, day).
    # Rows with NULL incident_key are chat sessions or pre-V48 unlinked rows; excluded.
    _success_incidents: dict[str, set] = {}
    _failure_incidents: dict[str, set] = {}
    for strategy_id, signature, outcome, episode_id, incident_key in rows:
        if not _is_federatable(signature):
            continue
        if incident_key is None:
            continue
        kb_id = compute_kb_id(signature)
        if kb_id not in stats:
            stats[kb_id] = {
                "sha256": sha256_map.get(kb_id, ""),
                "signature": signature,
                "successes": 0,
                "failures": 0,
                "episodes": [],
            }
            _success_incidents[kb_id] = set()
            _failure_incidents[kb_id] = set()
        if outcome == "success":
            _success_incidents[kb_id].add(incident_key)
        else:
            _failure_incidents[kb_id].add(incident_key)
        if episode_id and episode_id not in stats[kb_id]["episodes"]:
            stats[kb_id]["episodes"].append(episode_id)
    for kb_id in stats:
        stats[kb_id]["successes"] = len(_success_incidents.get(kb_id, set()))
        stats[kb_id]["failures"] = len(_failure_incidents.get(kb_id, set()))

    if not stats:
        return None

    payload = {
        "instance_id": instance_id,
        "pueo_version": pueo_version,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "runbooks": stats,
    }
    content = json.dumps(payload, indent=2) + "\n"
    return ContributionFile(
        filename=f"evidence/{instance_id}.json",
        content=content,
        item_id=instance_id,
        item_type="evidence",
    )


# ── new atomic-entry contribution format (C2a) ───────────────────────────────


def build_entries_payload(conn: sqlite3.Connection) -> list[ContributionFile]:
    """Build contribution files for all live runbook_entries in atomic format.

    Groups entries by signature, writes one ``entries/<family>/<sig>.yaml``
    file per signature.  Chat-session entries (signature starting with
    'chat:') and entries without a signature are skipped.  Entry text is
    anonymized.  The exported ``id`` is the federation-stable ID (not the
    local UUID) so contributions from different instances merge by content.
    """
    rows = conn.execute(
        "SELECT id, signature, kind, text, tool, ha_version "
        "FROM runbook_entries "
        "WHERE retired_at IS NULL AND COALESCE(decayed, 0) = 0 "
        "  AND signature IS NOT NULL"
    ).fetchall()

    # Group by signature, skip chat: and empty signatures.
    by_sig: dict[str, list[dict]] = {}
    for local_id, signature, kind, text, tool, ha_version in rows:
        if not _is_federatable(signature):
            continue
        fed_id = _compute_federation_id(text, signature)
        anon_text = _anonymize_text(text)
        entry: dict = {"id": fed_id, "kind": kind, "text": anon_text}
        if tool:
            entry["tool"] = tool
        if ha_version:
            entry["ha_version"] = ha_version
        by_sig.setdefault(signature, []).append(entry)

    files: list[ContributionFile] = []
    for signature, entries in sorted(by_sig.items()):
        family = signature.split(":")[0]
        sig_slug = re.sub(r"[^A-Za-z0-9_-]", "_", signature)[:64]
        filename = f"entries/{family}/{sig_slug}.yaml"
        payload = {"signature": signature, "entries": entries}
        content = yaml.dump(
            payload, default_flow_style=False, sort_keys=False, allow_unicode=True
        )
        files.append(
            ContributionFile(
                filename=filename,
                content=content,
                item_id=signature,
                item_type="entry",
            )
        )
    return files


def build_evidence_v2(
    conn: sqlite3.Connection,
    instance_id: str,
    pueo_version: str,
    entry_files: Optional[list[ContributionFile]] = None,
) -> Optional[ContributionFile]:
    """Build the v2 evidence file: per-entry incident-level stats.

    For each live runbook_entry, attributes all ``runbook_usage`` incidents
    for the same signature to that entry's federation-stable ID.  Entries
    with NULL or chat: signatures are skipped.  Usage rows with NULL
    incident_key (pre-V48 unlinked rows or chat sessions) are excluded.
    Returns None when there are no eligible rows.
    """
    # Load all live entries: local_id → (fed_id, signature).
    entry_rows = conn.execute(
        "SELECT id, signature, text "
        "FROM runbook_entries "
        "WHERE retired_at IS NULL AND COALESCE(decayed, 0) = 0 "
        "  AND signature IS NOT NULL"
    ).fetchall()

    sig_to_fed_ids: dict[str, list[str]] = {}
    for local_id, signature, text in entry_rows:
        if not _is_federatable(signature):
            continue
        fed_id = _compute_federation_id(text, signature)
        sig_to_fed_ids.setdefault(signature, []).append(fed_id)

    if not sig_to_fed_ids:
        return None

    # Load usage rows with incident_key.
    usage_rows = conn.execute(
        "SELECT signature, outcome, incident_key "
        "FROM runbook_usage "
        "WHERE signature IS NOT NULL AND incident_key IS NOT NULL"
    ).fetchall()

    # Map: fed_id → {incident_key: "success"|"failure"}
    entry_incidents: dict[str, dict[str, str]] = {}
    for signature, outcome, incident_key in usage_rows:
        if not _is_federatable(signature):
            continue
        fed_ids = sig_to_fed_ids.get(signature)
        if not fed_ids:
            continue
        outcome_str = "success" if outcome == "success" else "failure"
        for fed_id in fed_ids:
            entry_incidents.setdefault(fed_id, {})[incident_key] = outcome_str

    if not entry_incidents:
        return None

    payload = {
        "instance_id": instance_id,
        "pueo_version": pueo_version,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "schema_version": 2,
        "entries": {
            fed_id: {"incidents": incidents}
            for fed_id, incidents in sorted(entry_incidents.items())
        },
    }
    content = json.dumps(payload, indent=2) + "\n"
    return ContributionFile(
        filename=f"evidence/{instance_id}.json",
        content=content,
        item_id=instance_id,
        item_type="evidence",
    )


def build_gaps_payload(
    conn: sqlite3.Connection,
    instance_id: str,
) -> Optional[ContributionFile]:
    """Build the gaps/<instance_id>.yaml file from local agent_strategies gap rows.

    Groups gap rows by signature, counts occurrences per signature, and derives
    the worst severity seen for each signature from the gap's approach text.
    Skips chat: signatures and gaps without a signature.
    Returns None when there are no eligible gap rows or when the
    agent_strategies table is absent (e.g. a minimal test DB).
    The exported instance_id is a UUID4 — no hostname or entity IDs.
    All text fields are anonymized before export.
    """
    try:
        rows = conn.execute(
            "SELECT signature, title, trigger_pattern, approach "
            "FROM agent_strategies "
            "WHERE runbook_state = 'gap' AND signature IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        return None

    by_sig: dict[str, dict] = {}
    for signature, title, trigger_pattern, approach in rows:
        if not _is_federatable(signature):
            continue
        severity = _derive_severity(approach or "")
        if signature not in by_sig:
            by_sig[signature] = {
                "signature": signature,
                "title": _anonymize_text(title or ""),
                "trigger_pattern": _anonymize_text(trigger_pattern or ""),
                "approach": _anonymize_text(approach or ""),
                "severity": severity,
                "occurrence_count": 0,
            }
        elif _severity_weight(severity) > _severity_weight(
            by_sig[signature]["severity"]
        ):
            by_sig[signature]["severity"] = severity
        by_sig[signature]["occurrence_count"] += 1

    if not by_sig:
        return None

    gaps = sorted(by_sig.values(), key=lambda g: g["signature"])
    payload = {
        "instance_id": instance_id,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gaps": gaps,
    }
    content = yaml.dump(
        payload, default_flow_style=False, sort_keys=False, allow_unicode=True
    )
    return ContributionFile(
        filename=f"gaps/{instance_id}.yaml",
        content=content,
        item_id=instance_id,
        item_type="gap",
    )


def generate_contribution_payload(
    conn: sqlite3.Connection,
    instance_id: str,
    pueo_version: str,
    kb_contribute: str = "off",
) -> dict:
    """Generate the contribution payload or return a disabled response.

    When *kb_contribute* is ``"off"`` (the default), returns
    ``{"status": "disabled"}``.  When ``"review"``, builds the atomic-entry
    files, evidence v2, and gap data, and returns
    ``{"status": "review", "files": [{"filename": ..., "content": ...}, ...]}``.
    Never instance facts (agent_memory) or chat sessions appear in the payload.
    Does not open a PR — that is handled by C2b.
    """
    if kb_contribute != "review":
        return {
            "status": "disabled",
            "message": "KB contribution is disabled (KB_CONTRIBUTE is not 'review').",
        }

    entry_files = build_entries_payload(conn)
    evidence_file = build_evidence_v2(conn, instance_id, pueo_version, entry_files)
    gaps_file = build_gaps_payload(conn, instance_id)

    all_files: list[ContributionFile] = list(entry_files)
    if evidence_file is not None:
        all_files.append(evidence_file)
    if gaps_file is not None:
        all_files.append(gaps_file)

    return {
        "status": "review",
        "files": [{"filename": f.filename, "content": f.content} for f in all_files],
    }


async def submit_batch(
    batch: list[ContributionFile],
    repo: str,
    branch_prefix: str = "contribute",
) -> str:
    """Submit batch to pueo-kb repo via PR. Returns PR URL."""
    _validate_repo(repo)
    if not batch:
        raise KbContributeError("No files in contribution batch.")
    return await asyncio.to_thread(_submit_blocking, batch, repo, branch_prefix)


def _submit_blocking(
    batch: list[ContributionFile],
    repo: str,
    branch_prefix: str,
) -> str:
    tmpdir = tempfile.mkdtemp(prefix="pueo-kb-")
    try:
        _run(["gh", "repo", "clone", repo, tmpdir, "--", "--depth=1"], timeout=90)

        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        branch = f"{branch_prefix}/{ts}"
        _run(["git", "checkout", "-b", branch], cwd=tmpdir)

        for cfile in batch:
            target = Path(tmpdir) / cfile.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(cfile.content, encoding="utf-8")
            _run(["git", "add", str(target)], cwd=tmpdir)

        type_counts: dict[str, int] = {}
        for cfile in batch:
            type_counts[cfile.item_type] = type_counts.get(cfile.item_type, 0) + 1
        parts = [f"{v} {k}(s)" for k, v in sorted(type_counts.items())]
        summary = ", ".join(parts)

        _run(
            ["git", "commit", "-m", f"Contribute {summary}"],
            cwd=tmpdir,
        )
        _run(["git", "push", "origin", branch], cwd=tmpdir, timeout=90)

        body_lines = [
            "Automated contribution from a Pueo instance.",
            "",
            f"Contains: {summary}",
            "",
            "Files:",
        ]
        body_lines += [f"- {f.filename}" for f in batch]

        pr_url = _run(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                repo,
                "--base",
                "main",
                "--head",
                branch,
                "--title",
                f"Pueo contribution: {summary}",
                "--body",
                "\n".join(body_lines),
            ],
            cwd=tmpdir,
        )
        return pr_url.strip()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
