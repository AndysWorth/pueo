#!/usr/bin/env python3
"""Layer 2 — diagnose + SQLite state memory + pre-repair backup triggering."""

import asyncio
import collections
import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Optional

import config as _config
from config import (
    HA_HOST,
    HA_USER,
    SSH_KEY_PATH,
    CONFIG_REMOTE_PATH,
    DB_PATH,
    SSH_RETRY_ATTEMPTS,
    SSH_RETRY_BASE_DELAY,
    HA_DISK_CRITICAL_GB,
    BACKUP_OFFLOAD_ENABLED,
    BACKUP_LOCAL_DIR,
    BACKUP_RETAIN_ON_HA,
    BACKUP_RETAIN_LOCAL_DAYS,
)
from interfaces import LLMClientProtocol, SSHClientProtocol
from utils.core.logging import (
    get_logger,
    get_correlation_id,
    setup_logging,
    set_correlation_id,
)
from .ha_agent_core import DiagnosticsReport
from utils.agent.config_analysis import analyze_config_locally
from utils.disk.resource import DiskCriticalError, check_disk_not_critical
from utils.core.retry import async_retry, SSH_RETRY_KWARGS
from utils.ha.ssh_client import AsyncSSHClient

log = get_logger("ha_agent_advanced")


# ==========================================
# LOCAL MEMORY LAYER (SQLite)
# ==========================================
def _migrate_v1(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS state_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp INTEGER,
            config_hash TEXT,
            is_valid INTEGER,
            issues_found TEXT,
            action_taken TEXT
        )
    """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS backup_registry (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp INTEGER,
            backup_slug TEXT,
            status TEXT
        )
    """
    )


def _migrate_v2(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "ALTER TABLE state_history ADD COLUMN correlation_id TEXT DEFAULT ''"
    )


def _migrate_v3(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS netalertx_install_state (
            id INTEGER PRIMARY KEY,
            state TEXT,
            correlation_id TEXT,
            timestamp TEXT,
            details_json TEXT
        )
    """
    )


def _migrate_v4(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS netalertx_state (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL UNIQUE,
            value TEXT NOT NULL
        )
    """
    )


def _migrate_v5(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "ALTER TABLE backup_registry ADD COLUMN size_bytes INTEGER NOT NULL DEFAULT 0"
    )
    cursor.execute(
        "ALTER TABLE backup_registry ADD COLUMN location TEXT NOT NULL DEFAULT 'ha'"
    )
    cursor.execute("ALTER TABLE backup_registry ADD COLUMN offloaded_at REAL")
    cursor.execute("ALTER TABLE backup_registry ADD COLUMN deleted_from_ha_at REAL")


def _migrate_v6(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS notification_history (
            notification_id TEXT PRIMARY KEY,
            first_seen_at   REAL,
            last_seen_at    REAL,
            category        TEXT,
            severity        TEXT,
            hitl_sent_at    REAL,
            dismissed_at    REAL,
            dismissed_by    TEXT
        )
        """
    )


def _migrate_v7(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS timeline_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          REAL    NOT NULL,
            level       TEXT    NOT NULL,
            source      TEXT    NOT NULL,
            message     TEXT    NOT NULL,
            detail_json TEXT
        )
        """
    )


def _migrate_v8(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_memory (
            id      INTEGER PRIMARY KEY,
            key     TEXT NOT NULL,
            content TEXT NOT NULL,
            source  TEXT NOT NULL,
            ts      REAL NOT NULL
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_sessions (
            id         INTEGER PRIMARY KEY,
            created_at REAL NOT NULL,
            title      TEXT NOT NULL DEFAULT ''
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_messages (
            id              INTEGER PRIMARY KEY,
            session_id      INTEGER NOT NULL REFERENCES chat_sessions(id),
            role            TEXT NOT NULL,
            content         TEXT NOT NULL,
            tool_calls_json TEXT,
            ts              REAL NOT NULL
        )
        """
    )


def _migrate_v9(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS registered_tools (
            id              INTEGER PRIMARY KEY,
            name            TEXT NOT NULL UNIQUE,
            description     TEXT NOT NULL,
            parameters_json TEXT NOT NULL,
            code            TEXT NOT NULL,
            created_at      REAL NOT NULL
        )
        """
    )


def _migrate_v10(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE notification_history ADD COLUMN ha_created_at REAL")


def _migrate_v11(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE backup_registry ADD COLUMN name TEXT")


def _migrate_v12(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS ha_repair_history (
            issue_key    TEXT PRIMARY KEY,
            first_seen_at REAL NOT NULL,
            hitl_sent_at  REAL,
            resolved_at   REAL,
            dismissed_at  REAL
        )
        """
    )


def _migrate_v13(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE ha_repair_history ADD COLUMN translation_key TEXT")


def _migrate_v14(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS ha_environment_profile (
            id           INTEGER PRIMARY KEY,
            profile_json TEXT NOT NULL,
            last_updated REAL NOT NULL
        )
        """
    )


def _migrate_v15(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE backup_registry ADD COLUMN ha_created_at REAL")


def _migrate_v16(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS cloud_spend (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id   TEXT,
            timestamp     REAL NOT NULL,
            model         TEXT NOT NULL,
            input_tokens  INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            cost_usd      REAL NOT NULL
        )
        """
    )


def _migrate_v17(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS repair_episodes (
            id                  TEXT PRIMARY KEY,
            timestamp           REAL NOT NULL,
            trigger             TEXT NOT NULL,
            symptoms            TEXT NOT NULL,
            tool_sequence       TEXT NOT NULL,
            hypothesis_chain    TEXT NOT NULL,
            fix_applied         TEXT,
            verification_result INTEGER NOT NULL,
            model_used          TEXT NOT NULL,
            escalated           INTEGER NOT NULL,
            duration_seconds    REAL NOT NULL
        )
        """
    )


def _migrate_v18(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS hardware_profile (
            id          INTEGER PRIMARY KEY,
            chip        TEXT    NOT NULL DEFAULT 'Unknown',
            arch        TEXT    NOT NULL DEFAULT 'unknown',
            ram_gb      REAL    NOT NULL DEFAULT 0,
            cpu_cores   INTEGER NOT NULL DEFAULT 0,
            detected_at TEXT    NOT NULL
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS ollama_model_cache (
            model_name     TEXT PRIMARY KEY,
            size_gb        REAL    NOT NULL DEFAULT 0,
            has_tools      INTEGER NOT NULL DEFAULT 0,
            context_length INTEGER NOT NULL DEFAULT 0,
            last_seen_at   TEXT    NOT NULL
        )
        """
    )


def _migrate_v19(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS log_triage_history (
            fingerprint   TEXT PRIMARY KEY,
            first_seen_at REAL NOT NULL,
            last_seen_at  REAL NOT NULL,
            hitl_sent_at  REAL,
            send_count    INTEGER NOT NULL DEFAULT 0
        )
        """
    )


def _migrate_v20(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE repair_episodes ADD COLUMN submitted_at REAL")
    cursor.execute("ALTER TABLE repair_episodes ADD COLUMN pr_url TEXT")


def _migrate_v21(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "ALTER TABLE repair_episodes ADD COLUMN embedded_at REAL DEFAULT NULL"
    )


def _migrate_v22(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS hitl_suppression (
            card_key          TEXT PRIMARY KEY,
            card_type         TEXT NOT NULL DEFAULT '',
            description       TEXT NOT NULL DEFAULT '',
            first_sent_at     REAL NOT NULL DEFAULT 0,
            last_sent_at      REAL NOT NULL DEFAULT 0,
            send_count        INTEGER NOT NULL DEFAULT 1,
            last_action       TEXT,
            last_action_at    REAL,
            rejection_count   INTEGER NOT NULL DEFAULT 0,
            next_allowed_at   REAL,
            known_issue       INTEGER NOT NULL DEFAULT 0,
            known_issue_note  TEXT,
            resolved_at       REAL
        )
        """
    )


def _migrate_v23(cursor: sqlite3.Cursor) -> None:
    # Remove placeholder rows that were never backed by a real HA backup.
    cursor.execute("DELETE FROM backup_registry WHERE backup_slug = 'unknown_slug'")
    # Deduplicate any remaining slugs (keep highest id = most recent insert per slug).
    cursor.execute(
        "DELETE FROM backup_registry"
        " WHERE id NOT IN (SELECT MAX(id) FROM backup_registry GROUP BY backup_slug)"
    )
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_backup_registry_slug"
        " ON backup_registry (backup_slug)"
    )


def _migrate_v24(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS agent_strategies ("
        "id TEXT PRIMARY KEY, "
        "title TEXT NOT NULL, "
        "trigger_pattern TEXT NOT NULL, "
        "approach TEXT NOT NULL, "
        "created_at TEXT NOT NULL"
        ")"
    )


def _migrate_v25(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS llm_calls ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "ts REAL NOT NULL, "
        "episode_id TEXT, "
        "session_id INTEGER, "
        "model TEXT NOT NULL, "
        "provider TEXT NOT NULL, "
        "call_type TEXT NOT NULL, "
        "latency_ms REAL NOT NULL, "
        "ollama_eval_ms REAL, "
        "ollama_load_ms REAL, "
        "input_tokens INTEGER, "
        "output_tokens INTEGER"
        ")"
    )


def _migrate_v26(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS stream_metrics ("
        "loop_name TEXT NOT NULL, "
        "bucket_ts INTEGER NOT NULL, "
        "total_lines INTEGER NOT NULL DEFAULT 0, "
        "match_lines INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (loop_name, bucket_ts)"
        ")"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_stream_metrics_ts "
        "ON stream_metrics(loop_name, bucket_ts)"
    )


def _migrate_v27(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE stream_metrics ADD COLUMN min_line_ts INTEGER")


def _migrate_v28(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS user_prefs "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )


def _migrate_v29(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "ALTER TABLE agent_strategies ADD COLUMN runbook_state TEXT NOT NULL DEFAULT 'candidate'"
    )


def _migrate_v30(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE agent_strategies ADD COLUMN reviewed_at TEXT")
    cursor.execute("ALTER TABLE agent_strategies ADD COLUMN promoted_at TEXT")
    cursor.execute("ALTER TABLE agent_strategies ADD COLUMN contributed_at TEXT")


def _migrate_v31(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE agent_strategies ADD COLUMN kb_pr_url TEXT")


def _migrate_v32(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE chat_sessions ADD COLUMN debug_log_path TEXT")
    cursor.execute("ALTER TABLE repair_episodes ADD COLUMN debug_log_path TEXT")


def _migrate_v33(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """CREATE TABLE IF NOT EXISTS llm_one_shot_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            caller TEXT NOT NULL,
            model TEXT NOT NULL,
            input_summary TEXT,
            output_summary TEXT,
            duration_ms REAL,
            outcome TEXT,
            created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        )"""
    )


def _migrate_v34(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE repair_episodes ADD COLUMN initial_context TEXT")
    cursor.execute("ALTER TABLE repair_episodes ADD COLUMN activity_type TEXT")
    cursor.execute("ALTER TABLE llm_calls ADD COLUMN thinking_text TEXT")


def _migrate_v35(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE agent_strategies ADD COLUMN signature TEXT")
    cursor.execute("ALTER TABLE agent_strategies ADD COLUMN version INTEGER DEFAULT 1")
    cursor.execute("ALTER TABLE agent_strategies ADD COLUMN episode_refs TEXT")
    cursor.execute("ALTER TABLE agent_strategies ADD COLUMN resolved_at TEXT")
    cursor.execute("ALTER TABLE agent_strategies ADD COLUMN resolved_by TEXT")
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS runbook_usage ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "strategy_id TEXT NOT NULL, "
        "episode_id TEXT, "
        "signature TEXT, "
        "outcome TEXT NOT NULL, "
        "created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))"
        ")"
    )


def _migrate_v36(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE agent_strategies ADD COLUMN kb_id TEXT")


def _migrate_v37(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE runbook_usage ADD COLUMN verified_at TEXT")
    cursor.execute("ALTER TABLE runbook_usage ADD COLUMN verification TEXT")


def _migrate_v38(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE backup_registry ADD COLUMN backup_type TEXT")


def _migrate_v39(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS session_outcomes ("
        "  episode_id TEXT PRIMARY KEY,"
        "  signature TEXT,"
        "  session_type TEXT,"
        "  subject_key TEXT,"
        "  conclusion_json TEXT,"
        "  distill_payload_json TEXT,"
        "  created_at TEXT,"
        "  verification TEXT,"
        "  verified_at TEXT,"
        "  verified_by TEXT,"
        "  correction TEXT"
        ")"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_outcomes_subject_key"
        " ON session_outcomes(subject_key)"
    )


def _migrate_v40(cursor: sqlite3.Cursor) -> None:
    cursor.execute("ALTER TABLE agent_memory ADD COLUMN signature TEXT")


def _migrate_v41(cursor: sqlite3.Cursor) -> None:
    # distilled_at: set once distillation reaches a terminal state (no re-distill).
    # card_id: nid of the HITL card the session queued; the sweep holds open cards.
    cursor.execute("ALTER TABLE session_outcomes ADD COLUMN distilled_at TEXT")
    cursor.execute("ALTER TABLE session_outcomes ADD COLUMN card_id TEXT")
    # Pre-V41 code enqueued distillation at verification time, so verified rows
    # were already distilled; without this, startup recovery would redo them once.
    cursor.execute(
        "UPDATE session_outcomes SET distilled_at = verified_at"
        " WHERE verification IN ('success', 'failure') AND verified_at IS NOT NULL"
    )


def _migrate_v42(cursor: sqlite3.Cursor) -> None:
    # Atomic learned-runbook entries (ADR 051): each decision rule, pitfall or
    # procedure note is one row with provenance; agent_strategies.approach for a
    # learned runbook is rendered from the live (retired_at IS NULL) rows.
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS runbook_entries ("
        "  id TEXT PRIMARY KEY,"
        "  signature TEXT NOT NULL,"
        "  kind TEXT NOT NULL,"
        "  text TEXT NOT NULL,"
        "  tool TEXT,"
        "  episode_refs TEXT NOT NULL DEFAULT '[]',"
        "  success_count INTEGER NOT NULL DEFAULT 0,"
        "  failure_count INTEGER NOT NULL DEFAULT 0,"
        "  created_at TEXT NOT NULL,"
        "  updated_at TEXT NOT NULL,"
        "  retired_at TEXT"
        ")"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_runbook_entries_signature"
        " ON runbook_entries(signature)"
    )


def _migrate_v43(cursor: sqlite3.Cursor) -> None:
    # Subject-keyed facts (S3): facts about a specific device/entity follow the
    # subject, not the signature, so a post_restart session sees facts recorded
    # under device:offline:dlna_dmr for the same device.
    cols = {
        row[1] for row in cursor.execute("PRAGMA table_info(agent_memory)").fetchall()
    }
    if "subject_key" not in cols:
        cursor.execute("ALTER TABLE agent_memory ADD COLUMN subject_key TEXT")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_memory_subject_key"
        " ON agent_memory(subject_key)"
    )
    # Backfill: recurrence facts are keyed "fact_<hash>"; the device_id is not
    # stored in the row, so we cannot backfill subject_key from the row alone.
    # New writes set it going forward; old rows remain without it.


def _migrate_v44(cursor: sqlite3.Cursor) -> None:
    # Family-scoped entries (ADR 052): promoted_to tracks which family-pattern
    # entry a concrete subject entry was merged into when a sibling near-dup
    # was found; used for auditability, not for retrieval logic.
    cols = {
        row[1]
        for row in cursor.execute("PRAGMA table_info(runbook_entries)").fetchall()
    }
    if "promoted_to" not in cols:
        cursor.execute("ALTER TABLE runbook_entries ADD COLUMN promoted_to TEXT")


def _migrate_v45(cursor: sqlite3.Cursor) -> None:
    # Trend evidence (ADR 057 S4): one row per resource_poll cycle; pruned after 30 d.
    # Additive — rollback = revert commit; drop or leave the table (V44 code ignores it).
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS resource_samples ("
        "ts REAL PRIMARY KEY, "
        "mem_available_mb REAL, "
        "mem_total_mb REAL, "
        "swap_used_mb REAL, "
        "swap_total_mb REAL, "
        "psi_some_avg300 REAL, "
        "oom_kill_total INTEGER, "
        "disk_free_gb REAL"
        ")"
    )


def _migrate_v46(cursor: sqlite3.Cursor) -> None:
    # S1 fix: record no-card conclusions so poll_for_repairs skips already-investigated
    # issues.  concluded_fp holds the fingerprint at the time of the last no-card
    # conclusion; mark_repair_resolved clears it so the issue is re-investigated if it
    # resolves and returns.  conclusion_key on session_outcomes is used by S3 to dedupe
    # auto-verification.  Both columns are additive — rollback = revert commit.
    existing_repair = {
        row[1]
        for row in cursor.execute("PRAGMA table_info(ha_repair_history)").fetchall()
    }
    if "concluded_fp" not in existing_repair:
        cursor.execute("ALTER TABLE ha_repair_history ADD COLUMN concluded_fp TEXT")
    existing_outcomes = {
        row[1]
        for row in cursor.execute("PRAGMA table_info(session_outcomes)").fetchall()
    }
    if "conclusion_key" not in existing_outcomes:
        cursor.execute("ALTER TABLE session_outcomes ADD COLUMN conclusion_key TEXT")


def _migrate_v47(cursor: sqlite3.Cursor) -> None:
    # Additive columns on hitl_suppression: summary stores the card explanation,
    # card_nid links back to the original card file, and reminders_off lets the user
    # silence the periodic Known Issue reminder without un-suppressing the issue.
    # Rollback: columns are additive; revert the commit and schema_version stays at 47.
    existing = {
        row[1]
        for row in cursor.execute("PRAGMA table_info(hitl_suppression)").fetchall()
    }
    if "summary" not in existing:
        cursor.execute("ALTER TABLE hitl_suppression ADD COLUMN summary TEXT")
    if "card_nid" not in existing:
        cursor.execute("ALTER TABLE hitl_suppression ADD COLUMN card_nid TEXT")
    if "reminders_off" not in existing:
        cursor.execute(
            "ALTER TABLE hitl_suppression"
            " ADD COLUMN reminders_off INTEGER NOT NULL DEFAULT 0"
        )


def _migrate_v48(cursor: sqlite3.Cursor) -> None:
    # Add incident_key to runbook_usage for deduplication by (signature, subject_key,
    # DATE(created_at)).  Without this, the repair-loop bug (ADR T1) inflated the
    # verification signal: 872 rows from 5-7 sensors over 5 days each counted as a
    # separate success, wrongly auto-validating the repair:sensor:* runbook.
    # Backfill via JOIN with session_outcomes; non-chat sessions without a matching
    # session_outcomes row keep incident_key=NULL (excluded from counts).
    # Demote any validated runbook whose incident-deduplicated success count falls
    # below RUNBOOK_VALIDATE_MIN_SUCCESSES (default 3) back to candidate.
    # Rollback: columns are additive; revert the commit and schema_version stays at 48.
    existing_ru = {
        row[1] for row in cursor.execute("PRAGMA table_info(runbook_usage)").fetchall()
    }
    if "incident_key" not in existing_ru:
        cursor.execute("ALTER TABLE runbook_usage ADD COLUMN incident_key VARCHAR")
    # Backfill: set incident_key for rows that have a matching non-chat session_outcomes
    # row.  Chat sessions get NULL (they don't appear in session_outcomes with a
    # session_type that is not 'chat').
    cursor.execute(
        "UPDATE runbook_usage"
        " SET incident_key ="
        "   runbook_usage.signature || '|'"
        "   || COALESCE((SELECT so.subject_key FROM session_outcomes so"
        "       WHERE so.episode_id = runbook_usage.episode_id"
        "         AND so.session_type != 'chat' LIMIT 1), '')"
        "   || '|' || DATE(runbook_usage.created_at)"
        " WHERE runbook_usage.episode_id IS NOT NULL"
        "   AND runbook_usage.episode_id != ''"
        "   AND EXISTS ("
        "       SELECT 1 FROM session_outcomes so"
        "       WHERE so.episode_id = runbook_usage.episode_id"
        "         AND so.session_type != 'chat'"
        "   )"
    )
    # Demote over-validated runbooks: re-count with incident dedup and revert any
    # validated runbook that no longer meets the threshold.
    import config as _cfg  # noqa: PLC0415

    min_s = _cfg.RUNBOOK_VALIDATE_MIN_SUCCESSES
    validated = cursor.execute(
        "SELECT id FROM agent_strategies WHERE runbook_state = 'validated'"
    ).fetchall()
    for (sid,) in validated:
        sig_row = cursor.execute(
            "SELECT signature FROM agent_strategies WHERE id = ?", (sid,)
        ).fetchone()
        if not sig_row:
            continue
        sig = sig_row[0] or ""
        if sig.endswith(":*"):
            prefix = sig[:-1]
            incident_successes = cursor.execute(
                "SELECT COUNT(DISTINCT incident_key) FROM runbook_usage"
                " WHERE signature LIKE ? AND verification = 'success'"
                "   AND incident_key IS NOT NULL",
                (prefix + "%",),
            ).fetchone()[0]
        else:
            incident_successes = cursor.execute(
                "SELECT COUNT(DISTINCT incident_key) FROM runbook_usage"
                " WHERE strategy_id = ? AND verification = 'success'"
                "   AND incident_key IS NOT NULL",
                (sid,),
            ).fetchone()[0]
        if incident_successes < min_s:
            cursor.execute(
                "UPDATE agent_strategies SET runbook_state = 'candidate' WHERE id = ?",
                (sid,),
            )


def _migrate_v49(cursor: sqlite3.Cursor) -> None:
    # Add ha_version and decayed columns to runbook_entries.
    # ha_version records which HA release the entry was learned on, enabling
    # version-aware ranking.  decayed is set to 1 at rag-refresh for entries
    # not reinforced in 90 days (ADR 051, A4), giving them lower rank.
    # Rollback: columns are additive; revert the commit and schema_version stays at 49.
    existing_re = {
        row[1]
        for row in cursor.execute("PRAGMA table_info(runbook_entries)").fetchall()
    }
    if "ha_version" not in existing_re:
        cursor.execute("ALTER TABLE runbook_entries ADD COLUMN ha_version VARCHAR")
    if "decayed" not in existing_re:
        cursor.execute(
            "ALTER TABLE runbook_entries ADD COLUMN decayed INTEGER NOT NULL DEFAULT 0"
        )


def _migrate_v50(cursor: sqlite3.Cursor) -> None:
    # Add source column to runbook_entries to distinguish community entries
    # (ingested from pueo-kb) from locally learned ones (source='local', the default).
    # Locally learned entries keep source='local' via the column default; entries
    # written by kb_ingester.ingest_community_entries get source='community'.
    # Rollback: columns are additive; revert the commit and schema_version stays at 50.
    existing_re = {
        row[1]
        for row in cursor.execute("PRAGMA table_info(runbook_entries)").fetchall()
    }
    if "source" not in existing_re:
        cursor.execute(
            "ALTER TABLE runbook_entries ADD COLUMN source VARCHAR DEFAULT 'local'"
        )


_MIGRATIONS: list[tuple[int, object]] = [
    (1, _migrate_v1),
    (2, _migrate_v2),
    (3, _migrate_v3),
    (4, _migrate_v4),
    (5, _migrate_v5),
    (6, _migrate_v6),
    (7, _migrate_v7),
    (8, _migrate_v8),
    (9, _migrate_v9),
    (10, _migrate_v10),
    (11, _migrate_v11),
    (12, _migrate_v12),
    (13, _migrate_v13),
    (14, _migrate_v14),
    (15, _migrate_v15),
    (16, _migrate_v16),
    (17, _migrate_v17),
    (18, _migrate_v18),
    (19, _migrate_v19),
    (20, _migrate_v20),
    (21, _migrate_v21),
    (22, _migrate_v22),
    (23, _migrate_v23),
    (24, _migrate_v24),
    (25, _migrate_v25),
    (26, _migrate_v26),
    (27, _migrate_v27),
    (28, _migrate_v28),
    (29, _migrate_v29),
    (30, _migrate_v30),
    (31, _migrate_v31),
    (32, _migrate_v32),
    (33, _migrate_v33),
    (34, _migrate_v34),
    (35, _migrate_v35),
    (36, _migrate_v36),
    (37, _migrate_v37),
    (38, _migrate_v38),
    (39, _migrate_v39),
    (40, _migrate_v40),
    (41, _migrate_v41),
    (42, _migrate_v42),
    (43, _migrate_v43),
    (44, _migrate_v44),
    (45, _migrate_v45),
    (46, _migrate_v46),
    (47, _migrate_v47),
    (48, _migrate_v48),
    (49, _migrate_v49),
    (50, _migrate_v50),
]


def init_local_database() -> None:
    """Run any pending schema migrations against the local SQLite database."""
    with sqlite3.connect(DB_PATH) as conn:
        # WAL mode allows concurrent readers during writes, preventing event-loop
        # blocks when dashboard routes read the DB while background threads write.
        conn.execute("PRAGMA journal_mode=WAL")
        cursor = conn.cursor()
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
        )
        row = cursor.execute("SELECT version FROM schema_version").fetchone()
        current: int = row[0] if row else 0
        for version, migration in _MIGRATIONS:  # type: ignore[assignment]
            if version > current:
                migration(cursor)  # type: ignore[operator]
                if current == 0:
                    cursor.execute("INSERT INTO schema_version VALUES (?)", (version,))
                else:
                    cursor.execute("UPDATE schema_version SET version = ?", (version,))
                current = version
        conn.commit()


def store_hardware_profile(
    chip: str, arch: str, ram_gb: float, cpu_cores: int, detected_at: str
) -> None:
    """Persist the local hardware profile to SQLite (replaces any prior row)."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM hardware_profile")
        conn.execute(
            "INSERT INTO hardware_profile (chip, arch, ram_gb, cpu_cores, detected_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (chip, arch, ram_gb, cpu_cores, detected_at),
        )
        conn.commit()


def load_hardware_profile() -> dict:
    """Load the most recently stored hardware profile from SQLite."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT chip, arch, ram_gb, cpu_cores, detected_at FROM hardware_profile LIMIT 1"
        ).fetchone()
    if row is None:
        return {}
    return {
        "chip": row[0],
        "arch": row[1],
        "ram_gb": row[2],
        "cpu_cores": row[3],
        "detected_at": row[4],
    }


def store_model_cache(models: list[dict]) -> None:
    """Upsert Ollama model info into the cache table."""
    with sqlite3.connect(DB_PATH) as conn:
        for m in models:
            conn.execute(
                "INSERT OR REPLACE INTO ollama_model_cache"
                " (model_name, size_gb, has_tools, context_length, last_seen_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    m["name"],
                    m["size_gb"],
                    int(m["has_tools"]),
                    m["context_length"],
                    m["last_seen_at"],
                ),
            )
        conn.commit()


def load_model_cache() -> list[dict]:
    """Load cached Ollama model info from SQLite."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT model_name, size_gb, has_tools, context_length, last_seen_at"
            " FROM ollama_model_cache ORDER BY size_gb DESC"
        ).fetchall()
    return [
        {
            "name": r[0],
            "size_gb": r[1],
            "has_tools": bool(r[2]),
            "context_length": r[3],
            "last_seen_at": r[4],
        }
        for r in rows
    ]


def record_state_memory(
    config_hash: str, is_valid: bool, issues: list, action: str
) -> None:
    """Saves telemetry to prevent the agent from cycling into identical failures."""
    cid = get_correlation_id()
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO state_history"
            " (timestamp, config_hash, is_valid, issues_found, action_taken, correlation_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                int(time.time()),
                config_hash,
                int(is_valid),
                ", ".join(issues),
                action,
                cid,
            ),
        )
        conn.commit()


def record_backup_slug(slug: str, name: str = "") -> None:
    """Registers an active backup point locally before executing a repair strategy."""
    if not slug or slug == "unknown_slug":
        log.warning("record_backup_slug_skipped_invalid", slug=slug)
        return
    backup_name = name or f"Pueo_{time.strftime('%Y-%m-%d_%H%M')}"
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO backup_registry"
            " (timestamp, backup_slug, status, size_bytes, location, name)"
            " VALUES (?, ?, 'ACTIVE', 0, 'ha', ?)",
            (int(time.time()), slug, backup_name),
        )
        conn.commit()


def record_repair_seen(issue_key: str, translation_key: str | None = None) -> bool:
    """Insert or update a repair issue row. Returns True if this is the first sighting."""
    now = time.time()
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        row = cursor.execute(
            "SELECT first_seen_at, resolved_at FROM ha_repair_history WHERE issue_key = ?",
            (issue_key,),
        ).fetchone()
        if row is None:
            cursor.execute(
                "INSERT INTO ha_repair_history (issue_key, first_seen_at, translation_key)"
                " VALUES (?, ?, ?)",
                (issue_key, now, translation_key),
            )
            conn.commit()
            return True
        # Row exists: re-activate if it was previously resolved so the dedup checks
        # (_check_digest_sent, _check_repair_already_sent) can see it again.  A
        # false-reconcile from a transient empty WS response sets resolved_at on
        # digest rows; clearing it here restores normal dedup on the next cycle.
        if row[1] is not None:
            cursor.execute(
                "UPDATE ha_repair_history SET resolved_at = NULL WHERE issue_key = ?",
                (issue_key,),
            )
        if translation_key is not None:
            cursor.execute(
                "UPDATE ha_repair_history SET translation_key = ? WHERE issue_key = ?",
                (translation_key, issue_key),
            )
        conn.commit()
        return False


def mark_repair_hitl_sent(issue_key: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE ha_repair_history SET hitl_sent_at = ? WHERE issue_key = ?",
            (time.time(), issue_key),
        )
        conn.commit()


def mark_repair_resolved(issue_key: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE ha_repair_history SET resolved_at = ?, concluded_fp = NULL"
            " WHERE issue_key = ?",
            (time.time(), issue_key),
        )
        conn.commit()


def mark_repair_concluded(issue_key: str, fp: str) -> None:
    """Record a no-card conclusion fingerprint so poll_for_repairs stays quiet.

    When the issue's fingerprint changes (new severity, placeholders, etc.) the
    next poll sees a different fp and re-queues the investigation.  When the issue
    resolves and comes back, mark_repair_resolved clears concluded_fp.
    """
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE ha_repair_history SET concluded_fp = ? WHERE issue_key = ?",
            (fp, issue_key),
        )
        conn.commit()


SENSOR_STATS_GROUP_FP_PREFIX = "sensor_stats:group_fp:"


def mark_sensor_stats_group_fp(group_key: str, fp: str) -> None:
    """Record the fingerprint a sensor statistics group was last investigated at.

    Kept in ``user_prefs`` rather than ``ha_repair_history.concluded_fp`` because
    ``mark_repair_resolved`` clears ``concluded_fp``. HA deletes and recreates
    statistics issues while a device is unavailable, and the same fingerprint
    coming back must stay quiet (#1435).
    """
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO user_prefs (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (f"{SENSOR_STATS_GROUP_FP_PREFIX}{group_key}", fp),
        )
        conn.commit()


def get_sensor_stats_group_fp(conn: sqlite3.Connection, group_key: str) -> str | None:
    """Return the stored group fingerprint, or None when none was recorded."""
    row = conn.execute(
        "SELECT value FROM user_prefs WHERE key = ?",
        (f"{SENSOR_STATS_GROUP_FP_PREFIX}{group_key}",),
    ).fetchone()
    return row[0] if row else None


def write_session_outcome(
    episode_id: str,
    signature: str,
    session_type: str,
    subject_key: str,
    conclusion_json: str,
    distill_payload_json: str,
    card_id: Optional[str] = None,
    conclusion_key: str = "",
) -> None:
    """Persist a session_outcomes row with verification='pending'.

    Called synchronously from asyncio.to_thread at the end of every AgentLoop session.
    Subject_key is the domain-specific identifier used by system verifiers (e.g. the
    issue_key for repairs, the entity_id for updates).  card_id is the nid of the
    HITL card the session sent, if any; the sweep holds the row while it is open.
    conclusion_key is an opaque string (e.g. "{issue_key}#{fp}") used by S3 to suppress
    repeat auto-verify for sessions that reached the same conclusion (ADR S3).

    A card re-sent under the same nid now carries this session's episode_id, so
    older pending rows for that card can never be answered: they are marked
    'superseded' with their payload cleared (ADR 050).
    """
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with sqlite3.connect(DB_PATH) as conn:
            if card_id:
                superseded = [
                    r[0]
                    for r in conn.execute(
                        "SELECT episode_id FROM session_outcomes"
                        " WHERE card_id = ? AND episode_id != ?"
                        "   AND (verification IS NULL OR verification = 'pending')",
                        (card_id, episode_id),
                    ).fetchall()
                ]
                for ep in superseded:
                    conn.execute(
                        "UPDATE session_outcomes"
                        " SET verification = 'superseded', verified_at = ?,"
                        "     distill_payload_json = NULL"
                        " WHERE episode_id = ?",
                        (now, ep),
                    )
                    try:
                        conn.execute(
                            "UPDATE runbook_usage"
                            " SET verification = 'superseded', outcome = 'superseded',"
                            "     verified_at = ?"
                            " WHERE episode_id = ?"
                            "   AND (verification IS NULL OR verification = ''"
                            "        OR verification = 'pending')",
                            (now, ep),
                        )
                    except sqlite3.OperationalError:  # nosec B110
                        pass
            conn.execute(
                "INSERT OR IGNORE INTO session_outcomes"
                " (episode_id, signature, session_type, subject_key,"
                "  conclusion_json, distill_payload_json, created_at, verification,"
                "  card_id, conclusion_key)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    episode_id,
                    signature,
                    session_type,
                    subject_key,
                    conclusion_json,
                    distill_payload_json,
                    now,
                    card_id,
                    conclusion_key or None,
                ),
            )
            conn.commit()
    except Exception:  # nosec B110
        pass


def is_conclusion_already_verified(signature: str, conclusion_key: str) -> bool:
    """Return True when a session with this (signature, conclusion_key) is verified.

    Used by AgentLoop to suppress repeat auto-verify for sessions that reached
    the same conclusion on the same subject (S3).
    """
    if not conclusion_key:
        return False
    try:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT 1 FROM session_outcomes"
                " WHERE signature = ? AND conclusion_key = ?"
                "   AND verification IN ('success', 'failure')"
                " LIMIT 1",
                (signature, conclusion_key),
            ).fetchone()
            return row is not None
    except Exception:  # nosec B110
        return False


def resolve_session_outcome(
    subject_key: str,
    verification: str,
    by: str,
    correction: "Optional[str]" = None,
) -> None:
    """Mark pending session_outcomes rows for *subject_key* and update runbook_usage.

    - Updates all pending session_outcomes rows for the given subject_key.
    - Updates matching runbook_usage rows by episode_id (not by signature), fixing
      the historical bug where the wrong delimiter was used when reconstructing signatures.
    - Runs _auto_validate_if_eligible for affected strategy_ids.
    - The distillation hook is a no-op until S5 wires it to verification.

    verification should be 'success' or 'failure'.
    by should be 'system' or 'user'.
    """
    if not subject_key:
        return
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with sqlite3.connect(DB_PATH) as conn:
            # Find all pending episode_ids for this subject_key.
            rows = conn.execute(
                "SELECT episode_id FROM session_outcomes"
                " WHERE subject_key = ?"
                "   AND (verification IS NULL OR verification = 'pending')",
                (subject_key,),
            ).fetchall()
            if not rows:
                return
            episode_ids = [r[0] for r in rows]

            # Update session_outcomes.
            for eid in episode_ids:
                conn.execute(
                    "UPDATE session_outcomes"
                    " SET verification = ?, verified_at = ?, verified_by = ?, correction = ?"
                    " WHERE episode_id = ?",
                    (verification, now, by, correction, eid),
                )

            # Update runbook_usage rows that share these episode_ids.
            placeholders = ",".join("?" * len(episode_ids))
            conn.execute(
                f"UPDATE runbook_usage"  # nosec B608
                f" SET verification = ?, outcome = ?, verified_at = ?"
                f" WHERE episode_id IN ({placeholders})"
                f"   AND (verification IS NULL OR verification = '' OR verification = 'pending')",
                [verification, verification, now] + episode_ids,
            )

            conn.commit()

            # Auto-validate candidates that now have enough verified successes.
            import config as _cfg

            min_successes = _cfg.RUNBOOK_VALIDATE_MIN_SUCCESSES
            strategy_rows = conn.execute(
                f"SELECT DISTINCT strategy_id FROM runbook_usage"  # nosec B608
                f" WHERE episode_id IN ({placeholders})",
                episode_ids,
            ).fetchall()
            for (sid,) in strategy_rows:
                _auto_validate_if_eligible_standalone(conn, sid, min_successes)

    except Exception:  # nosec B110
        pass


def resolve_session_outcome_by_episode_id(
    episode_id: str,
    verification: str,
    by: str,
    correction: "Optional[str]" = None,
    knowledge_store: "Optional[object]" = None,
) -> None:
    """Mark a single pending session_outcomes row by episode_id and update runbook_usage.

    Used from card action endpoints where episode_id is known but subject_key is not.
    verification should be 'success' or 'failure'.  by should be 'system' or 'user'.
    No-op when the row is already resolved or does not exist.
    """
    if not episode_id:
        return
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT episode_id FROM session_outcomes"
                " WHERE episode_id = ?"
                "   AND (verification IS NULL OR verification = 'pending')",
                (episode_id,),
            ).fetchone()
            if not row:
                return

            conn.execute(
                "UPDATE session_outcomes"
                " SET verification = ?, verified_at = ?, verified_by = ?, correction = ?"
                " WHERE episode_id = ?",
                (verification, now, by, correction, episode_id),
            )

            conn.execute(
                "UPDATE runbook_usage"
                " SET verification = ?, outcome = ?, verified_at = ?"
                " WHERE episode_id = ?"
                "   AND (verification IS NULL OR verification = '' OR verification = 'pending')",
                [verification, verification, now, episode_id],
            )

            conn.commit()

            import config as _cfg

            min_successes = _cfg.RUNBOOK_VALIDATE_MIN_SUCCESSES
            strategy_rows = conn.execute(
                "SELECT DISTINCT strategy_id FROM runbook_usage WHERE episode_id = ?",
                (episode_id,),
            ).fetchall()
            for (sid,) in strategy_rows:
                _auto_validate_if_eligible_standalone(
                    conn, sid, min_successes, knowledge_store
                )
    except Exception:  # nosec B110
        pass


def _auto_validate_if_eligible_standalone(
    conn: sqlite3.Connection,
    strategy_id: str,
    min_successes: int,
    knowledge_store: "Optional[object]" = None,
) -> None:
    """Promote candidate→validated when success threshold is met with no failures.

    For family-pattern runbooks (signature ends with ':*'), counts verified
    sessions across all sibling signatures matching the prefix (ADR 052).
    When knowledge_store is provided the Chroma entry is synced immediately;
    otherwise sync is deferred to the next RAG refresh.
    """
    import structlog as _sl

    _log = _sl.get_logger()

    row = conn.execute(
        "SELECT runbook_state, signature FROM agent_strategies WHERE id = ?",
        (strategy_id,),
    ).fetchone()
    if not row or row[0] != "candidate":
        return

    sig = row[1] or ""
    if sig.endswith(":*"):
        prefix = sig[:-1]  # "update:addon:"
        success_count = conn.execute(
            "SELECT COUNT(DISTINCT incident_key) FROM runbook_usage"
            " WHERE signature LIKE ? AND verification = 'success'"
            "   AND incident_key IS NOT NULL",
            (prefix + "%",),
        ).fetchone()[0]
        failure_count = conn.execute(
            "SELECT COUNT(DISTINCT incident_key) FROM runbook_usage"
            " WHERE signature LIKE ? AND verification = 'failure'"
            "   AND incident_key IS NOT NULL",
            (prefix + "%",),
        ).fetchone()[0]
    else:
        success_count = conn.execute(
            "SELECT COUNT(DISTINCT incident_key) FROM runbook_usage"
            " WHERE strategy_id = ? AND verification = 'success'"
            "   AND incident_key IS NOT NULL",
            (strategy_id,),
        ).fetchone()[0]
        failure_count = conn.execute(
            "SELECT COUNT(DISTINCT incident_key) FROM runbook_usage"
            " WHERE strategy_id = ? AND verification = 'failure'"
            "   AND incident_key IS NOT NULL",
            (strategy_id,),
        ).fetchone()[0]

    if failure_count >= 2 and success_count == 0:
        _log.warning(
            "runbook_high_failure_rate",
            strategy_id=strategy_id,
            failures=failure_count,
        )
        return

    if success_count >= min_successes and failure_count == 0:
        conn.execute(
            "UPDATE agent_strategies SET runbook_state = 'validated' WHERE id = ?",
            (strategy_id,),
        )
        conn.commit()
        _log.info(
            "runbook_auto_validated",
            strategy_id=strategy_id,
            successes=success_count,
        )
        if knowledge_store is not None:
            try:
                from utils.knowledge.strategy_seeder import sync_strategy_to_chroma

                sync_strategy_to_chroma(strategy_id, DB_PATH, knowledge_store)  # type: ignore[arg-type]
            except Exception:  # nosec B110
                pass


def get_pending_distillation_recoveries() -> list:
    """Return (episode_id, verification) for sessions verified but not yet distilled.

    Called on supervisor startup to re-enqueue distillation WorkItems lost when
    Pueo restarted.  Only returns rows where verified_at IS NOT NULL (confirmed by
    user or system), distill_payload_json IS NOT NULL (payload present),
    distilled_at IS NULL (distillation never reached a terminal state), and
    verification is 'success' or 'failure'.
    """
    try:
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT episode_id, verification FROM session_outcomes"
                " WHERE verified_at IS NOT NULL"
                "   AND distill_payload_json IS NOT NULL"
                "   AND distilled_at IS NULL"
                "   AND verification IN ('success', 'failure')",
            ).fetchall()
        return [(r[0], r[1]) for r in rows]
    except Exception:  # nosec B110
        return []


# Pending sessions older than this become 'unverified' unless their card is still open.
_SWEEP_PENDING_HOURS: float = 48.0
# Hard cap: sessions held by an open card are swept after this many days regardless.
_SWEEP_OPEN_CARD_MAX_DAYS: float = 14.0


def open_card_refs(watch_dir: Optional[str]) -> tuple[set[str], set[str]]:
    """Return (nids, episode_ids) of HITL cards still awaiting user action.

    A card is open while ``<nid>.json`` exists and no ``.approved``, ``.rejected``
    or ``.resolved`` sibling has been written (deferred cards stay open).
    """
    from pathlib import Path as _Path

    nids: set[str] = set()
    episode_ids: set[str] = set()
    if not watch_dir:
        return nids, episode_ids
    d = _Path(watch_dir)
    if not d.is_dir():
        return nids, episode_ids
    for json_file in d.glob("*.json"):
        try:
            data = json.loads(json_file.read_text())
        except Exception:  # nosec B112
            continue
        nid = str(data.get("notification_id") or json_file.stem)
        if any(
            (d / f"{nid}{suffix}").exists()
            for suffix in (".approved", ".rejected", ".resolved")
        ):
            continue
        nids.add(nid)
        ep = (data.get("payload") or {}).get("episode_id")
        if ep:
            episode_ids.add(str(ep))
    return nids, episode_ids


def sweep_stale_pending_usage(watch_dir: Optional[str] = None) -> None:
    """Mark runbook_usage and session_outcomes rows still pending after 48 h as 'unverified'.

    Sessions whose HITL card is still open are held (payload kept) so a later card
    action can still verify and distill them; the hold expires after 14 days.  Swept
    rows have distill_payload_json cleared and are never distilled — an unverified
    session is not evidence of anything (ADR 044).

    watch_dir defaults to config.NOTIFY_WATCH_DIR.
    """
    if watch_dir is None:
        watch_dir = _config.NOTIFY_WATCH_DIR
    now_ts = time.time()
    threshold_iso = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts - _SWEEP_PENDING_HOURS * 3600)
    )
    cap_iso = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ",
        time.gmtime(now_ts - _SWEEP_OPEN_CARD_MAX_DAYS * 86400),
    )
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
    open_nids, open_eps = open_card_refs(watch_dir)
    try:
        with sqlite3.connect(DB_PATH) as conn:
            stale = conn.execute(
                "SELECT episode_id, card_id, created_at, subject_key FROM session_outcomes"
                " WHERE (verification IS NULL OR verification = 'pending')"
                "   AND created_at < ?",
                (threshold_iso,),
            ).fetchall()
            # Build held_subjects from ALL pending session_outcomes rows — not just
            # stale ones — so re-analysis that created a newer (non-stale) episode
            # with an open card still protects older rows for the same subject_key.
            all_pending = conn.execute(
                "SELECT episode_id, card_id, subject_key FROM session_outcomes"
                " WHERE (verification IS NULL OR verification = 'pending')"
                "   AND created_at >= ?",
                (cap_iso,),
            ).fetchall()
            held_subjects: set = set()
            for ep, card_id, subject_key in all_pending:
                if card_id in open_nids or ep in open_eps:
                    if subject_key:
                        held_subjects.add(subject_key)
            for ep, card_id, created_at, subject_key in stale:
                if created_at >= cap_iso and (card_id in open_nids or ep in open_eps):
                    if subject_key:
                        held_subjects.add(subject_key)
            held = {
                ep
                for ep, card_id, created_at, subject_key in stale
                if created_at >= cap_iso
                and (
                    card_id in open_nids
                    or ep in open_eps
                    or (subject_key and subject_key in held_subjects)
                )
            }
            to_sweep = [ep for ep, _, _, _ in stale if ep not in held]
            for ep in to_sweep:
                conn.execute(
                    "UPDATE session_outcomes"
                    " SET verification = 'unverified', verified_at = ?,"
                    "     distill_payload_json = NULL"
                    " WHERE episode_id = ?",
                    (now, ep),
                )
            usage_rows = conn.execute(
                "SELECT id, episode_id FROM runbook_usage"
                " WHERE (verification IS NULL OR verification = ''"
                "        OR verification = 'pending')"
                "   AND created_at < ?",
                (threshold_iso,),
            ).fetchall()
            for row_id, ep in usage_rows:
                if ep in held:
                    continue
                conn.execute(
                    "UPDATE runbook_usage"
                    " SET verification = 'unverified', outcome = 'unverified',"
                    "     verified_at = ?"
                    " WHERE id = ?",
                    (now, row_id),
                )
            conn.commit()
    except Exception:  # nosec B110
        pass


def record_log_triage_seen(
    conn: sqlite3.Connection, fingerprint: str, now: float
) -> None:
    """Upsert a log triage fingerprint — insert on first sighting, update last_seen_at on repeat."""
    row = conn.execute(
        "SELECT first_seen_at FROM log_triage_history WHERE fingerprint = ?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO log_triage_history (fingerprint, first_seen_at, last_seen_at)"
            " VALUES (?, ?, ?)",
            (fingerprint, now, now),
        )
    else:
        conn.execute(
            "UPDATE log_triage_history SET last_seen_at = ? WHERE fingerprint = ?",
            (now, fingerprint),
        )
    conn.commit()


def should_send_log_triage_hitl(
    conn: sqlite3.Connection, fingerprint: str, cooldown_hours: int
) -> bool:
    """Return True if a log triage approval card should be sent for this fingerprint.

    Returns False when:
    - A card was sent within the cooldown window (time-based gate), OR
    - A card is currently pending user action in hitl_suppression (queue-state gate).
    The queue-state check prevents re-fire while the user hasn't acted, regardless of cooldown.
    """
    import time as _time

    row = conn.execute(
        "SELECT hitl_sent_at FROM log_triage_history WHERE fingerprint = ?",
        (fingerprint,),
    ).fetchone()
    if row is None:
        return True
    if row[0] is None:
        return True
    if row[0] >= _time.time() - cooldown_hours * 3600:
        return False
    # Cooldown elapsed — also check if a card is still pending in the approval queue.
    card_key = f"log_triage:{fingerprint}"
    sup_row = conn.execute(
        "SELECT send_count, last_action, resolved_at FROM hitl_suppression WHERE card_key = ?",
        (card_key,),
    ).fetchone()
    if sup_row is not None:
        send_count, last_action, resolved_at = sup_row
        if send_count > 0 and last_action is None and resolved_at is None:
            return False  # Card is pending; do not re-fire until user acts.
    return True


def mark_log_triage_hitl_sent(
    conn: sqlite3.Connection,
    fingerprint: str,
    now: float,
    description: str = "",
) -> None:
    """Record that an approval card was sent for this fingerprint.

    Updates both log_triage_history (cooldown tracking) and hitl_suppression
    (queue-state tracking) so the pending-state dedup check in
    should_send_log_triage_hitl() works correctly.
    """
    conn.execute(
        "UPDATE log_triage_history"
        " SET hitl_sent_at = ?, send_count = send_count + 1"
        " WHERE fingerprint = ?",
        (now, fingerprint),
    )
    conn.commit()
    # Register in hitl_suppression so the queue-pending check in
    # should_send_log_triage_hitl() can block cooldown-elapsed re-fires.
    from utils.hitl.hitl_tracker import mark_card_sent

    desc = description[:100] if description else f"Log triage: {fingerprint}"
    mark_card_sent(
        conn,
        f"log_triage:{fingerprint}",
        "log_triage",
        desc,
    )


def is_reboot_required_active() -> bool:
    """True when ha_repair_history has an unresolved reboot repair with a sent approval card.

    Matches on translation_key containing 'reboot' — HA uses UUID issue_ids so there is no
    stable issue_id string to match against.
    """
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM ha_repair_history"
            " WHERE translation_key LIKE '%reboot%'"
            " AND hitl_sent_at IS NOT NULL AND resolved_at IS NULL",
        ).fetchone()
    return row is not None


def _parse_backup_list(output: str) -> list[dict]:
    """Parse JSON from `ha backups list --raw-json`.

    Returns list of {slug, size_bytes, name, ha_created_at, backup_type}.
    backup_type is "full", "partial", or "" when absent from the JSON.
    """
    from datetime import datetime

    def _parse_date(date_str: str) -> Optional[float]:
        if not date_str:
            return None
        try:
            dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
            return dt.timestamp()
        except (ValueError, TypeError):
            return None

    try:
        data = json.loads(output)
        backups = data.get("data", {}).get("backups", [])
        return [
            {
                "slug": b["slug"],
                "size_bytes": b.get("size_bytes", 0),
                "name": b.get("name", ""),
                "ha_created_at": _parse_date(b.get("date", "")),
                "backup_type": b.get("type", ""),
            }
            for b in backups
            if "slug" in b
        ]
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as exc:
        log.error("backup_list_parse_failed", error=str(exc))
        return []


async def list_ha_backups(
    ssh_client: Optional[SSHClientProtocol] = None,
) -> list[dict]:
    """Run `ha backups list --raw-json` via SSH. Raises on SSH error."""
    client = ssh_client or AsyncSSHClient(HA_HOST, HA_USER, SSH_KEY_PATH)
    _, stdout, _ = await client.run("ha backups list --raw-json", check=False)
    return _parse_backup_list(stdout)


async def reconcile_backup_inventory(
    ssh_client: Optional[SSHClientProtocol] = None,
) -> tuple[int, int]:
    """Compare HA backup list against SQLite.

    Inserts HA-only slugs; marks active slugs no longer on HA as deleted.
    Returns (added_count, marked_deleted_count).
    """
    try:
        ha_backups = await list_ha_backups(ssh_client=ssh_client)
    except Exception as e:
        log.warning("backup_reconcile_skipped", error=str(e))
        return 0, 0

    ha_slugs = {
        b["slug"]: {
            "size_bytes": b["size_bytes"],
            "name": b.get("name", ""),
            "ha_created_at": b.get("ha_created_at"),
            "backup_type": b.get("backup_type", ""),
        }
        for b in ha_backups
    }

    added = 0
    marked_deleted = 0
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        db_slugs_all = {
            row[0]
            for row in cursor.execute(
                "SELECT backup_slug FROM backup_registry"
            ).fetchall()
        }
        # Only slugs not yet intentionally deleted from HA — candidates for orphan detection
        db_slugs_active = {
            row[0]
            for row in cursor.execute(
                "SELECT backup_slug FROM backup_registry WHERE deleted_from_ha_at IS NULL"
            ).fetchall()
        }

        for slug, info in ha_slugs.items():
            size_bytes = info["size_bytes"]
            ha_name = info["name"]
            ha_created_at = info["ha_created_at"]
            backup_type = info["backup_type"]
            if slug not in db_slugs_all:
                log.info("backup_inventory_add", slug=slug, size_bytes=size_bytes)
                cursor.execute(
                    "INSERT INTO backup_registry"
                    " (timestamp, backup_slug, status, size_bytes, location, name,"
                    "  ha_created_at, backup_type)"
                    " VALUES (?, ?, 'ACTIVE', ?, 'ha', ?, ?, ?)",
                    (
                        int(time.time()),
                        slug,
                        size_bytes,
                        ha_name,
                        ha_created_at,
                        backup_type,
                    ),
                )
                added += 1
            else:
                # Back-fill size_bytes, name, ha_created_at, and backup_type for rows with missing data
                cursor.execute(
                    "UPDATE backup_registry"
                    " SET size_bytes = CASE WHEN size_bytes = 0 THEN ? ELSE size_bytes END,"
                    "     name = CASE WHEN name IS NULL OR name = '' THEN ? ELSE name END,"
                    "     ha_created_at = CASE WHEN ha_created_at IS NULL THEN ? ELSE ha_created_at END,"
                    "     backup_type = CASE WHEN backup_type IS NULL OR backup_type = '' THEN ? ELSE backup_type END"
                    " WHERE backup_slug = ?",
                    (size_bytes, ha_name, ha_created_at, backup_type, slug),
                )

        for slug in db_slugs_active:
            if slug not in ha_slugs:
                # Backup is gone from HA (manually deleted or purged outside Pueo)
                log.warning("backup_inventory_orphaned", slug=slug)
                cursor.execute(
                    "UPDATE backup_registry SET deleted_from_ha_at = ?"
                    " WHERE backup_slug = ? AND deleted_from_ha_at IS NULL",
                    (time.time(), slug),
                )
                marked_deleted += 1

        conn.commit()
    return added, marked_deleted


# ==========================================
# REMOTE INFRASTRUCTURE & BACKUP TOOLS
# ==========================================
@async_retry(**SSH_RETRY_KWARGS)
async def fetch_remote_config(
    ssh_client: Optional[SSHClientProtocol] = None,
) -> tuple[str, str]:
    """Reads remote config into memory and generates a lookup hash."""
    client = ssh_client or AsyncSSHClient(HA_HOST, HA_USER, SSH_KEY_PATH)
    try:
        content = await client.read_file(CONFIG_REMOTE_PATH)
        config_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        log.info("config_fetched", host=HA_HOST, hash_prefix=config_hash[:12])
        return content, config_hash
    except Exception as e:
        log.error("ssh_fetch_failed", host=HA_HOST, error=str(e))
        raise


def _extract_backup_slug(output: str) -> Optional[str]:
    for line in output.split("\n"):
        if "slug:" in line.lower():
            return line.split(":")[-1].strip().strip('"')
    return None


class BackupRateLimitError(RuntimeError):
    """Raised when execute_remote_backup would exceed BACKUP_MAX_PER_HOUR."""


# Tracks creation timestamps of backups made by this process, for the rate check.
# Complements the DB check which only sees synced rows.
_recent_backup_times: collections.deque = collections.deque()


def _reset_recent_backup_times() -> None:
    """Clear the in-process backup time deque (test helper)."""
    _recent_backup_times.clear()


def _count_recent_db_backups(cutoff: float) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM backup_registry"
            " WHERE name LIKE 'Pueo_%' AND ha_created_at > ?",
            (cutoff,),
        ).fetchone()
    return row[0] if row else 0


@async_retry(**SSH_RETRY_KWARGS)
async def execute_remote_backup(
    ssh_client: Optional[SSHClientProtocol] = None,
) -> str:
    """Triggers Home Assistant's native backup CLI engine over SSH. Returns backup identifier slug."""
    check_disk_not_critical(HA_DISK_CRITICAL_GB)

    now = time.time()
    cutoff = now - 3600.0
    db_count = await asyncio.to_thread(_count_recent_db_backups, cutoff)
    while _recent_backup_times and _recent_backup_times[0] < cutoff:
        _recent_backup_times.popleft()
    total = max(db_count, len(_recent_backup_times))
    if total >= _config.BACKUP_MAX_PER_HOUR:
        from utils.core.timeline import write_timeline_event

        write_timeline_event(
            "ERROR",
            "backup",
            f"Backup rate limit reached: {total} backups in last hour"
            f" (limit {_config.BACKUP_MAX_PER_HOUR})",
        )
        log.error(
            "backup_rate_limited",
            db_count=db_count,
            inprocess_count=len(_recent_backup_times),
            limit=_config.BACKUP_MAX_PER_HOUR,
        )
        raise BackupRateLimitError(
            f"backup rate limit: {total} Pueo backups in last hour"
            f" (cap {_config.BACKUP_MAX_PER_HOUR})"
        )

    log.info("backup_trigger_start")
    client = ssh_client or AsyncSSHClient(HA_HOST, HA_USER, SSH_KEY_PATH)
    try:
        ts = time.strftime("%Y-%m-%d_%H%M")
        exit_code, stdout, stderr = await client.run(
            f'ha backup new --name "Pueo_{ts}"', check=True
        )
        slug = _extract_backup_slug(stdout.strip())
        if slug is None:
            raise RuntimeError(
                f"ha backup new succeeded (exit 0) but output contained no slug line. "
                f"stdout={stdout!r}"
            )
        _recent_backup_times.append(time.time())
        log.info("backup_created", slug=slug)
        return slug
    except Exception as e:
        log.critical("backup_failed", error=str(e))
        log.critical("backup_aborted_no_writes_will_proceed")
        raise


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_SLUG_RE = re.compile(r"^[0-9a-f]+$")


async def _resolve_backup_remote_path(
    slug: str, client: SSHClientProtocol
) -> Optional[str]:
    """Return the actual remote /backup/<filename>.tar for slug, or None if not found.

    HA names backups with descriptive filenames (not {slug}.tar), so the fast direct-path
    check almost always misses. The fallback scans each archive's embedded backup.json for
    a matching slug — reliable but O(n) in archive count.
    """
    if not _SLUG_RE.match(slug):
        log.warning("backup_offload_slug_invalid", slug=slug)
        return None
    direct = f"/backup/{slug}.tar"
    _, stdout, _ = await client.run(f"[ -f {direct} ] && echo found", check=False)
    if "found" in stdout:
        log.debug("backup_path_resolved_direct", slug=slug, path=direct)
        return direct
    log.debug("backup_path_scan_start", slug=slug)
    _, stdout, _ = await client.run(
        "for f in /backup/*.tar; do "
        f's=$(tar -xOf "$f" ./backup.json 2>/dev/null '
        '| grep -o \'"slug":"[^"]*"\' | head -1 '
        '| sed \'s/.*"slug":"//;s/".*//\'); '
        f'[ "$s" = "{slug}" ] && echo "$f" && break; '
        "done",
        check=False,
    )
    path = stdout.strip()
    if path:
        log.debug("backup_path_resolved_scan", slug=slug, path=path)
        return path
    log.warning("backup_path_not_found", slug=slug)
    return None


async def offload_backup_to_local(
    slug: str,
    ssh_client: Optional[SSHClientProtocol] = None,
) -> bool:
    """SFTP-pull a backup tar to BACKUP_LOCAL_DIR, SHA-256 verify, update location.

    Resolves the actual remote filename (HA auto-backups use descriptive names, not
    {slug}.tar). Returns True on success, False on any failure.
    """
    if not BACKUP_OFFLOAD_ENABLED:
        return True
    client = ssh_client or AsyncSSHClient(HA_HOST, HA_USER, SSH_KEY_PATH)
    try:
        remote_path = await _resolve_backup_remote_path(slug, client)
        if remote_path is None:
            log.warning("backup_offload_no_path", slug=slug)
            return False
        local_dir = Path(BACKUP_LOCAL_DIR)
        local_dir.mkdir(parents=True, exist_ok=True)
        local_path = local_dir / f"{slug}.tar"
        await client.download_file(remote_path, str(local_path))
        # Hash in a thread: multi-GB tars block the event loop otherwise (#769).
        local_hash = await asyncio.to_thread(_sha256_file, local_path)
        _, stdout, _ = await client.run(f"sha256sum {remote_path}", check=False)
        remote_hash = stdout.strip().split()[0] if stdout.strip() else None
        if remote_hash and remote_hash != local_hash:
            local_path.unlink(missing_ok=True)
            log.warning(
                "backup_offload_checksum_mismatch",
                slug=slug,
                local_hash=local_hash,
                remote_hash=remote_hash,
            )
            return False
        local_size = local_path.stat().st_size
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE backup_registry"
                " SET location = 'both', offloaded_at = ?, size_bytes = ?"
                " WHERE backup_slug = ?",
                (time.time(), local_size, slug),
            )
            conn.commit()
        log.info("backup_offloaded", slug=slug, local_path=str(local_path))
        return True
    except Exception as e:
        log.warning("backup_offload_failed", slug=slug, error=str(e))
        return False


async def enforce_ha_retention(
    ssh_client: Optional[SSHClientProtocol] = None,
    force_critical: bool = False,
) -> int:
    """Delete oldest HA backups beyond BACKUP_RETAIN_ON_HA; only slugs confirmed location='both'.

    When force_critical=True (disk is at critical threshold), the effective floor drops to 1
    so confirmed-offloaded backups are cleared even when total count equals the normal minimum.
    The single newest slug is always protected regardless of force_critical.

    Returns the number of backups successfully deleted from HA.
    """
    with sqlite3.connect(DB_PATH) as conn:
        ha_rows = conn.execute(
            "SELECT backup_slug FROM backup_registry"
            " WHERE deleted_from_ha_at IS NULL ORDER BY timestamp DESC"
        ).fetchall()

    ha_count = len(ha_rows)
    effective_floor = 1 if force_critical else BACKUP_RETAIN_ON_HA
    if ha_count <= effective_floor:
        return 0

    most_recent_slug = ha_rows[0][0]
    to_delete_count = ha_count - effective_floor

    # Also protect the newest full backup so the Supervisor's no_current_backup
    # health check is never triggered by Pueo's own retention.
    with sqlite3.connect(DB_PATH) as conn:
        full_row = conn.execute(
            "SELECT backup_slug FROM backup_registry"
            " WHERE deleted_from_ha_at IS NULL AND backup_type = 'full'"
            " ORDER BY timestamp DESC LIMIT 1"
        ).fetchone()
    newest_full_slug = full_row[0] if full_row else None

    protected = {most_recent_slug}
    if newest_full_slug:
        protected.add(newest_full_slug)

    with sqlite3.connect(DB_PATH) as conn:
        placeholders = ",".join("?" * len(protected))
        _q = (
            "SELECT backup_slug FROM backup_registry"
            " WHERE deleted_from_ha_at IS NULL AND location = 'both'"
            f" AND backup_slug NOT IN ({placeholders}) ORDER BY timestamp ASC"  # nosec B608
        )
        candidates = conn.execute(_q, tuple(protected)).fetchall()

    to_delete = [r[0] for r in candidates[:to_delete_count]]
    client = ssh_client or AsyncSSHClient(HA_HOST, HA_USER, SSH_KEY_PATH)
    purged = 0
    for slug in to_delete:
        try:
            await client.run(f"ha backups remove {slug}", check=True)
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    "UPDATE backup_registry SET deleted_from_ha_at = ? WHERE backup_slug = ?",
                    (time.time(), slug),
                )
                conn.commit()
            log.info("backup_deleted_from_ha", slug=slug)
            purged += 1
        except Exception as e:
            log.warning("backup_delete_ha_failed", slug=slug, error=str(e))
    return purged


async def offload_pending_backups(
    ssh_client: Optional[SSHClientProtocol] = None,
) -> None:
    """Offload any HA-only backups to local storage, then enforce retention.

    Called at startup after reconcile so pre-existing HA backups get pulled
    and old ones are cleaned from HA once confirmed local.
    """
    with sqlite3.connect(DB_PATH) as conn:
        pending = conn.execute(
            "SELECT backup_slug FROM backup_registry"
            " WHERE location = 'ha' AND offloaded_at IS NULL"
            " AND deleted_from_ha_at IS NULL"
            " AND backup_slug NOT LIKE 'unknown%'"
        ).fetchall()

    slugs = [r[0] for r in pending]
    if not slugs:
        return

    log.info("backup_offload_pending_start", count=len(slugs))
    for slug in slugs:
        offloaded = await offload_backup_to_local(slug, ssh_client=ssh_client)
        if not offloaded:
            log.warning("backup_offload_pending_failed", slug=slug)

    from utils.disk.resource import get_resource_status

    _status = get_resource_status()
    await enforce_ha_retention(
        ssh_client=ssh_client,
        force_critical=_status is not None and _status.disk_critical,
    )
    purge_local_backups()


def purge_local_backups() -> None:
    """Delete local .tar copies older than BACKUP_RETAIN_LOCAL_DAYS; update inventory."""
    local_dir = Path(BACKUP_LOCAL_DIR)
    if not local_dir.exists():
        return
    cutoff = time.time() - (BACKUP_RETAIN_LOCAL_DAYS * 86400)

    with sqlite3.connect(DB_PATH) as conn:
        newest = conn.execute(
            "SELECT backup_slug FROM backup_registry"
            " WHERE offloaded_at IS NOT NULL ORDER BY offloaded_at DESC LIMIT 1"
        ).fetchone()
        newest_slug = newest[0] if newest else None

        if newest_slug:
            rows = conn.execute(
                "SELECT backup_slug, deleted_from_ha_at FROM backup_registry"
                " WHERE offloaded_at IS NOT NULL AND offloaded_at < ?"
                " AND backup_slug != ?",
                (cutoff, newest_slug),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT backup_slug, deleted_from_ha_at FROM backup_registry"
                " WHERE offloaded_at IS NOT NULL AND offloaded_at < ?",
                (cutoff,),
            ).fetchall()

    for slug, deleted_from_ha_at in rows:
        local_path = local_dir / f"{slug}.tar"
        if local_path.exists():
            local_path.unlink()
            log.info("local_backup_purged", slug=slug)
        if deleted_from_ha_at is not None:
            log.warning("backup_gone_from_everywhere", slug=slug)
            new_location = "purged"
        else:
            new_location = "ha"
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE backup_registry SET location = ? WHERE backup_slug = ?",
                (new_location, slug),
            )
            conn.commit()


def print_backup_status() -> None:
    """Print a human-readable inventory table of all known backups."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT backup_slug, size_bytes, timestamp, location, deleted_from_ha_at, offloaded_at"
            " FROM backup_registry ORDER BY timestamp DESC"
        ).fetchall()

    now = time.time()
    header = f"{'SLUG':<20}  {'SIZE':>10}  {'AGE':>8}  {'HA':>4}  {'PUEO':>6}"
    print(header)
    print("-" * len(header))
    for slug, size_bytes, ts, location, deleted_from_ha_at, offloaded_at in rows:
        age_secs = now - (ts or now)
        age_days = age_secs / 86400
        age_str = f"{age_days:.0f}d" if age_days >= 1 else f"{age_days * 24:.0f}h"
        size_mb = (size_bytes or 0) / (1024 * 1024)
        ha_mark = "✗" if deleted_from_ha_at else "✓"
        pueo_mark = "✓" if location in ("both", "pueo") else "✗"
        print(
            f"{slug:<20}  {size_mb:>8.1f}MB  {age_str:>8}  {ha_mark:>4}  {pueo_mark:>6}"
        )
    if not rows:
        print("  (no backups recorded)")


@async_retry(**SSH_RETRY_KWARGS)
async def execute_remote_preflight_check(
    ssh_client: Optional[SSHClientProtocol] = None,
) -> tuple[int, str, str]:
    """Executes Home Assistant's config verification parser via CLI."""
    client = ssh_client or AsyncSSHClient(HA_HOST, HA_USER, SSH_KEY_PATH)
    return await client.run("ha core check", check=False)


# ==========================================
# TRANSACTUAL STATE ORCHESTRATION
# ==========================================
async def main(
    ssh_client: Optional[SSHClientProtocol] = None,
    llm_client: Optional[LLMClientProtocol] = None,
) -> None:
    setup_logging()
    set_correlation_id(str(uuid.uuid4()))
    init_local_database()
    await reconcile_backup_inventory(ssh_client=ssh_client)

    log.info("ssh_connect_start", host=HA_HOST)
    yaml_content, config_hash = await fetch_remote_config(ssh_client=ssh_client)

    report, _ = await analyze_config_locally(
        yaml_content, ssh_client=ssh_client, llm_client=llm_client
    )
    log.info(
        "diagnostics_complete",
        is_valid=report.is_valid,
        severity=report.severity,
        issues=report.identified_issues,
    )

    if not report.is_valid:
        log.warning("issue_flagged", severity=report.severity)

        backup_slug = await execute_remote_backup(ssh_client=ssh_client)
        record_backup_slug(backup_slug)
        await offload_backup_to_local(backup_slug, ssh_client=ssh_client)
        await enforce_ha_retention(ssh_client=ssh_client)
        purge_local_backups()

        record_state_memory(
            config_hash,
            report.is_valid,
            report.identified_issues,
            action=f"Created backup {backup_slug}; Preparing patch.",
        )
        log.info("state_committed", backup_slug=backup_slug)
    else:
        log.info("config_valid")
        record_state_memory(
            config_hash,
            report.is_valid,
            ["None"],
            action="System Verified Clear - No Action.",
        )

        log.info("preflight_check_start")
        exit_code, stdout, stderr = await execute_remote_preflight_check(
            ssh_client=ssh_client
        )
        if exit_code == 0:
            log.info("preflight_check_passed")
        else:
            log.warning("preflight_check_discrepancy", output=stderr or stdout)


if __name__ == "__main__":
    asyncio.run(main())
