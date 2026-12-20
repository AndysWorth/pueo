"""Tests for utils/knowledge/kb_contributor.py."""

import asyncio
import hashlib
import json
import sqlite3
from unittest.mock import MagicMock, patch

import pytest
import yaml

from utils.knowledge.kb_contributor import (
    ContributionFile,
    KbContributeError,
    _compute_federation_id,
    _derive_severity,
    _is_federatable,
    _normalize_entry_text,
    _runbook_to_markdown,
    _submit_blocking,
    build_entries_payload,
    build_evidence,
    build_evidence_v2,
    build_gaps_payload,
    compute_kb_id,
    gap_contribution_key,
    generate_contribution_payload,
    load_contributed_gap_keys,
    mark_gaps_contributed,
    prepare_contribution_batch,
    submit_batch,
)


# ── compute_kb_id ─────────────────────────────────────────────────────────────


class TestComputeKbId:
    def test_format(self):
        kb_id = compute_kb_id("repair:zha:device_offline")
        assert kb_id.startswith("rb_")
        assert len(kb_id) == 3 + 12

    def test_deterministic(self):
        sig = "log:homeassistant.core:servicenotfound"
        assert compute_kb_id(sig) == compute_kb_id(sig)

    def test_different_signatures_give_different_ids(self):
        assert compute_kb_id("repair:zha:x") != compute_kb_id("repair:zha:y")

    def test_matches_sha256_prefix(self):
        sig = "repair:zha:device_offline"
        expected = "rb_" + hashlib.sha256(sig.encode()).hexdigest()[:12]
        assert compute_kb_id(sig) == expected


# ── _is_federatable ───────────────────────────────────────────────────────────


class TestIsFederatable:
    def test_valid_signature(self):
        assert _is_federatable("repair:zha:device_offline") is True

    def test_chat_signature_excluded(self):
        assert _is_federatable("chat:unclassified") is False
        assert _is_federatable("chat:repair:zha:x") is False

    def test_none_excluded(self):
        assert _is_federatable(None) is False

    def test_empty_excluded(self):
        assert _is_federatable("") is False


# ── ContributionFile dataclass ────────────────────────────────────────────────


class TestContributionFile:
    def test_fields(self):
        cf = ContributionFile(
            filename="runbooks/test.md",
            content="# body",
            item_id="rb-1",
            item_type="runbook",
        )
        assert cf.filename == "runbooks/test.md"
        assert cf.item_type == "runbook"


# ── _validate_repo ────────────────────────────────────────────────────────────


class TestValidateRepoContributor:
    def test_valid(self):
        from utils.knowledge.kb_contributor import _validate_repo

        _validate_repo("owner/pueo-kb")  # should not raise

    def test_empty_raises(self):
        from utils.knowledge.kb_contributor import _validate_repo

        with pytest.raises(KbContributeError):
            _validate_repo("")

    def test_no_slash_raises(self):
        from utils.knowledge.kb_contributor import _validate_repo

        with pytest.raises(KbContributeError):
            _validate_repo("noslash")


# ── _runbook_to_markdown ──────────────────────────────────────────────────────


class TestRunbookToMarkdown:
    def test_produces_valid_frontmatter(self):
        rb = {
            "id": "rb-001",
            "title": "Test Runbook",
            "trigger_pattern": "error.*yaml",
            "signature": "repair:yaml:invalid",
            "runbook_state": "validated",
            "approach": "Check the YAML syntax.",
            "contributed_at": "2026-09-04T12:00:00",
        }
        md = _runbook_to_markdown(rb, "Check the YAML syntax.")
        assert md.startswith("---\n")
        assert "---\n\n" in md
        parts = md.split("---\n\n", 1)
        fm = yaml.safe_load(parts[0].lstrip("---\n"))
        # id is now the kb_id derived from signature
        assert fm["id"] == compute_kb_id("repair:yaml:invalid")
        assert fm["type"] == "runbook"
        assert fm["state"] == "validated"
        assert fm["signature"] == "repair:yaml:invalid"
        body = parts[1]
        assert "Check the YAML syntax." in body

    def test_approach_text_overrides_dict_approach(self):
        rb = {
            "id": "rb-002",
            "title": "T",
            "trigger_pattern": "p",
            "signature": "repair:config:syntax",
            "approach": "original text",
            "contributed_at": "2026-09-04",
        }
        md = _runbook_to_markdown(rb, "anonymized text")
        assert "anonymized text" in md
        assert "original text" not in md

    def test_includes_tags_and_integrations(self):
        rb = {
            "id": "rb-002",
            "title": "T",
            "trigger_pattern": "p",
            "signature": "repair:config:tags",
            "approach": "a",
            "tags": ["ha_config"],
            "integrations": ["zha"],
            "contributed_at": "2026-09-04",
        }
        md = _runbook_to_markdown(rb, "a")
        assert "ha_config" in md
        assert "zha" in md

    def test_missing_optional_keys_ok(self):
        rb = {"id": "rb-003", "approach": "fix it"}
        md = _runbook_to_markdown(rb, "fix it")
        assert "---" in md
        assert "fix it" in md

    def test_title_and_trigger_in_body_not_frontmatter(self):
        rb = {
            "id": "rb-004",
            "title": "Config YAML Error",
            "trigger_pattern": "yaml.*error",
            "signature": "repair:config:yaml",
            "runbook_state": "validated",
            "approach": "Check syntax.",
        }
        md = _runbook_to_markdown(rb, "Check syntax.")
        parts = md.split("---\n\n", 1)
        fm = yaml.safe_load(parts[0].lstrip("---\n"))
        # title and trigger_pattern are NOT in frontmatter
        assert "title" not in fm
        assert "trigger_pattern" not in fm
        # but they appear in the body
        assert "Config YAML Error" in parts[1]
        assert "yaml.*error" in parts[1]

    def test_candidate_state(self):
        rb = {
            "id": "rb-005",
            "signature": "repair:zha:device",
            "runbook_state": "candidate",
            "state": "candidate",
            "approach": "a",
        }
        md = _runbook_to_markdown(rb, "a")
        fm = yaml.safe_load(md.split("---\n\n", 1)[0].lstrip("---\n"))
        assert fm["state"] == "candidate"


# ── prepare_contribution_batch ────────────────────────────────────────────────


class TestPrepareContributionBatch:
    def _rb(
        self, sig: str = "repair:zha:device_offline", state: str = "validated"
    ) -> dict:
        return {
            "id": "rb-001",
            "title": "Test",
            "trigger_pattern": "zha.*offline",
            "approach": "a",
            "signature": sig,
            "runbook_state": state,
        }

    def test_runbook_creates_md_file(self):
        batch = prepare_contribution_batch([self._rb()])
        assert len(batch) == 1
        assert batch[0].item_type == "runbook"
        assert batch[0].filename.startswith("runbooks/rb_")
        assert batch[0].filename.endswith(".md")

    def test_filename_uses_kb_id(self):
        sig = "repair:zha:device_offline"
        batch = prepare_contribution_batch([self._rb(sig)])
        expected_kb_id = compute_kb_id(sig)
        assert batch[0].filename == f"runbooks/{expected_kb_id}.md"

    def test_chat_signature_skipped(self):
        rb = self._rb(sig="chat:unclassified")
        batch = prepare_contribution_batch([rb])
        assert batch == []

    def test_missing_signature_skipped(self):
        rb = {"id": "rb-x", "approach": "a"}
        batch = prepare_contribution_batch([rb])
        assert batch == []

    def test_candidates_included_with_state(self):
        candidate = self._rb(sig="repair:zigbee:missing", state="candidate")
        batch = prepare_contribution_batch([], candidates=[candidate])
        assert len(batch) == 1
        fm = yaml.safe_load(batch[0].content.split("---\n\n", 1)[0].lstrip("---\n"))
        assert fm["state"] == "candidate"

    def test_candidates_chat_sig_skipped(self):
        rb = self._rb(sig="chat:repair:x", state="candidate")
        batch = prepare_contribution_batch([], candidates=[rb])
        assert batch == []

    def test_gap_creates_yaml_file(self):
        gap = {"id": "gap-001", "description": "g"}
        batch = prepare_contribution_batch([], gap_reports=[gap])
        assert len(batch) == 1
        assert batch[0].item_type == "gap"
        assert batch[0].filename.startswith("gaps/")

    def test_mixed_batch(self):
        rb = self._rb()
        gap = {"id": "g-001"}
        candidate = self._rb(sig="repair:zha:join", state="candidate")
        batch = prepare_contribution_batch(
            [rb], gap_reports=[gap], candidates=[candidate]
        )
        types = {f.item_type for f in batch}
        assert types == {"runbook", "gap"}
        assert len(batch) == 3

    def test_empty_inputs_return_empty(self):
        batch = prepare_contribution_batch([])
        assert batch == []

    def test_gap_content_is_valid_yaml(self):
        gap = {"id": "g-002", "trigger": "ha_log", "symptoms": ["err1", "err2"]}
        batch = prepare_contribution_batch([], gap_reports=[gap])
        parsed = yaml.safe_load(batch[0].content)
        assert parsed["trigger"] == "ha_log"
        assert "err1" in parsed["symptoms"]

    def test_runbook_approach_anonymized(self):
        rb = dict(self._rb())
        rb["approach"] = "Check host 192.168.1.10 for issues."
        batch = prepare_contribution_batch([rb])
        content = batch[0].content
        assert "192.168.1.10" not in content
        assert "<host_" in content

    def test_gap_approach_anonymized(self):
        gap = {
            "id": "g-anon",
            "approach": "Tried connecting to 10.0.0.1 but failed.",
        }
        batch = prepare_contribution_batch([], gap_reports=[gap])
        parsed = yaml.safe_load(batch[0].content)
        assert "10.0.0.1" not in parsed.get("approach", "")
        assert "<host_" in parsed.get("approach", "")

    def test_title_and_trigger_anonymized_in_body(self):
        rb = dict(self._rb())
        rb["title"] = "Fix host 10.0.0.5 device offline"
        rb["trigger_pattern"] = "host 10.0.0.5 unavailable"
        batch = prepare_contribution_batch([rb])
        assert "10.0.0.5" not in batch[0].content


# ── build_evidence ────────────────────────────────────────────────────────────


class TestBuildEvidence:
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE runbook_usage ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "strategy_id TEXT NOT NULL, "
            "episode_id TEXT, "
            "signature TEXT, "
            "outcome TEXT NOT NULL, "
            "incident_key VARCHAR, "
            "created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))"
            ")"
        )
        return conn

    def test_returns_none_when_no_rows(self):
        conn = self._conn()
        result = build_evidence(conn, "inst-1", "0.1.0")
        assert result is None

    def test_returns_none_when_only_chat_sigs(self):
        conn = self._conn()
        conn.execute(
            "INSERT INTO runbook_usage (strategy_id, signature, outcome) "
            "VALUES ('rb1', 'chat:unclassified', 'success')"
        )
        result = build_evidence(conn, "inst-1", "0.1.0")
        assert result is None

    def test_builds_evidence_file(self):
        conn = self._conn()
        sig = "repair:zha:device_offline"
        conn.execute(
            "INSERT INTO runbook_usage (strategy_id, signature, outcome, episode_id, incident_key) "
            "VALUES ('rb1', ?, 'success', 'ep-1', ?)",
            (sig, f"{sig}|device1|2024-01-01"),
        )
        conn.execute(
            "INSERT INTO runbook_usage (strategy_id, signature, outcome, episode_id, incident_key) "
            "VALUES ('rb1', ?, 'failure', 'ep-2', ?)",
            (sig, f"{sig}|device1|2024-01-02"),
        )
        result = build_evidence(conn, "inst-abc", "0.1.0")
        assert result is not None
        assert result.item_type == "evidence"
        assert result.filename == "evidence/inst-abc.json"
        payload = json.loads(result.content)
        assert payload["instance_id"] == "inst-abc"
        assert payload["pueo_version"] == "0.1.0"
        kb_id = compute_kb_id(sig)
        assert kb_id in payload["runbooks"]
        stats = payload["runbooks"][kb_id]
        assert stats["successes"] == 1
        assert stats["failures"] == 1
        assert stats["signature"] == sig
        assert "ep-1" in stats["episodes"]
        assert "ep-2" in stats["episodes"]

    def test_deduplicates_episode_ids(self):
        conn = self._conn()
        sig = "repair:zha:device_offline"
        for _ in range(3):
            conn.execute(
                "INSERT INTO runbook_usage"
                " (strategy_id, signature, outcome, episode_id, incident_key) "
                "VALUES ('rb1', ?, 'success', 'ep-same', ?)",
                (sig, f"{sig}|device1|2024-01-01"),
            )
        result = build_evidence(conn, "inst-1", "0.1.0")
        payload = json.loads(result.content)
        kb_id = compute_kb_id(sig)
        assert payload["runbooks"][kb_id]["episodes"] == ["ep-same"]
        assert payload["runbooks"][kb_id]["successes"] == 1  # deduped to 1 incident

    def test_sha256_from_runbook_files(self):
        conn = self._conn()
        sig = "repair:config:yaml"
        conn.execute(
            "INSERT INTO runbook_usage (strategy_id, signature, outcome, incident_key) "
            "VALUES ('rb1', ?, 'success', ?)",
            (sig, f"{sig}|device1|2024-01-01"),
        )
        kb_id = compute_kb_id(sig)
        fake_content = "---\nid: rb_x\n---\n\nApproach text\n"
        expected_sha = hashlib.sha256(fake_content.encode()).hexdigest()
        runbook_files = [
            ContributionFile(
                filename=f"runbooks/{kb_id}.md",
                content=fake_content,
                item_id=kb_id,
                item_type="runbook",
            )
        ]
        result = build_evidence(conn, "inst-1", "0.1.0", runbook_files)
        payload = json.loads(result.content)
        assert payload["runbooks"][kb_id]["sha256"] == expected_sha

    def test_multiple_signatures_aggregated_separately(self):
        conn = self._conn()
        sig1 = "repair:zha:x"
        sig2 = "repair:config:y"
        conn.execute(
            "INSERT INTO runbook_usage (strategy_id, signature, outcome, incident_key) "
            "VALUES ('rb1', ?, 'success', ?)",
            (sig1, f"{sig1}|device1|2024-01-01"),
        )
        conn.execute(
            "INSERT INTO runbook_usage (strategy_id, signature, outcome, incident_key) "
            "VALUES ('rb2', ?, 'failure', ?)",
            (sig2, f"{sig2}|device2|2024-01-01"),
        )
        result = build_evidence(conn, "inst-1", "0.1.0")
        payload = json.loads(result.content)
        assert compute_kb_id(sig1) in payload["runbooks"]
        assert compute_kb_id(sig2) in payload["runbooks"]

    def test_null_incident_key_excluded_from_counts(self):
        """Rows with NULL incident_key (chat/unlinked) are excluded from federation."""
        conn = self._conn()
        sig = "repair:zha:device_offline"
        # Three rows with NULL incident_key — should not appear in evidence at all.
        for ep in ("ep1", "ep2", "ep3"):
            conn.execute(
                "INSERT INTO runbook_usage (strategy_id, signature, outcome, episode_id) "
                "VALUES ('rb1', ?, 'success', ?)",
                (sig, ep),
            )
        result = build_evidence(conn, "inst-1", "0.1.0")
        assert result is None  # no eligible rows after NULL filtering


# ── submit_batch ──────────────────────────────────────────────────────────────


class TestSubmitBatch:
    def test_empty_batch_raises(self):
        with pytest.raises(KbContributeError):
            asyncio.run(submit_batch([], "owner/pueo-kb"))

    def test_invalid_repo_raises(self):
        batch = [ContributionFile("f.md", "c", "id", "runbook")]
        with pytest.raises(KbContributeError):
            asyncio.run(submit_batch(batch, ""))

    def test_calls_submit_blocking(self):
        batch = [ContributionFile("runbooks/rb.md", "# content", "rb-1", "runbook")]
        with patch(
            "utils.knowledge.kb_contributor._submit_blocking",
            return_value="https://github.com/owner/pueo-kb/pull/1",
        ) as mock_submit:
            result = asyncio.run(submit_batch(batch, "owner/pueo-kb"))
        assert result == "https://github.com/owner/pueo-kb/pull/1"
        mock_submit.assert_called_once_with(batch, "owner/pueo-kb", "contribute")


# ── _submit_blocking ──────────────────────────────────────────────────────────


class TestSubmitBlocking:
    def _make_batch(self, count: int = 1) -> list[ContributionFile]:
        return [
            ContributionFile(
                f"runbooks/rb{i}.md", f"# content {i}", f"rb-{i}", "runbook"
            )
            for i in range(count)
        ]

    def test_clones_and_creates_pr(self, tmp_path):
        batch = self._make_batch(1)
        run_calls: list[list[str]] = []

        def fake_run(cmd, cwd=None, timeout=60):
            run_calls.append(cmd)
            if cmd[0] == "gh" and "pr" in cmd and "create" in cmd:
                return "https://github.com/owner/pueo-kb/pull/42"
            return ""

        with patch("utils.knowledge.kb_contributor._run", side_effect=fake_run):
            with patch("tempfile.mkdtemp", return_value=str(tmp_path)):
                with patch("shutil.rmtree"):
                    result = _submit_blocking(batch, "owner/pueo-kb", "contribute")

        assert result == "https://github.com/owner/pueo-kb/pull/42"
        clone_calls = [c for c in run_calls if "repo" in c and "clone" in c]
        assert len(clone_calls) == 1
        commit_calls = [c for c in run_calls if c[:2] == ["git", "commit"]]
        assert len(commit_calls) == 1
        pr_calls = [c for c in run_calls if "pr" in c and "create" in c]
        assert len(pr_calls) == 1

    def test_pr_body_lists_files(self, tmp_path):
        batch = [
            ContributionFile("runbooks/rb1.md", "# body", "rb-1", "runbook"),
            ContributionFile("cases/c1.yaml", "id: c1", "c-1", "case"),
        ]
        run_calls: list[list[str]] = []

        def fake_run(cmd, cwd=None, timeout=60):
            run_calls.append(cmd)
            if "create" in cmd:
                return "https://github.com/owner/pueo-kb/pull/99"
            return ""

        with patch("utils.knowledge.kb_contributor._run", side_effect=fake_run):
            with patch("tempfile.mkdtemp", return_value=str(tmp_path)):
                with patch("shutil.rmtree"):
                    _submit_blocking(batch, "owner/pueo-kb", "contribute")

        pr_call = next(c for c in run_calls if "create" in c)
        body_idx = pr_call.index("--body") + 1
        body = pr_call[body_idx]
        assert "runbooks/rb1.md" in body
        assert "cases/c1.yaml" in body

    def test_cleanup_on_failure(self, tmp_path):
        batch = self._make_batch(1)
        cleanup_called = {"n": 0}

        def fake_run(cmd, cwd=None, timeout=60):
            raise KbContributeError("clone failed")

        with patch("utils.knowledge.kb_contributor._run", side_effect=fake_run):
            with patch("tempfile.mkdtemp", return_value=str(tmp_path)):
                with patch(
                    "shutil.rmtree",
                    side_effect=lambda p, **kw: cleanup_called.__setitem__(
                        "n", cleanup_called["n"] + 1
                    ),
                ):
                    with pytest.raises(KbContributeError):
                        _submit_blocking(batch, "owner/pueo-kb", "contribute")

        assert cleanup_called["n"] == 1


# ── config keys ───────────────────────────────────────────────────────────────


class TestKbContributorConfigKeys:
    """Smoke tests that the new config keys exist and have expected defaults."""

    def test_pueo_kb_repo_default_empty(self):
        from config import PUEO_KB_REPO

        assert isinstance(PUEO_KB_REPO, str)

    def test_kb_sync_interval_hours_default(self):
        from config import KB_SYNC_INTERVAL_HOURS

        assert KB_SYNC_INTERVAL_HOURS == 168

    def test_kb_sync_cache_dir_is_str(self):
        from config import KB_SYNC_CACHE_DIR

        assert isinstance(KB_SYNC_CACHE_DIR, str)
        assert len(KB_SYNC_CACHE_DIR) > 0


# ── gap re-send suppression (#1414) ───────────────────────────────────────────


def _prefs_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    return conn


class TestGapContributionTracking:
    def test_key_format_and_content_sensitivity(self):
        a = ContributionFile("gaps/g1.yaml", "x: 1\n", "g1", "gap")
        b = ContributionFile("gaps/g1.yaml", "x: 2\n", "g1", "gap")
        assert gap_contribution_key(a).startswith("kb:gap_contributed:g1:")
        assert gap_contribution_key(a) == gap_contribution_key(
            ContributionFile("gaps/g1.yaml", "x: 1\n", "g1", "gap")
        )
        assert gap_contribution_key(a) != gap_contribution_key(b)

    def test_mark_records_only_gaps_and_load_reads_them(self):
        conn = _prefs_conn()
        conn.execute("INSERT INTO user_prefs VALUES ('logs_sources', '[]')")
        batch = prepare_contribution_batch(
            [{"id": "r", "signature": "repair:zha:x", "approach": "a"}],
            gap_reports=[{"id": "g1", "approach": "tried"}],
        )
        assert mark_gaps_contributed(conn, batch, "url") == 1
        keys = load_contributed_gap_keys(conn)
        assert keys == {gap_contribution_key(f) for f in batch if f.item_type == "gap"}

    def test_second_batch_skips_unchanged_gap_and_keeps_changed_one(self):
        conn = _prefs_conn()
        gaps = [{"id": "g1", "approach": "tried A"}, {"id": "g2", "approach": "B"}]
        first = prepare_contribution_batch([], gap_reports=gaps)
        assert len(first) == 2
        mark_gaps_contributed(conn, first, "url")

        changed = [{"id": "g1", "approach": "tried A"}, {"id": "g2", "approach": "B2"}]
        second = prepare_contribution_batch(
            [], gap_reports=changed, skip_gap_keys=load_contributed_gap_keys(conn)
        )
        assert [f.item_id for f in second] == ["g2"]

    def test_skip_keys_do_not_affect_runbooks(self):
        rb = {"id": "r", "signature": "repair:zha:x", "approach": "a"}
        batch = prepare_contribution_batch([rb], skip_gap_keys={"kb:gap_contributed:x"})
        assert [f.item_type for f in batch] == ["runbook"]


# ── _compute_federation_id / _normalize_entry_text ────────────────────────────


class TestFederationId:
    def test_normalize_lowercases_and_collapses_whitespace(self):
        assert _normalize_entry_text("  Hello  World  ") == "hello world"

    def test_federation_id_is_16_hex_chars(self):
        fed_id = _compute_federation_id("some rule text", "repair:zha:device_offline")
        assert len(fed_id) == 16
        assert all(c in "0123456789abcdef" for c in fed_id)

    def test_federation_id_is_deterministic(self):
        sig = "repair:config:yaml"
        text = "When YAML is invalid, check indentation."
        assert _compute_federation_id(text, sig) == _compute_federation_id(text, sig)

    def test_federation_id_different_text_different_id(self):
        sig = "repair:zha:x"
        assert _compute_federation_id("rule A", sig) != _compute_federation_id(
            "rule B", sig
        )

    def test_federation_id_different_sig_different_id(self):
        text = "same rule text"
        assert _compute_federation_id(text, "repair:a:b") != _compute_federation_id(
            text, "repair:a:c"
        )

    def test_federation_id_case_insensitive_match(self):
        """Normalization collapses case so IDs match across caps differences."""
        sig = "repair:zha:x"
        assert _compute_federation_id("Rule text.", sig) == _compute_federation_id(
            "rule text.", sig
        )


# ── build_entries_payload ─────────────────────────────────────────────────────


def _entries_conn(rows: list[dict] | None = None) -> sqlite3.Connection:
    """In-memory DB with runbook_entries table, optionally pre-populated."""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE runbook_entries ("
        "  id TEXT PRIMARY KEY,"
        "  signature TEXT NOT NULL,"
        "  kind TEXT NOT NULL,"
        "  text TEXT NOT NULL,"
        "  tool TEXT,"
        "  ha_version TEXT,"
        "  retired_at TEXT,"
        "  decayed INTEGER NOT NULL DEFAULT 0"
        ")"
    )
    for r in rows or []:
        conn.execute(
            "INSERT INTO runbook_entries (id, signature, kind, text, tool, ha_version,"
            " retired_at, decayed) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                r.get("id", "uuid-1"),
                r["signature"],
                r.get("kind", "decision_rule"),
                r["text"],
                r.get("tool"),
                r.get("ha_version"),
                r.get("retired_at"),
                r.get("decayed", 0),
            ),
        )
    return conn


class TestBuildEntriesPayload:
    def _live_entry(
        self, sig: str = "repair:zha:device_offline", text: str = "a"
    ) -> dict:
        return {"id": "uuid-1", "signature": sig, "kind": "decision_rule", "text": text}

    def test_returns_yaml_files_with_entries_prefix(self):
        conn = _entries_conn([self._live_entry()])
        files = build_entries_payload(conn)
        assert len(files) == 1
        assert files[0].filename.startswith("entries/repair/")
        assert files[0].filename.endswith(".yaml")
        assert files[0].item_type == "entry"

    def test_entries_grouped_by_signature(self):
        sig = "repair:zha:device_offline"
        rows = [
            {"id": "u1", "signature": sig, "kind": "decision_rule", "text": "rule 1"},
            {"id": "u2", "signature": sig, "kind": "pitfall", "text": "pitfall 1"},
        ]
        conn = _entries_conn(rows)
        files = build_entries_payload(conn)
        assert len(files) == 1
        parsed = yaml.safe_load(files[0].content)
        assert parsed["signature"] == sig
        assert len(parsed["entries"]) == 2

    def test_different_signatures_produce_separate_files(self):
        rows = [
            {
                "id": "u1",
                "signature": "repair:a:x",
                "kind": "decision_rule",
                "text": "r1",
            },
            {
                "id": "u2",
                "signature": "repair:b:y",
                "kind": "decision_rule",
                "text": "r2",
            },
        ]
        conn = _entries_conn(rows)
        files = build_entries_payload(conn)
        assert len(files) == 2

    def test_chat_entries_excluded(self):
        conn = _entries_conn(
            [
                {
                    "id": "u1",
                    "signature": "chat:repair:x",
                    "kind": "decision_rule",
                    "text": "t",
                },
            ]
        )
        files = build_entries_payload(conn)
        assert files == []

    def test_retired_entries_excluded(self):
        conn = _entries_conn(
            [
                {
                    "id": "u1",
                    "signature": "repair:zha:x",
                    "kind": "decision_rule",
                    "text": "retired",
                    "retired_at": "2026-01-01T00:00:00Z",
                }
            ]
        )
        files = build_entries_payload(conn)
        assert files == []

    def test_decayed_entries_excluded(self):
        conn = _entries_conn(
            [
                {
                    "id": "u1",
                    "signature": "repair:zha:x",
                    "kind": "decision_rule",
                    "text": "decayed",
                    "decayed": 1,
                }
            ]
        )
        files = build_entries_payload(conn)
        assert files == []

    def test_federation_id_in_exported_entry(self):
        text = "When device offline, check radio."
        sig = "repair:zha:device_offline"
        conn = _entries_conn([{"id": "local-uuid", "signature": sig, "text": text}])
        files = build_entries_payload(conn)
        parsed = yaml.safe_load(files[0].content)
        expected_id = _compute_federation_id(text, sig)
        assert parsed["entries"][0]["id"] == expected_id

    def test_text_is_anonymized(self):
        text = "Connect to 192.168.1.5 for diagnosis."
        conn = _entries_conn(
            [
                {
                    "id": "u1",
                    "signature": "repair:zha:x",
                    "kind": "decision_rule",
                    "text": text,
                }
            ]
        )
        files = build_entries_payload(conn)
        assert "192.168.1.5" not in files[0].content
        assert "<host_" in files[0].content

    def test_tool_and_ha_version_included_when_set(self):
        conn = _entries_conn(
            [
                {
                    "id": "u1",
                    "signature": "repair:zha:x",
                    "kind": "procedure",
                    "text": "call read_logs",
                    "tool": "read_logs",
                    "ha_version": "2026.12.0",
                }
            ]
        )
        files = build_entries_payload(conn)
        parsed = yaml.safe_load(files[0].content)
        entry = parsed["entries"][0]
        assert entry["tool"] == "read_logs"
        assert entry["ha_version"] == "2026.12.0"

    def test_tool_omitted_when_null(self):
        conn = _entries_conn(
            [
                {
                    "id": "u1",
                    "signature": "repair:zha:x",
                    "kind": "decision_rule",
                    "text": "t",
                }
            ]
        )
        files = build_entries_payload(conn)
        parsed = yaml.safe_load(files[0].content)
        assert "tool" not in parsed["entries"][0]

    def test_empty_db_returns_empty_list(self):
        conn = _entries_conn([])
        assert build_entries_payload(conn) == []


# ── build_evidence_v2 ─────────────────────────────────────────────────────────


def _ev2_conn(
    entries: list[dict] | None = None,
    usage: list[dict] | None = None,
) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE runbook_entries ("
        "  id TEXT PRIMARY KEY, signature TEXT NOT NULL,"
        "  kind TEXT NOT NULL DEFAULT 'decision_rule',"
        "  text TEXT NOT NULL, tool TEXT, ha_version TEXT,"
        "  retired_at TEXT,"
        "  decayed INTEGER NOT NULL DEFAULT 0"
        ")"
    )
    conn.execute(
        "CREATE TABLE runbook_usage ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  strategy_id TEXT NOT NULL, signature TEXT,"
        "  outcome TEXT NOT NULL, incident_key VARCHAR"
        ")"
    )
    for e in entries or []:
        conn.execute(
            "INSERT INTO runbook_entries"
            " (id, signature, kind, text, tool, ha_version, retired_at, decayed)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                e["id"],
                e["signature"],
                e.get("kind", "decision_rule"),
                e["text"],
                e.get("tool"),
                e.get("ha_version"),
                e.get("retired_at"),
                e.get("decayed", 0),
            ),
        )
    for u in usage or []:
        conn.execute(
            "INSERT INTO runbook_usage (strategy_id, signature, outcome, incident_key)"
            " VALUES (?, ?, ?, ?)",
            (
                u.get("strategy_id", "rb1"),
                u["signature"],
                u["outcome"],
                u.get("incident_key"),
            ),
        )
    return conn


class TestBuildEvidenceV2:
    def test_no_entries_returns_none(self):
        conn = _ev2_conn()
        assert build_evidence_v2(conn, "inst-1", "0.1.0") is None

    def test_no_usage_rows_returns_none(self):
        conn = _ev2_conn(
            entries=[{"id": "u1", "signature": "repair:zha:x", "text": "rule"}]
        )
        assert build_evidence_v2(conn, "inst-1", "0.1.0") is None

    def test_null_incident_key_excluded(self):
        sig = "repair:zha:x"
        conn = _ev2_conn(
            entries=[{"id": "u1", "signature": sig, "text": "rule"}],
            usage=[{"signature": sig, "outcome": "success", "incident_key": None}],
        )
        assert build_evidence_v2(conn, "inst-1", "0.1.0") is None

    def test_chat_signature_excluded(self):
        sig = "chat:unclassified"
        conn = _ev2_conn(
            entries=[{"id": "u1", "signature": sig, "text": "rule"}],
            usage=[
                {
                    "signature": sig,
                    "outcome": "success",
                    "incident_key": f"{sig}|d|2026-01-01",
                }
            ],
        )
        assert build_evidence_v2(conn, "inst-1", "0.1.0") is None

    def test_returns_v2_format(self):
        sig = "repair:zha:device_offline"
        text = "When device offline, restart integration."
        conn = _ev2_conn(
            entries=[{"id": "u1", "signature": sig, "text": text}],
            usage=[
                {
                    "signature": sig,
                    "outcome": "success",
                    "incident_key": f"{sig}|dev1|2026-01-01",
                }
            ],
        )
        result = build_evidence_v2(conn, "inst-abc", "0.1.0")
        assert result is not None
        assert result.filename == "evidence/inst-abc.json"
        payload = json.loads(result.content)
        assert payload["schema_version"] == 2
        assert payload["instance_id"] == "inst-abc"
        assert payload["pueo_version"] == "0.1.0"
        assert "entries" in payload

    def test_incident_attributed_to_entry(self):
        sig = "repair:zha:device_offline"
        text = "Call read_logs."
        inc = f"{sig}|dev1|2026-01-01"
        conn = _ev2_conn(
            entries=[{"id": "u1", "signature": sig, "text": text}],
            usage=[{"signature": sig, "outcome": "success", "incident_key": inc}],
        )
        result = build_evidence_v2(conn, "inst-1", "0.1.0")
        payload = json.loads(result.content)
        fed_id = _compute_federation_id(text, sig)
        assert fed_id in payload["entries"]
        assert payload["entries"][fed_id]["incidents"][inc] == "success"

    def test_failure_outcome_stored_correctly(self):
        sig = "repair:zha:y"
        text = "Call read_config."
        inc = f"{sig}|dev2|2026-01-02"
        conn = _ev2_conn(
            entries=[{"id": "u1", "signature": sig, "text": text}],
            usage=[{"signature": sig, "outcome": "failed", "incident_key": inc}],
        )
        result = build_evidence_v2(conn, "inst-1", "0.1.0")
        payload = json.loads(result.content)
        fed_id = _compute_federation_id(text, sig)
        assert payload["entries"][fed_id]["incidents"][inc] == "failure"

    def test_incident_deduplication_last_wins(self):
        """Same incident_key with two outcomes: second write wins (last wins)."""
        sig = "repair:zha:z"
        text = "some rule"
        inc = f"{sig}|dev1|2026-01-03"
        conn = _ev2_conn(
            entries=[{"id": "u1", "signature": sig, "text": text}],
            usage=[
                {"signature": sig, "outcome": "success", "incident_key": inc},
                {"signature": sig, "outcome": "failed", "incident_key": inc},
            ],
        )
        result = build_evidence_v2(conn, "inst-1", "0.1.0")
        payload = json.loads(result.content)
        fed_id = _compute_federation_id(text, sig)
        # Only one entry per incident_key — latest write wins
        assert len(payload["entries"][fed_id]["incidents"]) == 1

    def test_retired_entries_not_attributed(self):
        sig = "repair:zha:w"
        text = "retired rule"
        inc = f"{sig}|dev1|2026-01-01"
        conn = _ev2_conn(
            entries=[
                {"id": "u1", "signature": sig, "text": text, "retired_at": "2026-01-01"}
            ],
            usage=[{"signature": sig, "outcome": "success", "incident_key": inc}],
        )
        assert build_evidence_v2(conn, "inst-1", "0.1.0") is None


# ── generate_contribution_payload ─────────────────────────────────────────────


class TestGenerateContributionPayload:
    def _conn_with_entry(
        self, sig: str = "repair:zha:device_offline", text: str = "Call read_logs."
    ) -> sqlite3.Connection:
        entries = [{"id": "u1", "signature": sig, "text": text}]
        usage = [
            {
                "signature": sig,
                "outcome": "success",
                "incident_key": f"{sig}|dev1|2026-01-01",
            }
        ]
        return _ev2_conn(entries, usage)

    def test_disabled_when_off(self):
        conn = self._conn_with_entry()
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="off"
        )
        assert result["status"] == "disabled"
        assert "files" not in result

    def test_disabled_when_unknown_mode(self):
        conn = self._conn_with_entry()
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="auto"
        )
        assert result["status"] == "disabled"

    def test_review_returns_files(self):
        conn = self._conn_with_entry()
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="review"
        )
        assert result["status"] == "review"
        assert isinstance(result["files"], list)
        assert len(result["files"]) >= 1

    def test_review_files_have_filename_and_content(self):
        conn = self._conn_with_entry()
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="review"
        )
        for f in result["files"]:
            assert "filename" in f
            assert "content" in f
            assert f["filename"]
            assert f["content"]

    def test_no_instance_facts_in_payload(self):
        """agent_memory rows do NOT appear in the payload."""
        entries = [{"id": "u1", "signature": "repair:zha:x", "text": "rule"}]
        usage = [
            {
                "signature": "repair:zha:x",
                "outcome": "success",
                "incident_key": "repair:zha:x|dev1|2026-01-01",
            }
        ]
        conn = _ev2_conn(entries, usage)
        # Add agent_memory table (would be in a real DB) — fact should not appear
        conn.execute(
            "CREATE TABLE agent_memory "
            "(id TEXT PRIMARY KEY, key TEXT, content TEXT, signature TEXT)"
        )
        conn.execute(
            "INSERT INTO agent_memory VALUES ('m1', 'device_quirk', 'secret fact', 'repair:zha:x')"
        )
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="review"
        )
        full_text = json.dumps(result)
        assert "secret fact" not in full_text

    def test_no_chat_sessions_in_payload(self):
        entries = [
            {"id": "u1", "signature": "repair:zha:x", "text": "real rule"},
            {"id": "u2", "signature": "chat:repair:x", "text": "chat rule"},
        ]
        usage = [
            {
                "signature": "repair:zha:x",
                "outcome": "success",
                "incident_key": "repair:zha:x|dev1|2026-01-01",
            },
            {
                "signature": "chat:repair:x",
                "outcome": "success",
                "incident_key": "chat:repair:x|dev1|2026-01-01",
            },
        ]
        conn = _ev2_conn(entries, usage)
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="review"
        )
        filenames = [f["filename"] for f in result["files"]]
        assert not any("chat" in fn for fn in filenames)

    def test_entries_text_anonymized_in_payload(self):
        text = "Connect to 10.0.0.5 for repair."
        conn = self._conn_with_entry(text=text)
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="review"
        )
        full_content = "".join(f["content"] for f in result["files"])
        assert "10.0.0.5" not in full_content

    def test_entity_id_anonymized_in_payload(self):
        """sensor.living_room_temperature must not appear in the exported payload."""
        text = "sensor.living_room_temperature was unavailable; check integration."
        conn = self._conn_with_entry(text=text)
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="review"
        )
        full_content = "".join(f["content"] for f in result["files"])
        assert "sensor.living_room_temperature" not in full_content
        assert "<entity_" in full_content

    def test_evidence_v2_format_in_payload(self):
        conn = self._conn_with_entry()
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="review"
        )
        ev_files = [f for f in result["files"] if f["filename"].startswith("evidence/")]
        assert len(ev_files) == 1
        payload = json.loads(ev_files[0]["content"])
        assert payload["schema_version"] == 2

    def test_no_pr_opened(self):
        """generate_contribution_payload must not call _submit_blocking or submit_batch."""
        conn = self._conn_with_entry()
        with patch("utils.knowledge.kb_contributor._submit_blocking") as mock_sub:
            generate_contribution_payload(
                conn, "inst-1", "0.1.0", kb_contribute="review"
            )
        mock_sub.assert_not_called()


# ── _derive_severity ──────────────────────────────────────────────────────────


class TestDeriveSeverity:
    def test_failed_outcome_is_high(self):
        assert (
            _derive_severity("Outcome: failed\nQueries tried: none\nTools used: none")
            == "high"
        )

    def test_finish_invalid_is_high(self):
        assert _derive_severity("Outcome: finish_invalid\nQueries tried: q") == "high"

    def test_stuck_is_medium(self):
        assert _derive_severity("Outcome: stuck\nTools used: read_logs") == "medium"

    def test_error_is_medium(self):
        assert _derive_severity("Outcome: error\nTools used: none") == "medium"

    def test_other_outcome_is_low(self):
        assert _derive_severity("Outcome: some_other_thing\nTools used: none") == "low"

    def test_no_outcome_line_is_low(self):
        assert _derive_severity("Tools used: read_logs\nQueries tried: q") == "low"

    def test_empty_approach_is_low(self):
        assert _derive_severity("") == "low"


# ── build_gaps_payload ────────────────────────────────────────────────────────


def _gaps_conn(gaps: list[dict] | None = None) -> sqlite3.Connection:
    """In-memory DB with agent_strategies table, optionally pre-populated with gap rows."""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE agent_strategies ("
        "  id TEXT PRIMARY KEY,"
        "  title TEXT,"
        "  trigger_pattern TEXT,"
        "  approach TEXT,"
        "  runbook_state TEXT,"
        "  signature TEXT,"
        "  version INTEGER DEFAULT 1,"
        "  episode_refs TEXT,"
        "  created_at TEXT DEFAULT (datetime('now'))"
        ")"
    )
    for g in gaps or []:
        conn.execute(
            "INSERT INTO agent_strategies "
            "(id, title, trigger_pattern, approach, runbook_state, signature)"
            " VALUES (?, ?, ?, ?, 'gap', ?)",
            (
                g.get("id", "gap-1"),
                g.get("title", "Gap: some trigger (failed)"),
                g.get("trigger_pattern", "some trigger"),
                g.get(
                    "approach",
                    "Outcome: failed\nQueries tried: none\nTools used: read_logs",
                ),
                g["signature"],
            ),
        )
    return conn


class TestBuildGapsPayload:
    def test_no_gaps_returns_none(self):
        conn = _gaps_conn([])
        assert build_gaps_payload(conn, "inst-1") is None

    def test_missing_table_returns_none(self):
        conn = sqlite3.connect(":memory:")
        assert build_gaps_payload(conn, "inst-1") is None

    def test_returns_gap_yaml_file(self):
        conn = _gaps_conn([{"signature": "repair:*:issue", "id": "g1"}])
        result = build_gaps_payload(conn, "inst-1")
        assert result is not None
        assert result.filename == "gaps/inst-1.yaml"
        assert result.item_type == "gap"

    def test_gap_yaml_has_correct_structure(self):
        conn = _gaps_conn([{"signature": "repair:*:issue", "id": "g1"}])
        result = build_gaps_payload(conn, "inst-abc")
        payload = yaml.safe_load(result.content)
        assert payload["instance_id"] == "inst-abc"
        assert "updated_at" in payload
        assert len(payload["gaps"]) == 1
        gap = payload["gaps"][0]
        assert gap["signature"] == "repair:*:issue"
        assert "severity" in gap
        assert "occurrence_count" in gap

    def test_title_and_trigger_anonymized(self):
        conn = _gaps_conn(
            [
                {
                    "signature": "repair:*:issue",
                    "id": "g1",
                    "title": "Gap: 192.168.1.1 tripped (failed)",
                    "trigger_pattern": "192.168.1.1 config error",
                    "approach": "Outcome: failed\nTools used: read_logs",
                }
            ]
        )
        result = build_gaps_payload(conn, "inst-1")
        assert result is not None
        assert "192.168.1.1" not in result.content

    def test_chat_signature_skipped(self):
        conn = _gaps_conn([{"signature": "chat:unclassified", "id": "g1"}])
        assert build_gaps_payload(conn, "inst-1") is None

    def test_occurrence_count_per_signature(self):
        conn = _gaps_conn(
            [
                {"signature": "repair:*:issue", "id": "g1"},
                {"signature": "repair:*:issue", "id": "g2"},
                {"signature": "repair:*:issue", "id": "g3"},
            ]
        )
        result = build_gaps_payload(conn, "inst-1")
        payload = yaml.safe_load(result.content)
        assert payload["gaps"][0]["occurrence_count"] == 3

    def test_severity_derived_from_outcome(self):
        conn = _gaps_conn(
            [
                {
                    "signature": "repair:*:issue",
                    "id": "g1",
                    "approach": "Outcome: failed\nTools used: none",
                }
            ]
        )
        result = build_gaps_payload(conn, "inst-1")
        payload = yaml.safe_load(result.content)
        assert payload["gaps"][0]["severity"] == "high"

    def test_worst_severity_wins_across_rows(self):
        conn = _gaps_conn(
            [
                {
                    "signature": "repair:*:issue",
                    "id": "g1",
                    "approach": "Outcome: stuck\nTools used: none",
                },
                {
                    "signature": "repair:*:issue",
                    "id": "g2",
                    "approach": "Outcome: failed\nTools used: none",
                },
            ]
        )
        result = build_gaps_payload(conn, "inst-1")
        payload = yaml.safe_load(result.content)
        assert payload["gaps"][0]["severity"] == "high"

    def test_multiple_signatures_produce_multiple_gaps(self):
        conn = _gaps_conn(
            [
                {"signature": "repair:*:a", "id": "g1"},
                {"signature": "repair:*:b", "id": "g2"},
            ]
        )
        result = build_gaps_payload(conn, "inst-1")
        payload = yaml.safe_load(result.content)
        assert len(payload["gaps"]) == 2
        sigs = {g["signature"] for g in payload["gaps"]}
        assert sigs == {"repair:*:a", "repair:*:b"}


# ── generate_contribution_payload with gaps ───────────────────────────────────


def _full_conn(
    entries: list[dict] | None = None,
    usage: list[dict] | None = None,
    gaps: list[dict] | None = None,
) -> sqlite3.Connection:
    """In-memory DB with runbook_entries, runbook_usage, and agent_strategies."""
    conn = _ev2_conn(entries, usage)
    conn.execute(
        "CREATE TABLE agent_strategies ("
        "  id TEXT PRIMARY KEY, title TEXT, trigger_pattern TEXT,"
        "  approach TEXT, runbook_state TEXT, signature TEXT,"
        "  version INTEGER DEFAULT 1, episode_refs TEXT,"
        "  created_at TEXT DEFAULT (datetime('now'))"
        ")"
    )
    for g in gaps or []:
        conn.execute(
            "INSERT INTO agent_strategies "
            "(id, title, trigger_pattern, approach, runbook_state, signature)"
            " VALUES (?, ?, ?, ?, 'gap', ?)",
            (
                g.get("id", "gap-1"),
                g.get("title", "Gap: trigger (failed)"),
                g.get("trigger_pattern", "trigger"),
                g.get("approach", "Outcome: failed\nTools used: none"),
                g["signature"],
            ),
        )
    return conn


class TestGenerateContributionPayloadWithGaps:
    def test_gaps_included_when_agent_strategies_has_rows(self):
        conn = _full_conn(
            entries=[{"id": "u1", "signature": "repair:zha:x", "text": "rule"}],
            usage=[
                {
                    "signature": "repair:zha:x",
                    "outcome": "success",
                    "incident_key": "repair:zha:x|d1|2026-01-01",
                }
            ],
            gaps=[{"signature": "repair:*:unknown", "id": "g1"}],
        )
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="review"
        )
        filenames = [f["filename"] for f in result["files"]]
        assert any(fn.startswith("gaps/") for fn in filenames)

    def test_no_gaps_file_when_no_gap_rows(self):
        conn = _full_conn(
            entries=[{"id": "u1", "signature": "repair:zha:x", "text": "rule"}],
            usage=[
                {
                    "signature": "repair:zha:x",
                    "outcome": "success",
                    "incident_key": "repair:zha:x|d1|2026-01-01",
                }
            ],
            gaps=[],  # empty agent_strategies
        )
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="review"
        )
        filenames = [f["filename"] for f in result["files"]]
        assert not any(fn.startswith("gaps/") for fn in filenames)

    def test_gaps_absent_when_agent_strategies_missing(self):
        """When conn has no agent_strategies table, gaps file is omitted gracefully."""
        conn = _ev2_conn(
            entries=[{"id": "u1", "signature": "repair:zha:x", "text": "rule"}],
            usage=[
                {
                    "signature": "repair:zha:x",
                    "outcome": "success",
                    "incident_key": "repair:zha:x|d1|2026-01-01",
                }
            ],
        )
        # _ev2_conn has no agent_strategies — should not raise
        result = generate_contribution_payload(
            conn, "inst-1", "0.1.0", kb_contribute="review"
        )
        assert result["status"] == "review"
        filenames = [f["filename"] for f in result["files"]]
        assert not any(fn.startswith("gaps/") for fn in filenames)
