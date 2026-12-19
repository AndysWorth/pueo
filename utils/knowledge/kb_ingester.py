"""Federated KB ingestion: selective pull from pueo-kb GitHub repo."""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import subprocess  # nosec B404 — fixed gh commands; repo validated before use
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from interfaces import KnowledgeStoreClientProtocol

_SAFE_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_STATE_FILE = "kb_sync_state.json"


class KbIngestError(Exception):
    pass


@dataclass
class ManifestEntry:
    id: str
    type: str  # "runbook" | "gap"
    path: str
    sha256: str
    state: str = "seed"  # seed | candidate | validated | flagged
    community_stats: dict = field(
        default_factory=dict
    )  # {successes, failures, instances}
    tags: list[str] = field(default_factory=list)
    integrations: list[str] = field(default_factory=lambda: ["all"])
    ha_version_min: Optional[str] = None
    ha_version_max: Optional[str] = None
    added_at: str = ""
    source_seed: str = ""  # local seed filename this entry mirrors (if any)
    signature: Optional[str] = (
        None  # symptom signature (e.g. "repair:*:restart_required")
    )
    version: str = "1"  # integer-string KB seed version for version-preference logic


@dataclass
class CommunityEntry:
    """An atomic runbook entry contributed from the pueo-kb community (C3)."""

    id: str  # federation-stable sha256-based ID matching pueo-kb's entry ID
    signature: str
    kind: str  # decision_rule | pitfall | procedure
    text: str
    tool: Optional[str] = None
    ha_version: Optional[str] = None
    state: str = "candidate"  # candidate | validated


def _ingest_key(entry: ManifestEntry) -> str:
    """Stable key for tracking whether an entry has been ingested at a given state."""
    return f"{entry.id}:{entry.sha256}:{entry.state}"


def _validate_repo(repo: str) -> None:
    if not repo or not _SAFE_REPO.match(repo):
        raise KbIngestError(f"Invalid PUEO_KB_REPO: {repo!r}. Must be 'owner/repo'.")


def _run_gh(args: list[str], timeout: int = 60) -> str:
    result = subprocess.run(  # nosec B603 — cmd is always a hardcoded list
        ["gh"] + args,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    combined = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        raise KbIngestError(f"gh command failed: {combined}")
    return result.stdout.strip()


def _decode_gh_content(raw_json: str) -> str:
    """Decode base64-encoded content from a GitHub API contents response."""
    data = json.loads(raw_json)
    if data.get("encoding") == "base64":
        return base64.b64decode(data["content"].replace("\n", "")).decode("utf-8")
    return data.get("content", "")


def fetch_manifest(repo: str) -> list[ManifestEntry]:
    """Download MANIFEST.json from repo, return parsed entries."""
    _validate_repo(repo)
    raw = _run_gh(["api", f"repos/{repo}/contents/MANIFEST.json"], timeout=30)
    content = _decode_gh_content(raw)
    entries_raw = json.loads(content)
    # Support manifest v2 (dict with manifest_version + runbooks key) and v1 (bare list).
    if isinstance(entries_raw, dict):
        entries_raw = entries_raw.get("runbooks", [])
    elif not isinstance(entries_raw, list):
        raise KbIngestError("MANIFEST.json must be a JSON array or object.")
    entries = []
    for item in entries_raw:
        if not isinstance(item, dict):
            continue
        raw_stats = item.get("community_stats") or {}
        entries.append(
            ManifestEntry(
                id=str(item.get("id", "")),
                type=str(item.get("type", "runbook")),
                path=str(item.get("path", "")),
                sha256=str(item.get("sha256", "")),
                state=str(item.get("state") or "seed"),
                community_stats={
                    "successes": int(raw_stats.get("successes") or 0),
                    "failures": int(raw_stats.get("failures") or 0),
                    "instances": int(raw_stats.get("instances") or 0),
                },
                tags=list(item.get("tags") or []),
                integrations=list(item.get("integrations") or ["all"]),
                ha_version_min=item.get("ha_version_min"),
                ha_version_max=item.get("ha_version_max"),
                added_at=str(item.get("added_at") or ""),
                source_seed=str(item.get("source_seed") or ""),
                signature=item.get("signature") or None,
                version=str(item.get("version") or "1"),
            )
        )
    return entries


def select_relevant_entries(
    entries: list[ManifestEntry],
    integration_profile: list[str],
    ingested_keys: set[str],
    local_seed_filenames: Optional[frozenset[str]] = None,
) -> list[ManifestEntry]:
    """Filter entries relevant to this installation.

    Keeps entries where integrations == ["all"] or intersects with
    integration_profile, and whose ingest key (id:sha256:state) has not been
    ingested yet.  Skips flagged entries and entries that mirror a local seed
    prompt (by source_seed match or id-slug match).
    """
    profile_set = {s.lower() for s in integration_profile}
    seeds = local_seed_filenames or frozenset()
    relevant = []
    for entry in entries:
        if entry.state == "flagged":
            continue
        if entry.sha256 and _ingest_key(entry) in ingested_keys:
            continue
        # Skip entries that duplicate a local seed prompt
        if entry.source_seed and entry.source_seed in seeds:
            continue
        # Fallback: match by id slug (e.g. entry.id == "seed_update_analysis" matches
        # local seed filename "seed_update_analysis.md")
        if not entry.source_seed and seeds:
            entry_slug = entry.id.replace("-", "_")
            if any(entry_slug == fn.removesuffix(".md") for fn in seeds):
                continue
        integrations = [i.lower() for i in entry.integrations]
        if "all" in integrations or bool(set(integrations) & profile_set):
            relevant.append(entry)
    return relevant


def _fetch_file_content(repo: str, path: str) -> str:
    """Fetch a file's text content from the repo via gh api."""
    raw = _run_gh(["api", f"repos/{repo}/contents/{path}"], timeout=30)
    return _decode_gh_content(raw)


def _collection_for_type(entry_type: str) -> str:
    return "strategies"


def _write_kb_seed_to_db(db_path: str, entry: "ManifestEntry", content: str) -> None:
    """Write a KB seed to agent_strategies for exact-signature lookup.

    Uses id prefix ``kb:<entry.id>`` so KB seeds are distinct from local seeds
    (``seed:<filename>``).  The ``version`` column (INTEGER, default 1) allows
    ``_fetch_signature_chunks`` to prefer the higher-version seed.  Best-effort;
    silently skips on any database error (pre-migration or missing table).
    """
    import sqlite3

    version_int = 1
    try:
        version_int = int(entry.version)
    except (ValueError, TypeError):
        pass

    seed_id = f"kb:{entry.id}"
    try:
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO agent_strategies"
                " (id, title, trigger_pattern, approach, runbook_state,"
                "  signature, version, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))"
                " ON CONFLICT(id) DO UPDATE SET"
                "  approach=excluded.approach,"
                "  signature=excluded.signature,"
                "  version=excluded.version",
                (
                    seed_id,
                    entry.id,
                    "",
                    content,
                    entry.state,
                    entry.signature,
                    version_int,
                ),
            )
            conn.commit()
    except Exception:  # nosec B110 — best-effort; table may not exist yet
        pass


def fetch_community_entries(repo: str) -> list[CommunityEntry]:
    """Download MANIFEST.json and return parsed community entry records.

    Reads the ``entries`` list from a v2 manifest (``manifest_version: 2``).
    Skips flagged entries and entries with missing required fields.  Returns an
    empty list for v1 manifests (bare list) or when ``entries`` is absent.
    """
    _validate_repo(repo)
    raw = _run_gh(["api", f"repos/{repo}/contents/MANIFEST.json"], timeout=30)
    content = _decode_gh_content(raw)
    manifest_data = json.loads(content)
    if not isinstance(manifest_data, dict):
        return []
    entries_raw = manifest_data.get("entries", [])
    if not isinstance(entries_raw, list):
        return []
    result: list[CommunityEntry] = []
    for item in entries_raw:
        if not isinstance(item, dict):
            continue
        state = str(item.get("state") or "candidate")
        if state == "flagged":
            continue
        entry_id = str(item.get("id") or "")
        sig = str(item.get("signature") or "")
        kind = str(item.get("kind") or "")
        text = str(item.get("text") or "")
        if not all([entry_id, sig, kind, text]):
            continue
        result.append(
            CommunityEntry(
                id=entry_id,
                signature=sig,
                kind=kind,
                text=text,
                tool=item.get("tool") or None,
                ha_version=item.get("ha_version") or None,
                state=state,
            )
        )
    return result


def ingest_community_entries(entries: list[CommunityEntry], db_path: str) -> int:
    """Write community entries to local ``runbook_entries`` with ``source='community'``.

    Uses the federation-stable entry ID as the primary key — ``INSERT OR IGNORE``
    ensures re-syncing the same entries is idempotent.  Local verification
    reinforces community entries the same way as local learned entries: when
    ``_write_entries`` in ``runbook_distiller`` finds a near-duplicate by text
    overlap, it increments ``success_count`` on the existing community row.

    Returns the number of rows inserted.  Best-effort: silently returns 0 when
    the table or ``source`` column does not yet exist (pre-V50 schema).
    """
    if not entries or not db_path:
        return 0
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    count = 0
    try:
        with sqlite3.connect(db_path) as conn:
            for entry in entries:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO runbook_entries"
                    " (id, signature, kind, text, tool, episode_refs,"
                    "  success_count, failure_count, created_at, updated_at,"
                    "  ha_version, source)"
                    " VALUES (?, ?, ?, ?, ?, '[]', 0, 0, ?, ?, ?, 'community')",
                    (
                        entry.id,
                        entry.signature,
                        entry.kind,
                        entry.text,
                        entry.tool,
                        now,
                        now,
                        entry.ha_version,
                    ),
                )
                if cursor.rowcount:
                    count += 1
            conn.commit()
    except Exception:  # nosec B110 — best-effort; table may not exist or lack source
        return 0
    return count


def download_and_embed(
    entries: list[ManifestEntry],
    repo: str,
    knowledge_store: "KnowledgeStoreClientProtocol",
    db_path: str = "",
) -> tuple[int, set[str]]:
    """Download selected entries and upsert into ChromaDB.

    Returns (count_embedded, new_ingest_keys).  Each key is id:sha256:state so
    callers can detect future state promotions and re-ingest.

    When *db_path* is provided and an entry carries a ``signature``, the KB seed
    is also written to ``agent_strategies`` so ``_fetch_signature_chunks`` can
    return it as an exact-match runbook (G6 fix).  The ``version`` column lets
    the function prefer a newer KB seed over the bundled local copy (G7 fix).
    """
    embedded = 0
    new_keys: set[str] = set()
    for entry in entries:
        try:
            content = _fetch_file_content(repo, entry.path)
        except Exception:  # nosec B112 — skip inaccessible files, continue loop
            continue
        text = content.strip()
        if not text:
            continue
        chunk_id = f"kb_{entry.id}"
        collection = _collection_for_type(entry.type)
        metadata: dict = {
            "source": "pueo_kb",
            "kb_id": entry.id,
            "kb_type": entry.type,
            "kb_state": entry.state,
            "sha256": entry.sha256,
            "tags": ",".join(entry.tags),
            "collection": collection,
            "kb_version": entry.version,
        }
        if entry.signature:
            metadata["signature"] = entry.signature
        if entry.community_stats:
            metadata["community_successes"] = int(
                entry.community_stats.get("successes", 0)
            )
            metadata["community_failures"] = int(
                entry.community_stats.get("failures", 0)
            )
            metadata["community_instances"] = int(
                entry.community_stats.get("instances", 0)
            )
        if entry.ha_version_min:
            metadata["ha_version_min"] = entry.ha_version_min
        if entry.ha_version_max:
            metadata["ha_version_max"] = entry.ha_version_max
        try:
            knowledge_store.upsert(
                collection,
                ids=[chunk_id],
                documents=[text],
                metadatas=[metadata],
            )
            embedded += 1
            if entry.sha256:
                new_keys.add(_ingest_key(entry))
        except Exception:  # nosec B110 — skip embedding failures
            pass
        # Write KB seeds to agent_strategies for exact-match lookup (G6 fix).
        if db_path and entry.signature:
            _write_kb_seed_to_db(db_path, entry, text)
    return embedded, new_keys


def load_sync_state(cache_dir: str) -> dict:
    state_file = Path(cache_dir) / _STATE_FILE
    if state_file.exists():
        try:
            return json.loads(state_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_sync_state(cache_dir: str, state: dict) -> None:
    path = Path(cache_dir)
    path.mkdir(parents=True, exist_ok=True)
    (path / _STATE_FILE).write_text(json.dumps(state, indent=2), encoding="utf-8")


def load_kb_manifest_ids(cache_dir: str) -> set[str]:
    """Return the set of entry ids from the last successful kb sync (or empty set)."""
    state = load_sync_state(cache_dir)
    return set(state.get("all_manifest_ids", []))


def run_kb_sync(
    repo: str,
    cache_dir: str,
    knowledge_store: "KnowledgeStoreClientProtocol",
    integration_profile: Optional[list[str]] = None,
    local_seed_filenames: Optional[frozenset[str]] = None,
    db_path: str = "",
) -> int:
    """Pull manifest, select relevant new/updated entries, download and embed.

    Tracks ingest keys (id:sha256:state) in cache_dir/kb_sync_state.json.
    An entry is re-ingested when its state changes (e.g. candidate → validated),
    because the key encodes state.  Also saves all_manifest_ids so
    prune_strategies can exclude valid kb entries.
    When *db_path* is provided, KB seeds (entries with a ``signature``) are also
    written to ``agent_strategies`` so ``_fetch_signature_chunks`` can exact-match
    them and prefer a newer KB version over the bundled local copy.
    Returns count of newly embedded entries.
    """
    _validate_repo(repo)
    state = load_sync_state(cache_dir)
    ingested_keys: set[str] = set(state.get("ingested_keys", []))

    entries = fetch_manifest(repo)
    all_manifest_ids = {e.id for e in entries}
    relevant = select_relevant_entries(
        entries,
        integration_profile or [],
        ingested_keys,
        local_seed_filenames,
    )
    if not relevant:
        state["all_manifest_ids"] = sorted(all_manifest_ids)
        save_sync_state(cache_dir, state)
        # C3: still ingest community entries even when no runbook seeds changed.
        if db_path:
            _sync_community_entries(repo, db_path)
        return 0

    count, new_keys = download_and_embed(
        relevant, repo, knowledge_store, db_path=db_path
    )
    ingested_keys |= new_keys
    state["ingested_keys"] = sorted(ingested_keys)
    state["all_manifest_ids"] = sorted(all_manifest_ids)
    save_sync_state(cache_dir, state)
    # C3: ingest community atomic entries into runbook_entries.
    if db_path:
        _sync_community_entries(repo, db_path)
    return count


def _sync_community_entries(repo: str, db_path: str) -> None:
    """Fetch community entries from pueo-kb and write them to runbook_entries.

    Best-effort — any error is logged at debug level and swallowed so it cannot
    break the main RAG-refresh flow.
    """
    from utils.core.logging import get_logger

    _log = get_logger(__name__)
    try:
        community = fetch_community_entries(repo)
    except Exception as exc:  # nosec B110
        _log.debug("community_entries_fetch_failed", repo=repo, error=str(exc))
        return
    if not community:
        return
    written = ingest_community_entries(community, db_path)
    if written:
        _log.info("community_entries_ingested", count=written, repo=repo)
