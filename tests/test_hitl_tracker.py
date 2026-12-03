"""Tests for utils/hitl_tracker.py — all against an in-memory SQLite DB."""

import sqlite3
import time

import pytest

from utils.hitl.hitl_tracker import (
    check_reminders_due,
    get_known_issues,
    get_rejection_count,
    mark_card_acknowledged,
    mark_card_approved,
    mark_card_auto_applied,
    mark_card_deferred,
    mark_card_rejected,
    mark_card_resolved,
    mark_card_sent,
    mark_investigation_backoff,
    should_send_card,
    stable_nid,
    touch_reminder_sent,
)

_DDL = """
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
    resolved_at       REAL,
    summary           TEXT,
    card_nid          TEXT,
    reminders_off     INTEGER NOT NULL DEFAULT 0
)
"""


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.execute(_DDL)
    yield c
    c.close()


# ---------------------------------------------------------------------------
# should_send_card
# ---------------------------------------------------------------------------


def test_send_unknown_card(conn):
    assert should_send_card(conn, "update:foo") is True


def test_send_blocked_after_mark_sent(conn):
    # Card is in the HITL queue — must not re-fire until user acts or condition clears.
    mark_card_sent(conn, "update:foo", "update", "desc")
    assert should_send_card(conn, "update:foo") is False


def test_skip_pending_check_allows_resend_when_in_queue(conn):
    # Periodic-retry callers (e.g. ResourcePoller) can bypass the in-queue guard.
    mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
    assert (
        should_send_card(conn, "resource:disk_critical", skip_pending_check=True)
        is True
    )


def test_skip_pending_check_still_blocks_known_issue(conn):
    mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
    mark_card_acknowledged(conn, "resource:disk_critical")
    assert (
        should_send_card(conn, "resource:disk_critical", skip_pending_check=True)
        is False
    )


def test_skip_pending_check_still_blocks_active_rejection_cooldown(conn):
    mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
    mark_card_rejected(conn, "resource:disk_critical", cooldown_hours=1.0)
    assert (
        should_send_card(conn, "resource:disk_critical", skip_pending_check=True)
        is False
    )


def test_send_blocked_by_cooldown(conn):
    mark_card_sent(conn, "update:foo", "update", "desc")
    mark_card_rejected(conn, "update:foo", cooldown_hours=1.0)
    assert should_send_card(conn, "update:foo") is False


def test_send_allowed_after_cooldown_expires(conn):
    mark_card_sent(conn, "update:foo", "update", "desc")
    mark_card_rejected(conn, "update:foo", cooldown_hours=0.0)
    # cooldown_hours=0 → next_allowed_at = now, which is not > now
    assert should_send_card(conn, "update:foo") is True


def test_send_blocked_by_known_issue(conn):
    mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
    mark_card_acknowledged(conn, "resource:disk_critical")
    assert should_send_card(conn, "resource:disk_critical") is False


def test_send_allowed_after_resolved(conn):
    mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
    mark_card_acknowledged(conn, "resource:disk_critical")
    mark_card_resolved(conn, "resource:disk_critical")
    assert should_send_card(conn, "resource:disk_critical") is True


# ---------------------------------------------------------------------------
# mark_card_sent upsert
# ---------------------------------------------------------------------------


def test_mark_card_sent_inserts(conn):
    mark_card_sent(conn, "k", "t", "d")
    row = conn.execute(
        "SELECT send_count FROM hitl_suppression WHERE card_key='k'"
    ).fetchone()
    assert row[0] == 1


def test_mark_card_sent_increments(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_sent(conn, "k", "t", "d")
    row = conn.execute(
        "SELECT send_count FROM hitl_suppression WHERE card_key='k'"
    ).fetchone()
    assert row[0] == 2


def test_mark_card_sent_clears_resolved(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_resolved(conn, "k")
    mark_card_sent(conn, "k", "t", "d")
    row = conn.execute(
        "SELECT resolved_at FROM hitl_suppression WHERE card_key='k'"
    ).fetchone()
    assert row[0] is None


# ---------------------------------------------------------------------------
# mark_card_rejected — cooldown doubling
# ---------------------------------------------------------------------------


def test_reject_sets_next_allowed(conn):
    mark_card_sent(conn, "k", "t", "d")
    before = time.time()
    mark_card_rejected(conn, "k", cooldown_hours=1.0)
    after = time.time()
    row = conn.execute(
        "SELECT rejection_count, next_allowed_at FROM hitl_suppression WHERE card_key='k'"
    ).fetchone()
    rejection_count, next_allowed_at = row
    assert rejection_count == 1
    assert next_allowed_at >= before + 3600
    assert next_allowed_at <= after + 3600


def test_reject_doubles_cooldown(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_rejected(conn, "k", cooldown_hours=24.0)
    before = time.time()
    mark_card_rejected(conn, "k", cooldown_hours=24.0)
    row = conn.execute(
        "SELECT rejection_count, next_allowed_at FROM hitl_suppression WHERE card_key='k'"
    ).fetchone()
    count, naa = row
    assert count == 2
    # 2nd rejection → 2 × 24 h = 48 h
    assert naa >= before + 48 * 3600 - 1


def test_rejection_count_starts_zero_for_unsent(conn):
    assert get_rejection_count(conn, "never_seen") == 0


# ---------------------------------------------------------------------------
# mark_card_acknowledged
# ---------------------------------------------------------------------------


def test_acknowledge_sets_known_issue(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_acknowledged(conn, "k")
    row = conn.execute(
        "SELECT known_issue, next_allowed_at FROM hitl_suppression WHERE card_key='k'"
    ).fetchone()
    assert row[0] == 1
    assert row[1] is None


def test_acknowledge_for_unsent_card(conn):
    mark_card_acknowledged(conn, "k2")
    assert should_send_card(conn, "k2") is False


# ---------------------------------------------------------------------------
# mark_card_deferred
# ---------------------------------------------------------------------------


def test_deferred_blocks_until_expiry(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_deferred(conn, "k", hours=24.0)
    assert should_send_card(conn, "k") is False


def test_deferred_zero_hours_allows_send(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_deferred(conn, "k", hours=0.0)
    assert should_send_card(conn, "k") is True


# ---------------------------------------------------------------------------
# mark_investigation_backoff
# ---------------------------------------------------------------------------


def test_investigation_backoff_blocks_immediately(conn):
    mark_investigation_backoff(conn, "repair_issue_backoff:abc-123")
    assert should_send_card(conn, "repair_issue_backoff:abc-123") is False


def test_investigation_backoff_writes_deferred_action(conn):
    mark_investigation_backoff(conn, "lovelace_benign:sensor.foo")
    row = conn.execute(
        "SELECT last_action, next_allowed_at FROM hitl_suppression"
        " WHERE card_key = 'lovelace_benign:sensor.foo'"
    ).fetchone()
    assert row is not None
    assert row[0] == "deferred"
    assert row[1] > time.time()


def test_investigation_backoff_expires_after_cooldown(conn):
    mark_investigation_backoff(conn, "notification_backoff:n1")
    # Simulate expiry: update next_allowed_at to the past
    conn.execute(
        "UPDATE hitl_suppression SET next_allowed_at = ? WHERE card_key = ?",
        (time.time() - 1, "notification_backoff:n1"),
    )
    conn.commit()
    assert should_send_card(conn, "notification_backoff:n1") is True


# ---------------------------------------------------------------------------
# mark_card_resolved
# ---------------------------------------------------------------------------


def test_resolved_clears_known_issue(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_acknowledged(conn, "k")
    mark_card_resolved(conn, "k")
    row = conn.execute(
        "SELECT known_issue, resolved_at FROM hitl_suppression WHERE card_key='k'"
    ).fetchone()
    assert row[0] == 0
    assert row[1] is not None


# ---------------------------------------------------------------------------
# get_known_issues
# ---------------------------------------------------------------------------


def test_get_known_issues_empty(conn):
    assert get_known_issues(conn) == []


def test_get_known_issues_returns_active(conn):
    mark_card_sent(conn, "resource:disk_critical", "disk_recovery", "Disk full")
    mark_card_acknowledged(conn, "resource:disk_critical")
    issues = get_known_issues(conn)
    assert len(issues) == 1
    assert issues[0]["card_key"] == "resource:disk_critical"


def test_get_known_issues_excludes_resolved(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_acknowledged(conn, "k")
    mark_card_resolved(conn, "k")
    assert get_known_issues(conn) == []


# ---------------------------------------------------------------------------
# check_reminders_due
# ---------------------------------------------------------------------------


def test_reminders_due_empty(conn):
    assert check_reminders_due(conn, 7) == []


def test_reminders_due_returns_old_issues(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_acknowledged(conn, "k")
    # Force last_action_at to be older than reminder_days
    conn.execute(
        "UPDATE hitl_suppression SET last_action_at = ? WHERE card_key = 'k'",
        (time.time() - 8 * 86400,),
    )
    conn.commit()
    due = check_reminders_due(conn, 7)
    assert len(due) == 1
    assert due[0]["card_key"] == "k"


def test_reminders_due_not_returned_for_recent_action(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_acknowledged(conn, "k")
    due = check_reminders_due(conn, 7)
    assert due == []


def test_touch_reminder_resets_clock(conn):
    mark_card_sent(conn, "k", "t", "d")
    mark_card_acknowledged(conn, "k")
    conn.execute(
        "UPDATE hitl_suppression SET last_action_at = ? WHERE card_key = 'k'",
        (time.time() - 8 * 86400,),
    )
    conn.commit()
    touch_reminder_sent(conn, "k")
    due = check_reminders_due(conn, 7)
    assert due == []


# ---------------------------------------------------------------------------
# stable_nid
# ---------------------------------------------------------------------------


def test_stable_nid_deterministic():
    assert stable_nid("update:foo") == stable_nid("update:foo")


def test_stable_nid_different_keys_produce_different_nids():
    assert stable_nid("update:foo") != stable_nid("update:bar")


def test_stable_nid_length():
    assert len(stable_nid("resource:disk_critical")) == 24


def test_stable_nid_is_hex():
    nid = stable_nid("log_triage:abc123")
    assert all(c in "0123456789abcdef" for c in nid)


# ---------------------------------------------------------------------------
# mark_card_auto_applied (#843)
# ---------------------------------------------------------------------------


def test_mark_card_auto_applied_inserts_new_row(conn):
    mark_card_auto_applied(conn, "update:foo", "update", "Auto-applied: foo 1.1")
    row = conn.execute(
        "SELECT card_type, description, send_count, last_action, last_action_at,"
        " resolved_at FROM hitl_suppression WHERE card_key = 'update:foo'"
    ).fetchone()
    assert row[0] == "update"
    assert row[1] == "Auto-applied: foo 1.1"
    assert row[2] == 1
    assert row[3] == "auto_applied"
    assert row[4] is not None
    assert row[5] is None


def test_mark_card_auto_applied_upserts_over_sent_row(conn):
    mark_card_sent(conn, "update:foo", "update", "card")
    mark_card_resolved(conn, "update:foo")
    mark_card_auto_applied(conn, "update:foo", "update", "Auto-applied: foo 1.1")
    row = conn.execute(
        "SELECT description, send_count, last_action, resolved_at"
        " FROM hitl_suppression WHERE card_key = 'update:foo'"
    ).fetchone()
    assert row == ("Auto-applied: foo 1.1", 2, "auto_applied", None)


def test_mark_card_auto_applied_suppresses_next_send(conn):
    mark_card_auto_applied(conn, "update:foo", "update", "desc")
    assert should_send_card(conn, "update:foo") is False


def test_mark_card_auto_applied_then_resolved_allows_send(conn):
    mark_card_auto_applied(conn, "update:foo", "update", "desc")
    mark_card_resolved(conn, "update:foo")
    assert should_send_card(conn, "update:foo") is True


# ---------------------------------------------------------------------------
# mark_card_approved
# ---------------------------------------------------------------------------


def test_mark_card_approved_sets_resolved_at(conn):
    mark_card_sent(conn, "update:foo", "update", "desc")
    mark_card_approved(conn, "update:foo")
    row = conn.execute(
        "SELECT last_action, resolved_at FROM hitl_suppression WHERE card_key = 'update:foo'"
    ).fetchone()
    assert row[0] == "approved"
    assert row[1] is not None


def test_mark_card_approved_allows_next_send(conn):
    mark_card_sent(conn, "update:foo", "update", "desc")
    mark_card_approved(conn, "update:foo")
    # resolved_at set → should_send_card must return True so a fresh card can fire
    assert should_send_card(conn, "update:foo") is True


def test_mark_card_approved_does_not_set_known_issue(conn):
    mark_card_sent(conn, "update:bar", "update", "desc")
    mark_card_approved(conn, "update:bar")
    row = conn.execute(
        "SELECT known_issue FROM hitl_suppression WHERE card_key = 'update:bar'"
    ).fetchone()
    assert row[0] == 0


def test_mark_card_approved_on_new_key_inserts_row(conn):
    mark_card_approved(conn, "update:new")
    row = conn.execute(
        "SELECT last_action, resolved_at FROM hitl_suppression WHERE card_key = 'update:new'"
    ).fetchone()
    assert row is not None
    assert row[0] == "approved"
    assert row[1] is not None


# ---------------------------------------------------------------------------
# Regression: poll_for_updates must not re-fire _resolve_externally_applied_update
# after mark_card_resolved() has already set resolved_at.
# The _is_pending predicate must include "resolved_at IS NULL" or it treats a
# resolved card as still-pending and re-invokes the resolution every two polls.
# ---------------------------------------------------------------------------


def _is_pending_query(conn: sqlite3.Connection, card_key: str) -> bool:
    """Mirror of the _is_pending predicate in poll_for_updates (ha_log_monitor.py)."""
    row = conn.execute(
        "SELECT send_count, last_action, resolved_at FROM hitl_suppression"
        " WHERE card_key = ?",
        (card_key,),
    ).fetchone()
    return row is not None and row[0] > 0 and row[1] is None and row[2] is None


def test_is_pending_false_after_mark_card_resolved(conn):
    # Simulate: card sent, then resolved externally (mark_card_resolved sets resolved_at
    # but leaves last_action=NULL and send_count=1 — the state that triggered the bug).
    mark_card_sent(conn, "update:core", "update", "Core update available")
    mark_card_resolved(conn, "update:core")
    row = conn.execute(
        "SELECT send_count, last_action, resolved_at FROM hitl_suppression"
        " WHERE card_key = 'update:core'"
    ).fetchone()
    assert row[0] == 1  # send_count unchanged
    assert row[1] is None  # last_action still NULL
    assert row[2] is not None  # resolved_at set by mark_card_resolved
    # The _is_pending predicate must return False so the update poller does not
    # re-call _resolve_externally_applied_update on the next poll cycle.
    assert _is_pending_query(conn, "update:core") is False


def test_is_pending_true_while_genuinely_pending(conn):
    # Card sent but not yet resolved — should be considered pending.
    mark_card_sent(conn, "update:core", "update", "Core update available")
    assert _is_pending_query(conn, "update:core") is True


def test_is_pending_false_for_unknown_key(conn):
    assert _is_pending_query(conn, "update:never_seen") is False


# ---------------------------------------------------------------------------
# resolve_card
# ---------------------------------------------------------------------------


def test_resolve_card_writes_resolved_sentinel(tmp_path):
    from utils.hitl.hitl_tracker import resolve_card

    card = tmp_path / "netalertx_api_token_required.json"
    card.write_text("{}")
    result = resolve_card(str(tmp_path), "netalertx_api_token_required")
    assert result is True
    assert (tmp_path / "netalertx_api_token_required.resolved").exists()


def test_resolve_card_no_json_returns_false_but_writes_resolved(tmp_path):
    from utils.hitl.hitl_tracker import resolve_card

    # No .json file — resolve_card still writes .resolved (dashboard uses it)
    # but returns False to signal the card was absent.
    result = resolve_card(str(tmp_path), "netalertx_api_token_required")
    assert result is False
    assert (tmp_path / "netalertx_api_token_required.resolved").exists()


def test_resolve_card_idempotent(tmp_path):
    from utils.hitl.hitl_tracker import resolve_card

    card = tmp_path / "netalertx_api_token_required.json"
    card.write_text("{}")
    resolve_card(str(tmp_path), "netalertx_api_token_required")
    result = resolve_card(str(tmp_path), "netalertx_api_token_required")
    assert result is True


def test_resolve_card_updates_suppression_row(tmp_path):
    from utils.hitl.hitl_tracker import mark_card_sent, resolve_card

    db_path = str(tmp_path / "test.db")
    with sqlite3.connect(db_path) as c:
        c.execute(_DDL)
        mark_card_sent(c, "netalertx_api_token_required", "netalertx", "token needed")

    card = tmp_path / "netalertx_api_token_required.json"
    card.write_text("{}")
    resolve_card(
        str(tmp_path),
        "netalertx_api_token_required",
        db_path=db_path,
        card_key="netalertx_api_token_required",
    )

    with sqlite3.connect(db_path) as c:
        row = c.execute(
            "SELECT resolved_at FROM hitl_suppression WHERE card_key=?",
            ("netalertx_api_token_required",),
        ).fetchone()
    assert row is not None and row[0] is not None


# ---------------------------------------------------------------------------
# build_card_summary
# ---------------------------------------------------------------------------


def test_build_card_summary_body_only():
    from utils.hitl.hitl_tracker import build_card_summary

    card = {"body": "CM4 EEPROM update unavailable.", "payload": {}}
    result = build_card_summary(card)
    assert "CM4 EEPROM update unavailable." in result


def test_build_card_summary_includes_root_cause_and_actions():
    from utils.hitl.hitl_tracker import build_card_summary

    card = {
        "body": "Host issue detected.",
        "payload": {
            "root_cause": "EEPROM blocked by firmware",
            "recommended_actions": ["Check firmware version", "Ignore if CM4"],
        },
    }
    result = build_card_summary(card)
    assert "Root cause: EEPROM blocked by firmware" in result
    assert "Check firmware version" in result


def test_build_card_summary_caps_at_1500():
    from utils.hitl.hitl_tracker import build_card_summary

    card = {"body": "x" * 2000, "payload": {}}
    result = build_card_summary(card)
    assert len(result) <= 1500
    assert result.endswith("…")


def test_build_card_summary_empty_card():
    from utils.hitl.hitl_tracker import build_card_summary

    assert build_card_summary({}) == ""


# ---------------------------------------------------------------------------
# mark_card_acknowledged — summary / card_nid storage
# ---------------------------------------------------------------------------


def test_mark_card_acknowledged_stores_summary_and_nid(conn):
    mark_card_acknowledged(conn, "k", summary="Explanation here", card_nid="abc123")
    row = conn.execute(
        "SELECT summary, card_nid FROM hitl_suppression WHERE card_key = 'k'"
    ).fetchone()
    assert row[0] == "Explanation here"
    assert row[1] == "abc123"


def test_mark_card_acknowledged_does_not_overwrite_existing_summary(conn):
    mark_card_acknowledged(conn, "k", summary="First summary", card_nid="abc123")
    # Second call with empty summary should not clear the stored one.
    mark_card_acknowledged(conn, "k")
    row = conn.execute(
        "SELECT summary FROM hitl_suppression WHERE card_key = 'k'"
    ).fetchone()
    assert row[0] == "First summary"


def test_mark_card_acknowledged_overwrites_summary_when_new_one_given(conn):
    mark_card_acknowledged(conn, "k", summary="First summary")
    mark_card_acknowledged(conn, "k", summary="Updated summary")
    row = conn.execute(
        "SELECT summary FROM hitl_suppression WHERE card_key = 'k'"
    ).fetchone()
    assert row[0] == "Updated summary"


# ---------------------------------------------------------------------------
# set_reminders_off
# ---------------------------------------------------------------------------


def test_set_reminders_off_true(conn):
    from utils.hitl.hitl_tracker import set_reminders_off

    mark_card_acknowledged(conn, "k")
    set_reminders_off(conn, "k", True)
    row = conn.execute(
        "SELECT reminders_off FROM hitl_suppression WHERE card_key = 'k'"
    ).fetchone()
    assert row[0] == 1


def test_set_reminders_off_false(conn):
    from utils.hitl.hitl_tracker import set_reminders_off

    mark_card_acknowledged(conn, "k")
    set_reminders_off(conn, "k", True)
    set_reminders_off(conn, "k", False)
    row = conn.execute(
        "SELECT reminders_off FROM hitl_suppression WHERE card_key = 'k'"
    ).fetchone()
    assert row[0] == 0


def test_check_reminders_due_skips_reminders_off_rows(conn):
    from utils.hitl.hitl_tracker import set_reminders_off

    mark_card_acknowledged(conn, "muted_issue")
    set_reminders_off(conn, "muted_issue", True)
    # Set last_action_at far in the past so it qualifies on time.
    conn.execute(
        "UPDATE hitl_suppression SET last_action_at = 0 WHERE card_key = 'muted_issue'"
    )
    conn.commit()
    result = check_reminders_due(conn, reminder_days=1)
    keys = [r["card_key"] for r in result]
    assert "muted_issue" not in keys


# ---------------------------------------------------------------------------
# backfill_summary
# ---------------------------------------------------------------------------


def test_backfill_summary_reads_stable_nid_file(conn, tmp_path):
    from utils.hitl.hitl_tracker import backfill_summary, stable_nid

    key = "host_health:test:abc"
    mark_card_acknowledged(conn, key)
    # Write a card JSON at the stable-nid path.
    card_data = {
        "body": "Backfilled explanation.",
        "payload": {"root_cause": "CM4 EEPROM"},
    }
    nid = stable_nid(key)
    (tmp_path / f"{nid}.json").write_text(__import__("json").dumps(card_data))

    backfill_summary(conn, key, str(tmp_path))

    row = conn.execute(
        "SELECT summary, card_nid FROM hitl_suppression WHERE card_key = ?", (key,)
    ).fetchone()
    assert "Backfilled explanation." in row[0]
    assert row[1] == nid


def test_backfill_summary_silent_when_file_missing(conn, tmp_path):
    from utils.hitl.hitl_tracker import backfill_summary

    key = "host_health:test:missing"
    mark_card_acknowledged(conn, key)
    # No JSON file — should not raise.
    backfill_summary(conn, key, str(tmp_path))
    row = conn.execute(
        "SELECT summary FROM hitl_suppression WHERE card_key = ?", (key,)
    ).fetchone()
    assert row[0] is None or row[0] == ""


def test_backfill_summary_skips_row_with_existing_summary(conn, tmp_path):
    from utils.hitl.hitl_tracker import backfill_summary, stable_nid

    key = "host_health:test:already"
    mark_card_acknowledged(conn, key, summary="Existing summary")
    # Even if a card JSON exists, it should NOT overwrite.
    nid = stable_nid(key)
    (tmp_path / f"{nid}.json").write_text('{"body": "New body"}')
    backfill_summary(conn, key, str(tmp_path))
    row = conn.execute(
        "SELECT summary FROM hitl_suppression WHERE card_key = ?", (key,)
    ).fetchone()
    assert row[0] == "Existing summary"


# ---------------------------------------------------------------------------
# get_known_issues — new fields
# ---------------------------------------------------------------------------


def test_get_known_issues_returns_new_fields(conn):
    mark_card_acknowledged(conn, "k", summary="Some explanation", card_nid="abc123")
    issues = get_known_issues(conn)
    assert len(issues) == 1
    issue = issues[0]
    assert issue["summary"] == "Some explanation"
    assert issue["card_nid"] == "abc123"
    assert issue["reminders_off"] is False
    assert "last_action" in issue


# ---------------------------------------------------------------------------
# close_known_issue_reminder
# ---------------------------------------------------------------------------


def test_close_known_issue_reminder_writes_resolved_sentinel(tmp_path):
    from utils.hitl.hitl_tracker import close_known_issue_reminder, stable_nid

    key = "host_health:test:reminder_close"
    close_known_issue_reminder(str(tmp_path), key)
    reminder_nid = stable_nid(f"ki_reminder:{key}")
    assert (tmp_path / f"{reminder_nid}.resolved").exists()


def test_close_known_issue_reminder_idempotent(tmp_path):
    from utils.hitl.hitl_tracker import close_known_issue_reminder, stable_nid

    key = "host_health:test:idempotent"
    close_known_issue_reminder(str(tmp_path), key)
    close_known_issue_reminder(str(tmp_path), key)
    reminder_nid = stable_nid(f"ki_reminder:{key}")
    assert (tmp_path / f"{reminder_nid}.resolved").exists()


def test_mark_card_resolved_with_watch_dir_closes_reminder(conn, tmp_path):
    from utils.hitl.hitl_tracker import stable_nid

    key = "host_health:test:auto_close"
    mark_card_acknowledged(conn, key)
    mark_card_resolved(conn, key, watch_dir=str(tmp_path))
    reminder_nid = stable_nid(f"ki_reminder:{key}")
    assert (tmp_path / f"{reminder_nid}.resolved").exists()
    row = conn.execute(
        "SELECT resolved_at FROM hitl_suppression WHERE card_key = ?", (key,)
    ).fetchone()
    assert row[0] is not None


def test_mark_card_resolved_without_watch_dir_no_file(conn, tmp_path):
    """When watch_dir is omitted, no .resolved file is written."""
    from utils.hitl.hitl_tracker import stable_nid

    key = "host_health:test:no_watch_dir"
    mark_card_acknowledged(conn, key)
    mark_card_resolved(conn, key)
    reminder_nid = stable_nid(f"ki_reminder:{key}")
    assert not (tmp_path / f"{reminder_nid}.resolved").exists()


def test_close_known_issue_reminder_closes_uuid_nid_card(tmp_path):
    """UUID-nid cards (pre-stable-nid migration) are also resolved."""
    import json

    from utils.hitl.hitl_tracker import close_known_issue_reminder

    key = "host_health:resolution_issue:abc123"
    uuid_nid = "ef68be75-fb03-4f20-8beb-3452bc207d4a"
    card = {
        "notification_id": uuid_nid,
        "subject": "Pueo: Known Issue reminder",
        "body": "",
        "payload": {
            "card_type": "known_issue_reminder",
            "card_key": key,
            "original_card_type": "host_health",
            "description": "Host health: resolution_issue",
        },
        "sent_at": 0,
    }
    (tmp_path / f"{uuid_nid}.json").write_text(json.dumps(card))

    close_known_issue_reminder(str(tmp_path), key)

    assert (tmp_path / f"{uuid_nid}.resolved").exists()


def test_close_known_issue_reminder_skips_already_resolved_uuid_nid(tmp_path):
    """Already-resolved UUID-nid cards are left alone (no double-touch error)."""
    import json

    from utils.hitl.hitl_tracker import close_known_issue_reminder

    key = "host_health:resolution_issue:def456"
    uuid_nid = "fb3a8576-e5b2-442d-85a3-3f24d5ce6b90"
    card = {
        "notification_id": uuid_nid,
        "subject": "Pueo: Known Issue reminder",
        "body": "",
        "payload": {
            "card_type": "known_issue_reminder",
            "card_key": key,
            "original_card_type": "host_health",
            "description": "Host health: resolution_issue",
        },
        "sent_at": 0,
    }
    (tmp_path / f"{uuid_nid}.json").write_text(json.dumps(card))
    (tmp_path / f"{uuid_nid}.resolved").touch()  # already resolved

    close_known_issue_reminder(str(tmp_path), key)  # must not raise
    assert (tmp_path / f"{uuid_nid}.resolved").exists()


def test_close_known_issue_reminder_ignores_different_card_key(tmp_path):
    """UUID-nid cards with a different card_key are not touched."""
    import json

    from utils.hitl.hitl_tracker import close_known_issue_reminder

    key = "host_health:resolution_issue:ghi789"
    other_key = "host_health:something_else:zzz"
    uuid_nid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    card = {
        "notification_id": uuid_nid,
        "subject": "Pueo: Known Issue reminder",
        "body": "",
        "payload": {
            "card_type": "known_issue_reminder",
            "card_key": other_key,
            "original_card_type": "host_health",
            "description": "Host health: something else",
        },
        "sent_at": 0,
    }
    (tmp_path / f"{uuid_nid}.json").write_text(json.dumps(card))

    close_known_issue_reminder(str(tmp_path), key)

    assert not (tmp_path / f"{uuid_nid}.resolved").exists()
