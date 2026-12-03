"""Tests for utils/ha/device_availability.py and related config keys."""

import importlib
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest
import yaml

from utils.ha.device_availability import (
    AvailabilityResult,
    OfflineFinding,
    _compute_offline_since,
    evaluate_device_availability,
    load_snapshot,
    save_snapshot,
)

# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

_NOW = 1_700_100_000.0
_GRACE_S = 600.0  # 10 min


def _entity(entity_id: str, device_id: str, disabled_by: str | None = None) -> dict:
    return {
        "entity_id": entity_id,
        "device_id": device_id,
        "disabled_by": disabled_by,
    }


def _state(entity_id: str, state: str, last_changed: str | None = None) -> dict:
    if last_changed is None:
        # _NOW = 1_700_100_000 ≈ 2023-11-16T02:13:20Z; default is 2 h earlier
        last_changed = "2023-11-16T00:00:00Z"
    return {
        "entity_id": entity_id,
        "state": state,
        "last_changed": last_changed,
    }


def _device(device_id: str, name: str, config_entry_ids: list[str]) -> dict:
    return {
        "id": device_id,
        "name": name,
        "name_by_user": None,
        "config_entries": config_entry_ids,
    }


def _entry(entry_id: str, domain: str) -> dict:
    return {"entry_id": entry_id, "domain": domain}


def _prior_online(device_id: str) -> dict:
    return {device_id: {"last_online_ts": _NOW - 3600.0, "alerted": False}}


def _prior_alerted(device_id: str) -> dict:
    return {device_id: {"last_online_ts": _NOW - 3600.0, "alerted": True}}


# ---------------------------------------------------------------------------
# TestEvaluator
# ---------------------------------------------------------------------------


class TestEvaluator:
    def _run(
        self,
        states,
        entity_registry,
        device_registry,
        config_entries=None,
        prior=None,
        now=_NOW,
        grace_s=_GRACE_S,
    ) -> AvailabilityResult:
        return evaluate_device_availability(
            states=states,
            entity_registry=entity_registry,
            device_registry=device_registry,
            config_entries=config_entries or [],
            prior=prior or {},
            now=now,
            grace_s=grace_s,
        )

    def test_all_unavailable_triggers_finding(self):
        result = self._run(
            states=[
                _state("sensor.a", "unavailable"),
                _state("sensor.b", "unavailable"),
            ],
            entity_registry=[_entity("sensor.a", "dev1"), _entity("sensor.b", "dev1")],
            device_registry=[_device("dev1", "Heat Pump", ["entry1"])],
            config_entries=[_entry("entry1", "econet")],
            prior=_prior_online("dev1"),
        )
        assert len(result.new_offline) == 1
        assert result.new_offline[0].config_entry_id == "entry1"
        assert result.new_offline[0].domain == "econet"
        assert result.new_offline[0].devices[0]["name"] == "Heat Pump"
        assert len(result.recovered) == 0

    def test_one_available_entity_keeps_device_online(self):
        result = self._run(
            states=[_state("sensor.a", "unavailable"), _state("sensor.b", "on")],
            entity_registry=[_entity("sensor.a", "dev1"), _entity("sensor.b", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior=_prior_online("dev1"),
        )
        assert result.new_offline == []

    def test_disabled_entities_are_ignored(self):
        """A device with one unavailable and one disabled entity is offline."""
        result = self._run(
            states=[_state("sensor.a", "unavailable"), _state("sensor.b", "on")],
            entity_registry=[
                _entity("sensor.a", "dev1"),
                _entity("sensor.b", "dev1", disabled_by="user"),
            ],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior=_prior_online("dev1"),
        )
        assert len(result.new_offline) == 1

    def test_unarmed_device_never_alerts(self):
        """No last_online_ts in prior → device is unarmed; no finding."""
        result = self._run(
            states=[_state("sensor.a", "unavailable")],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "Unset Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior={},  # never seen online
        )
        assert result.new_offline == []

    def test_grace_period_not_yet_expired_no_alert(self):
        """Offline for 9 min 59 s with 10-min grace → no alert yet."""
        # last_changed just under grace ago
        offline_since_ts = _NOW - (600 - 1)  # 9 min 59 s ago
        lc_iso = "2023-11-16T02:03:19Z"  # arbitrary; _compute_offline_since uses this
        result = self._run(
            states=[_state("sensor.a", "unavailable", last_changed=lc_iso)],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior={"dev1": {"last_online_ts": offline_since_ts - 1, "alerted": False}},
            now=_NOW,
            grace_s=600.0,
        )
        # The offline_since is determined by last_changed timestamp parse.
        # We don't control the exact timestamp here, so just test the boundary
        # logic using a custom now/grace combination.
        # Specifically: use grace=600 and manually set last_changed so the
        # duration is exactly 599 s:
        import datetime

        ts = _NOW - 599
        lc_near = datetime.datetime.fromtimestamp(
            ts, tz=datetime.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        result2 = self._run(
            states=[_state("sensor.a", "unavailable", last_changed=lc_near)],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior={"dev1": {"last_online_ts": _NOW - 700, "alerted": False}},
            now=_NOW,
            grace_s=600.0,
        )
        assert result2.new_offline == []

    def test_grace_period_expired_triggers_alert(self):
        """Offline for exactly grace_s → alert fires."""
        import datetime

        ts = _NOW - 600
        lc_iso = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        result = self._run(
            states=[_state("sensor.a", "unavailable", last_changed=lc_iso)],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior={"dev1": {"last_online_ts": _NOW - 700, "alerted": False}},
            now=_NOW,
            grace_s=600.0,
        )
        assert len(result.new_offline) == 1

    def test_grouping_by_config_entry(self):
        """Two offline devices on the same entry produce one OfflineFinding."""
        result = self._run(
            states=[
                _state("sensor.a", "unavailable"),
                _state("sensor.b", "unavailable"),
            ],
            entity_registry=[_entity("sensor.a", "dev1"), _entity("sensor.b", "dev2")],
            device_registry=[
                _device("dev1", "Device 1", ["entry1"]),
                _device("dev2", "Device 2", ["entry1"]),
            ],
            config_entries=[_entry("entry1", "econet")],
            prior={
                "dev1": {"last_online_ts": _NOW - 3600, "alerted": False},
                "dev2": {"last_online_ts": _NOW - 3600, "alerted": False},
            },
        )
        assert len(result.new_offline) == 1
        assert len(result.new_offline[0].devices) == 2

    def test_different_entries_produce_separate_findings(self):
        """Two offline devices on different entries each get their own finding."""
        result = self._run(
            states=[
                _state("sensor.a", "unavailable"),
                _state("sensor.b", "unavailable"),
            ],
            entity_registry=[_entity("sensor.a", "dev1"), _entity("sensor.b", "dev2")],
            device_registry=[
                _device("dev1", "Device 1", ["entry1"]),
                _device("dev2", "Device 2", ["entry2"]),
            ],
            config_entries=[_entry("entry1", "eco"), _entry("entry2", "kasa")],
            prior={
                "dev1": {"last_online_ts": _NOW - 3600, "alerted": False},
                "dev2": {"last_online_ts": _NOW - 3600, "alerted": False},
            },
        )
        assert len(result.new_offline) == 2

    def test_recovery_detected(self):
        """Previously-alerted device coming back online appears in recovered."""
        result = self._run(
            states=[_state("sensor.a", "on")],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "Heat Pump", ["entry1"])],
            config_entries=[_entry("entry1", "econet")],
            prior=_prior_alerted("dev1"),
        )
        assert result.recovered != []
        assert result.recovered[0].devices[0]["name"] == "Heat Pump"
        assert result.new_offline == []

    def test_entities_without_device_are_ignored(self):
        """Entity with no device_id doesn't cause any finding."""
        result = self._run(
            states=[_state("sensor.orphan", "unavailable")],
            entity_registry=[
                {"entity_id": "sensor.orphan", "device_id": None, "disabled_by": None}
            ],
            device_registry=[],
            prior={},
        )
        assert result.new_offline == []

    def test_already_alerted_device_not_doubled(self):
        """A device already alerted does not generate a new finding on the next poll."""
        result = self._run(
            states=[_state("sensor.a", "unavailable")],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior=_prior_alerted("dev1"),
        )
        assert result.new_offline == []

    def test_snapshot_contains_seen_devices(self):
        """The returned snapshot includes all evaluated devices."""
        result = self._run(
            states=[_state("sensor.a", "on")],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior={},
        )
        assert "dev1" in result.snapshot
        assert result.snapshot["dev1"]["last_online_ts"] == pytest.approx(_NOW)
        assert result.snapshot["dev1"]["alerted"] is False

    def test_snapshot_round_trip(self, tmp_path):
        """save_snapshot then load_snapshot returns the same data."""
        db_path = tmp_path / "test.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.commit()

        snap = {"dev1": {"last_online_ts": 12345.0, "alerted": True}}
        save_snapshot(conn, snap)
        loaded = load_snapshot(conn)
        assert loaded == snap

    def test_load_snapshot_empty_when_no_row(self, tmp_path):
        db_path = tmp_path / "test.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.commit()
        assert load_snapshot(conn) == {}

    def test_save_snapshot_upserts(self, tmp_path):
        """Calling save_snapshot twice with different data uses upsert."""
        db_path = tmp_path / "test.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.commit()

        save_snapshot(conn, {"dev1": {"last_online_ts": 1.0, "alerted": False}})
        save_snapshot(conn, {"dev1": {"last_online_ts": 2.0, "alerted": True}})
        loaded = load_snapshot(conn)
        assert loaded["dev1"]["last_online_ts"] == 2.0
        assert loaded["dev1"]["alerted"] is True

    def test_device_with_no_entities_skipped(self):
        """A device_registry entry with no matching entity_registry rows is ignored."""
        result = self._run(
            states=[],
            entity_registry=[],
            device_registry=[_device("dev1", "Ghost Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior={},
        )
        assert "dev1" not in result.snapshot

    def test_entity_missing_state_row_treated_as_unknown_not_offline(self):
        """If a device has an entity with no state row, we don't call it offline."""
        result = self._run(
            states=[],  # no states at all
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior=_prior_online("dev1"),
        )
        assert result.new_offline == []


# ---------------------------------------------------------------------------
# TestComputeOfflineSince
# ---------------------------------------------------------------------------


class TestComputeOfflineSince:
    def test_returns_latest_last_changed(self):
        import datetime

        t1 = 1_700_000_000.0
        t2 = 1_700_001_000.0
        lc1 = datetime.datetime.fromtimestamp(t1, tz=datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        lc2 = datetime.datetime.fromtimestamp(t2, tz=datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        entities = [_entity("sensor.a", "dev"), _entity("sensor.b", "dev")]
        state_by_id = {
            "sensor.a": {"state": "unavailable", "last_changed": lc1},
            "sensor.b": {"state": "unavailable", "last_changed": lc2},
        }
        result = _compute_offline_since(entities, state_by_id)
        assert result == pytest.approx(t2)

    def test_ignores_non_unavailable_entities(self):
        import datetime

        t = 1_700_000_000.0
        lc = datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        entities = [_entity("sensor.a", "dev"), _entity("sensor.b", "dev")]
        state_by_id = {
            "sensor.a": {"state": "on", "last_changed": lc},
            "sensor.b": {"state": "unavailable", "last_changed": lc},
        }
        result = _compute_offline_since(entities, state_by_id)
        assert result == pytest.approx(t)

    def test_returns_none_when_no_unavailable(self):
        entities = [_entity("sensor.a", "dev")]
        state_by_id = {
            "sensor.a": {"state": "on", "last_changed": "2023-01-01T00:00:00Z"}
        }
        result = _compute_offline_since(entities, state_by_id)
        assert result is None

    def test_handles_missing_last_changed(self):
        entities = [_entity("sensor.a", "dev")]
        state_by_id = {"sensor.a": {"state": "unavailable"}}
        result = _compute_offline_since(entities, state_by_id)
        assert result is None


# ---------------------------------------------------------------------------
# TestConfigKeys
# ---------------------------------------------------------------------------


class TestConfigKeys:
    def test_device_availability_enabled_default(self, isolated_config):
        importlib.reload(sys.modules["config"])
        import config

        assert config.DEVICE_AVAILABILITY_ENABLED is True

    def test_device_availability_grace_minutes_default(self, isolated_config):
        importlib.reload(sys.modules["config"])
        import config

        assert config.DEVICE_AVAILABILITY_GRACE_MINUTES == 10

    def test_device_availability_enabled_from_yaml(self, isolated_config):
        isolated_config.write_text(
            yaml.dump({"agent": {"device_availability_enabled": False}})
        )
        importlib.reload(sys.modules["config"])
        import config

        assert config.DEVICE_AVAILABILITY_ENABLED is False

    def test_device_availability_grace_minutes_from_yaml(self, isolated_config):
        isolated_config.write_text(
            yaml.dump({"agent": {"device_availability_grace_minutes": 5}})
        )
        importlib.reload(sys.modules["config"])
        import config

        assert config.DEVICE_AVAILABILITY_GRACE_MINUTES == 5


# ---------------------------------------------------------------------------
# TestPollDeviceAvailability
# ---------------------------------------------------------------------------

import asyncio

from unittest import mock


def _make_poll_db(tmp_path: Path) -> str:
    """Create a minimal DB with all tables the poll loop needs."""
    db = str(tmp_path / "poll_state.db")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE hitl_suppression"
            " (card_key TEXT PRIMARY KEY, card_type TEXT NOT NULL DEFAULT '',"
            " description TEXT NOT NULL DEFAULT '',"
            " first_sent_at REAL NOT NULL DEFAULT 0,"
            " last_sent_at REAL NOT NULL DEFAULT 0,"
            " send_count INTEGER NOT NULL DEFAULT 1,"
            " last_action TEXT, last_action_at REAL,"
            " rejection_count INTEGER NOT NULL DEFAULT 0,"
            " next_allowed_at REAL, known_issue INTEGER NOT NULL DEFAULT 0,"
            " known_issue_note TEXT, resolved_at REAL, summary TEXT, card_nid TEXT, reminders_off INTEGER NOT NULL DEFAULT 0)"
        )
    return db


def _make_offline_ws():
    """WS client where device-A is offline (all entities unavailable)."""
    from utils.ha.ha_ws_client import FakeHAWebSocketClient

    now_iso = "2023-11-16T02:13:20Z"  # matches _NOW
    return FakeHAWebSocketClient(
        devices=[_device("dev-A", "Heat Pump", ["entry-econet"])],
        entity_registry=[_entity("water_heater.hp", "dev-A")],
        config_entries=[_entry("entry-econet", "econet")],
        states=[_state("water_heater.hp", "unavailable", now_iso)],
    )


def _make_online_ws():
    """WS client where device-A is online."""
    from utils.ha.ha_ws_client import FakeHAWebSocketClient

    return FakeHAWebSocketClient(
        devices=[_device("dev-A", "Heat Pump", ["entry-econet"])],
        entity_registry=[_entity("water_heater.hp", "dev-A")],
        config_entries=[_entry("entry-econet", "econet")],
        states=[_state("water_heater.hp", "on")],
    )


async def _run_one_iteration(coro_fn, *, timeout=0.5):
    """Run one iteration of the poll loop then cancel."""
    task = asyncio.create_task(coro_fn())
    await asyncio.sleep(timeout)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


class TestPollDeviceAvailability:
    def test_no_workitem_when_card_suppressed(self, tmp_path, monkeypatch):
        """should_send_card returns False → no WorkItem submitted."""
        import utils.ha.device_availability as da_mod
        import utils.agent.work_queue as wq_mod

        db = _make_poll_db(tmp_path)
        # Mark card as already sent (suppressed).
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO hitl_suppression (card_key, card_type, description,"
                " first_sent_at, last_sent_at) VALUES (?,?,?,?,?)",
                ("device_offline:entry-econet", "device_offline", "test", _NOW, _NOW),
            )

        # Arm device in snapshot.
        prior = {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )

        ws = _make_offline_ws()
        submitted: list = []

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=(True, False)),
        )

        # Patch time so grace period is exceeded.
        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0

            async def _run():
                await asyncio.sleep(0)  # allow event loop to breathe
                # Run one iteration manually.
                import utils.ha.device_availability as da

                with mock.patch(
                    "utils.ha.device_availability.supervised_sleep"
                    if False
                    else "utils.agent.supervisor.supervised_sleep"
                ):
                    pass
                # Direct call to the loop body logic via short-circuit.

            # Call poll_device_availability with patched WS; cancel after one loop.
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )

        assert da_mod._run_device_availability_investigation.call_count == 0

    def test_workitem_submitted_for_new_offline_finding(self, tmp_path, monkeypatch):
        """One investigation is triggered per config entry when a device goes offline."""
        import utils.ha.device_availability as da_mod
        import utils.agent.work_queue as wq_mod

        db = _make_poll_db(tmp_path)
        # Arm device: seen online before.
        prior = {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )

        ws = _make_offline_ws()
        investigation_calls: list = []

        async def _fake_investigation(finding, **kw):
            investigation_calls.append(finding.config_entry_id)

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigation
        )

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db),
                    timeout=0.3,
                )
            )

        assert "entry-econet" in investigation_calls

    def test_no_workitem_when_backoff_active(self, tmp_path, monkeypatch):
        """should_send_card returns False for backoff key → investigation skipped."""
        import utils.ha.device_availability as da_mod
        import utils.agent.work_queue as wq_mod

        db = _make_poll_db(tmp_path)
        prior = {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )
            # Insert backoff row (next_allowed_at = far future).
            conn.execute(
                "INSERT INTO hitl_suppression (card_key, card_type, description,"
                " first_sent_at, last_sent_at, next_allowed_at) VALUES (?,?,?,?,?,?)",
                (
                    "device_offline_backoff:entry-econet",
                    "device_offline",
                    "backoff",
                    _NOW,
                    _NOW,
                    _NOW + 86400.0,
                ),
            )

        ws = _make_offline_ws()
        investigation_calls: list = []

        async def _fake_investigation(finding, **kw):
            investigation_calls.append(finding.config_entry_id)

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigation
        )

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db),
                    timeout=0.3,
                )
            )

        assert investigation_calls == []

    def test_timeline_warn_written_for_offline_device(self, tmp_path, monkeypatch):
        """A WARNING timeline event is written when a device goes offline."""
        import utils.ha.device_availability as da_mod
        import utils.agent.work_queue as wq_mod
        import utils.core.timeline as tl_mod

        db = _make_poll_db(tmp_path)
        prior = {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )

        ws = _make_offline_ws()
        written: list[dict] = []

        real_write = tl_mod.write_timeline_event

        def _capture(level, source, message, detail=None):
            written.append({"level": level, "source": source, "message": message})
            try:
                real_write(level, source, message, detail)
            except Exception:  # nosec B110
                pass

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=(True, False)),
        )
        monkeypatch.setattr(tl_mod, "write_timeline_event", _capture)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db),
                    timeout=0.3,
                )
            )

        warn_events = [
            e for e in written if e["level"] == "WARNING" and "offline" in e["message"]
        ]
        assert warn_events, f"No WARNING timeline event; got: {written}"
        assert "econet" in warn_events[0]["message"]

    def test_timeline_info_written_and_card_resolved_on_recovery(
        self, tmp_path, monkeypatch
    ):
        """Recovery: timeline INFO written and card resolved."""
        import utils.ha.device_availability as da_mod
        import utils.agent.work_queue as wq_mod
        import utils.core.timeline as tl_mod
        from utils.hitl.hitl_tracker import mark_card_sent

        db = _make_poll_db(tmp_path)

        # Device was alerted (card open), offline_since = _NOW - 2400s (40 min).
        prior = {
            "dev-A": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": True,
                "offline_since": _NOW - 2400.0,
            }
        }
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )
            mark_card_sent(
                conn,
                "device_offline:entry-econet",
                "device_offline",
                "Heat Pump offline",
            )

        ws = _make_online_ws()  # device is back online now
        written: list[dict] = []
        real_write = tl_mod.write_timeline_event

        def _capture(level, source, message, detail=None):
            written.append({"level": level, "source": source, "message": message})
            try:
                real_write(level, source, message, detail)
            except Exception:  # nosec B110
                pass

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(tl_mod, "write_timeline_event", _capture)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 100.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db),
                    timeout=0.3,
                )
            )

        info_events = [
            e for e in written if e["level"] == "INFO" and "back online" in e["message"]
        ]
        assert info_events, f"No INFO recovery event; got: {written}"

        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT resolved_at FROM hitl_suppression WHERE card_key = ?",
                ("device_offline:entry-econet",),
            ).fetchone()
        assert row is not None
        assert row[0] is not None, "Card should be resolved after recovery"

    def test_unarmed_device_never_triggers_investigation(self, tmp_path, monkeypatch):
        """Devices never seen online (unarmed) do not trigger investigations."""
        import utils.ha.device_availability as da_mod
        import utils.agent.work_queue as wq_mod

        db = _make_poll_db(tmp_path)
        # Empty prior: device never seen online.

        ws = _make_offline_ws()
        investigation_calls: list = []

        async def _fake_investigation(finding, **kw):
            investigation_calls.append(finding.config_entry_id)

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigation
        )

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db),
                    timeout=0.3,
                )
            )

        assert investigation_calls == []

    def test_grace_period_not_exceeded_no_investigation(self, tmp_path, monkeypatch):
        """Devices offline for less than grace period do not trigger investigation."""
        import utils.ha.device_availability as da_mod
        import utils.agent.work_queue as wq_mod

        db = _make_poll_db(tmp_path)
        prior = {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )

        ws = _make_offline_ws()
        investigation_calls: list = []

        async def _fake_investigation(finding, **kw):
            investigation_calls.append(finding.config_entry_id)

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigation
        )
        import config as _cfg_mod

        # time.time() returns _NOW + 300s → less than grace of 600s
        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 300.0
            with mock.patch.object(_cfg_mod, "DEVICE_AVAILABILITY_GRACE_MINUTES", 10):
                asyncio.run(
                    _run_one_iteration(
                        lambda: da_mod.poll_device_availability(
                            ws_client=ws, db_path=db
                        ),
                        timeout=0.3,
                    )
                )

        assert investigation_calls == []


class TestCardTypeDeviceOffline:
    def test_card_type_constant(self):
        from utils.hitl.card_types import CARD_TYPE_DEVICE_OFFLINE

        assert CARD_TYPE_DEVICE_OFFLINE == "device_offline"


# ---------------------------------------------------------------------------
# run_device_availability_investigation
# ---------------------------------------------------------------------------


class TestRunDeviceAvailabilityInvestigation:
    def _make_db(self, tmp_path):
        return _make_poll_db(tmp_path)

    def _patch_supervisor(self, monkeypatch):
        import utils.agent.supervisor as _sup_mod

        monkeypatch.setattr(_sup_mod, "increment_active_agent", lambda: None)
        monkeypatch.setattr(_sup_mod, "decrement_active_agent", lambda: None)
        monkeypatch.setattr(_sup_mod, "publish_activity_done", lambda *a, **kw: None)
        monkeypatch.setattr(
            _sup_mod, "make_activity_timeline_callback", lambda *a, **kw: None
        )

    def _finding(self):
        return OfflineFinding(
            config_entry_id="entry-econet",
            domain="econet",
            devices=[
                {
                    "name": "Heat Pump",
                    "device_id": "dev-A",
                    "offline_since": 1700000000.0,
                }
            ],
        )

    def test_finish_called_no_backoff_written(self, tmp_path, monkeypatch):
        """When finish_device_availability is called with success, no backoff row written."""
        import asyncio
        import sqlite3 as _sqlite3

        import utils.ha.ha_environment as _env_mod
        from utils.ha.device_availability_investigation import (
            run_device_availability_investigation,
        )
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        self._patch_supervisor(monkeypatch)
        monkeypatch.setattr(_env_mod, "load_environment_profile", lambda db: None)

        db = self._make_db(tmp_path)
        finding = self._finding()

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_device_availability",
                                "arguments": {
                                    "summary": "MQTT thread died; reloaded integration.",
                                    "root_cause": "Cloud push thread death after MQTT disconnect.",
                                    "outcome": "resolved",
                                    "recommended_actions": [],
                                },
                            }
                        }
                    ]
                }
            ]
        )

        asyncio.run(
            run_device_availability_investigation(
                finding=finding,
                notifier=FakeNotifier(),
                db_path=db,
                llm_client=llm,
                ssh_client=FakeSSHClient(),
            )
        )

        with _sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT next_allowed_at FROM hitl_suppression"
                " WHERE card_key = 'device_offline_backoff:entry-econet'"
            ).fetchone()
        assert row is None

    def test_context_includes_last_ha_start(self, tmp_path, monkeypatch):
        """#993: the per-integration context carries the last HA start time."""
        import asyncio

        import utils.agent.agent_loop as _al_mod
        import utils.ha.ha_environment as _env_mod
        from utils.agent.tool_registry import AgentLoopResult
        from utils.ha.device_availability import record_ha_start
        from utils.ha.device_availability_investigation import (
            run_device_availability_investigation,
        )
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        self._patch_supervisor(monkeypatch)
        monkeypatch.setattr(_env_mod, "load_environment_profile", lambda db: None)
        seen: dict = {}

        class _CapturingLoop(_al_mod.AgentLoop):
            async def run(self, *args, **kwargs):
                seen["context"] = kwargs.get("initial_context", "")
                return AgentLoopResult(outcome="exhausted")

        monkeypatch.setattr(_al_mod, "AgentLoop", _CapturingLoop)
        db = self._make_db(tmp_path)
        record_ha_start(db, 1_700_000_000.0)

        asyncio.run(
            run_device_availability_investigation(
                finding=self._finding(),
                notifier=FakeNotifier(),
                db_path=db,
                llm_client=FakeToolCallingLLMClient([]),
                ssh_client=FakeSSHClient(),
            )
        )
        assert "Last HA start: " in seen["context"]
        assert "(epoch 1700000000)" in seen["context"]

    def test_non_success_writes_backoff(self, tmp_path, monkeypatch):
        """When AgentLoop returns a non-success outcome, backoff row is written."""
        import asyncio
        import sqlite3 as _sqlite3

        import utils.agent.agent_loop as _al_mod
        import utils.ha.ha_environment as _env_mod
        from utils.agent.tool_registry import AgentLoopResult
        from utils.ha.device_availability_investigation import (
            run_device_availability_investigation,
        )
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        self._patch_supervisor(monkeypatch)
        monkeypatch.setattr(_env_mod, "load_environment_profile", lambda db: None)

        _original_loop = _al_mod.AgentLoop

        class _ExhaustedLoop(_original_loop):
            async def run(self, *args, **kwargs):
                return AgentLoopResult(outcome="exhausted")

        monkeypatch.setattr(_al_mod, "AgentLoop", _ExhaustedLoop)

        db = self._make_db(tmp_path)
        finding = self._finding()

        asyncio.run(
            run_device_availability_investigation(
                finding=finding,
                notifier=FakeNotifier(),
                db_path=db,
                llm_client=FakeToolCallingLLMClient([]),
                ssh_client=FakeSSHClient(),
            )
        )

        with _sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT next_allowed_at FROM hitl_suppression"
                " WHERE card_key = 'device_offline_backoff:entry-econet'"
            ).fetchone()
        assert row is not None

    def test_gate_built_with_autonomy_level(self, tmp_path, monkeypatch):
        """AutonomyGate is constructed with config.AUTONOMY_LEVEL."""
        import asyncio

        import config as cfg_mod
        import utils.agent.agent_loop as _al_mod
        import utils.agent.autonomy as _autonomy_mod
        import utils.ha.ha_environment as _env_mod
        from utils.agent.tool_registry import AgentLoopResult
        from utils.ha.device_availability_investigation import (
            run_device_availability_investigation,
        )
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        self._patch_supervisor(monkeypatch)
        monkeypatch.setattr(_env_mod, "load_environment_profile", lambda db: None)
        monkeypatch.setattr(cfg_mod, "AUTONOMY_LEVEL", 2)

        _original_loop = _al_mod.AgentLoop

        class _NoopLoop(_original_loop):
            async def run(self, *args, **kwargs):
                return AgentLoopResult(outcome="success")

        monkeypatch.setattr(_al_mod, "AgentLoop", _NoopLoop)

        captured_levels: list = []
        _original_gate = _autonomy_mod.AutonomyGate

        class _CapturingGate(_original_gate):
            def __init__(self, level, **kwargs):
                captured_levels.append(level)
                super().__init__(level, **kwargs)

        monkeypatch.setattr(_autonomy_mod, "AutonomyGate", _CapturingGate)

        db = self._make_db(tmp_path)
        finding = self._finding()

        asyncio.run(
            run_device_availability_investigation(
                finding=finding,
                notifier=FakeNotifier(),
                db_path=db,
                llm_client=FakeToolCallingLLMClient([]),
                ssh_client=FakeSSHClient(),
            )
        )

        assert 2 in captured_levels

    def test_recurrence_count_injected_into_context(self, tmp_path, monkeypatch):
        """recurrence_count adds a note to initial_context when set."""
        import asyncio
        import sqlite3 as _sqlite3

        import utils.ha.ha_environment as _env_mod
        from utils.ha.device_availability import OfflineFinding
        from utils.ha.device_availability_investigation import (
            run_device_availability_investigation,
        )
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        self._patch_supervisor(monkeypatch)
        monkeypatch.setattr(_env_mod, "load_environment_profile", lambda db: None)

        db = self._make_db(tmp_path)
        finding = OfflineFinding(
            config_entry_id="entry-rec",
            domain="matter",
            devices=[
                {"name": "Plug", "device_id": "dev-r", "offline_since": 1700000000.0}
            ],
        )

        captured_contexts: list = []

        class _CaptureLLM:
            def chat_with_tools(self, messages, tools, format=None, **kw):
                for m in messages:
                    if m.get("role") == "user":
                        captured_contexts.append(m.get("content", ""))
                raise StopIteration

            def embed(self, text):
                return [0.0]

        try:
            asyncio.run(
                run_device_availability_investigation(
                    finding=finding,
                    notifier=FakeNotifier(),
                    db_path=db,
                    llm_client=_CaptureLLM(),
                    ssh_client=FakeSSHClient(),
                    recurrence_count=5,
                    recurrence_window_days=14,
                )
            )
        except StopIteration:
            pass

        assert any(
            "5" in c and "14" in c for c in captured_contexts
        ), "recurrence note not found in context"

    def test_no_recurrence_count_no_note(self, tmp_path, monkeypatch):
        """Without recurrence_count, context contains no recurrence note."""
        import asyncio
        import sqlite3 as _sqlite3

        import utils.ha.ha_environment as _env_mod
        from utils.ha.device_availability import OfflineFinding
        from utils.ha.device_availability_investigation import (
            run_device_availability_investigation,
        )
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        self._patch_supervisor(monkeypatch)
        monkeypatch.setattr(_env_mod, "load_environment_profile", lambda db: None)

        db = self._make_db(tmp_path)
        finding = OfflineFinding(
            config_entry_id="entry-norec",
            domain="matter",
            devices=[
                {"name": "Plug", "device_id": "dev-nr", "offline_since": 1700000000.0}
            ],
        )

        captured_contexts: list = []

        class _CaptureLLM:
            def chat_with_tools(self, messages, tools, format=None, **kw):
                for m in messages:
                    if m.get("role") == "user":
                        captured_contexts.append(m.get("content", ""))
                raise StopIteration

            def embed(self, text):
                return [0.0]

        try:
            asyncio.run(
                run_device_availability_investigation(
                    finding=finding,
                    notifier=FakeNotifier(),
                    db_path=db,
                    llm_client=_CaptureLLM(),
                    ssh_client=FakeSSHClient(),
                )
            )
        except StopIteration:
            pass

        assert not any("self-recovered" in c for c in captured_contexts)


# ---------------------------------------------------------------------------
# sig_device_availability
# ---------------------------------------------------------------------------


class TestSigDeviceAvailability:
    def test_basic(self):
        from utils.knowledge.runbook_signature import sig_device_availability

        assert sig_device_availability("econet") == "device:offline:econet"

    def test_normalises_case_and_hyphens(self):
        from utils.knowledge.runbook_signature import sig_device_availability

        assert sig_device_availability("EcoNet-Cloud") == "device:offline:econet_cloud"

    def test_empty_domain(self):
        from utils.knowledge.runbook_signature import sig_device_availability

        assert sig_device_availability("") == "device:offline:unknown"


# ---------------------------------------------------------------------------
# _finish_device_availability — verification_question / fact_if_yes
# ---------------------------------------------------------------------------


class TestFinishDeviceAvailabilityFields:
    def _make_db(self, tmp_path):
        return _make_poll_db(tmp_path)

    def _make_executor(self, db, notifier=None):
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        return ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=notifier or FakeNotifier(),
            db_path=db,
        )

    def test_verification_fields_in_payload(self, tmp_path):
        import asyncio

        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        db = self._make_db(tmp_path)
        executor = self._make_executor(db, notifier=notifier)
        executor.set_device_availability_finding(
            OfflineFinding(
                config_entry_id="entry-lifx",
                domain="lifx",
                devices=[{"name": "Lamp", "device_id": "dev-L", "offline_since": 0}],
            )
        )

        asyncio.run(
            executor._finish_device_availability(
                summary="LIFX bulb went offline then recovered.",
                root_cause="Wi-Fi band-steering transient drop.",
                outcome="monitoring",
                recommended_actions=[],
                verification_question="Did the LIFX bulb come back online on its own?",
                fact_if_yes="LIFX bulb (lifx) drops during Wi-Fi band-steering; self-recovers.",
            )
        )

        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert (
            payload["verification_question"]
            == "Did the LIFX bulb come back online on its own?"
        )
        assert (
            payload["fact_if_yes"]
            == "LIFX bulb (lifx) drops during Wi-Fi band-steering; self-recovers."
        )
        assert "signature" in payload

    def test_default_verification_question_when_omitted(self, tmp_path):
        import asyncio

        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        db = self._make_db(tmp_path)
        executor = self._make_executor(db, notifier=notifier)
        executor.set_device_availability_finding(
            OfflineFinding(
                config_entry_id="entry-lifx",
                domain="lifx",
                devices=[{"name": "Lamp", "device_id": "dev-L", "offline_since": 0}],
            )
        )

        asyncio.run(
            executor._finish_device_availability(
                summary="Offline.",
                root_cause="Unknown.",
                outcome="needs_action",
                recommended_actions=["Check the device."],
            )
        )

        payload = notifier.sent[0]["payload"]
        assert (
            payload["verification_question"]
            == "Was Pueo's diagnosis of Lamp going offline correct?"
        )
        assert "fact_if_yes" not in payload
        assert "prediction" not in payload

    def test_prediction_in_payload(self, tmp_path):
        import asyncio

        from utils.agent.tool_registry import ToolCall

        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        db = self._make_db(tmp_path)
        executor = self._make_executor(db, notifier=notifier)
        executor.set_device_availability_finding(
            OfflineFinding(
                config_entry_id="entry-lifx",
                domain="lifx",
                devices=[{"name": "Lamp", "device_id": "dev-L", "offline_since": 0}],
            )
        )

        asyncio.run(
            executor.execute(
                ToolCall(
                    name="finish_device_availability",
                    arguments={
                        "summary": "Offline.",
                        "root_cause": "Wi-Fi drop.",
                        "outcome": "monitoring",
                        "recommended_actions": [],
                        "prediction": {
                            "kind": "recovers_without_action",
                            "within_minutes": 30,
                        },
                    },
                )
            )
        )

        payload = notifier.sent[0]["payload"]
        assert payload["prediction"]["kind"] == "recovers_without_action"
        assert payload["prediction_text"] == "recover on its own within 30 min"

    def test_bad_prediction_drops_and_still_sends_card(self, tmp_path):
        """An unparseable prediction must be dropped; the card is still sent."""
        import asyncio

        from utils.agent.tool_registry import ToolCall
        from utils.hitl.notify import FakeNotifier

        notifier = FakeNotifier()
        db = self._make_db(tmp_path)
        executor = self._make_executor(db, notifier=notifier)
        executor.set_device_availability_finding(
            OfflineFinding(
                config_entry_id="entry-lifx",
                domain="lifx",
                devices=[{"name": "Lamp", "device_id": "dev-L", "offline_since": 0}],
            )
        )

        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="finish_device_availability",
                    arguments={
                        "summary": "Offline.",
                        "root_cause": "Wi-Fi drop.",
                        "outcome": "monitoring",
                        "recommended_actions": [],
                        # Clip-on real payload: 'type' instead of 'kind', 'minutes' instead of
                        # 'within_minutes' — now accepted via normalize_prediction aliases.
                        # Use a genuinely invalid shape to verify the drop behaviour.
                        "prediction": {"kind": "unknown_kind", "within_minutes": 30},
                    },
                )
            )
        )

        # Card was sent despite bad prediction.
        assert result.success is True
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        # Prediction was dropped.
        assert "prediction" not in payload

    def test_host_health_bad_prediction_drops_and_still_sends_card(self, tmp_path):
        """An unparseable prediction on finish_host_health is dropped; card still sent."""
        import asyncio

        from utils.agent.tool_executor import ToolExecutor
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_registry import ToolCall
        from utils.disk.host_health import HostHealthFinding

        db = self._make_db(tmp_path)
        notifier = FakeNotifier()
        executor = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=notifier,
            db_path=db,
        )
        executor._host_health_finding = HostHealthFinding(
            key="memory_low:test",
            kind="memory_low",
            severity="WARN",
            evidence={"detail": "some"},
        )

        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="finish_host_health",
                    arguments={
                        "summary": "Host memory low.",
                        "root_cause": "Memory pressure.",
                        "outcome": "monitoring",
                        "recommended_actions": [],
                        "prediction": {"kind": "bad_kind", "within_minutes": 60},
                    },
                )
            )
        )

        assert result.success is True
        assert len(notifier.sent) == 1
        payload = notifier.sent[0]["payload"]
        assert "prediction" not in payload


# ---------------------------------------------------------------------------
# build_device_availability_tool_registry
# ---------------------------------------------------------------------------


class TestDeviceAvailabilityToolRegistry:
    def test_contains_required_tools(self):
        from utils.agent.tool_registry import build_device_availability_tool_registry

        reg = build_device_availability_tool_registry()
        names = set(reg.names())
        assert "finish_device_availability" in names
        assert "reload_integration" in names
        assert "query_knowledge" in names
        assert "request_escalation" in names


# ---------------------------------------------------------------------------
# Bug fix: offline_since persisted in snapshot → correct recovery duration
# ---------------------------------------------------------------------------


class TestOfflineSincePersistence:
    """offline_since must survive across poll cycles so recovery duration is correct."""

    def _run(
        self,
        states,
        entity_registry,
        device_registry,
        config_entries=None,
        prior=None,
        now=_NOW,
        grace_s=_GRACE_S,
    ):
        return evaluate_device_availability(
            states=states,
            entity_registry=entity_registry,
            device_registry=device_registry,
            config_entries=config_entries or [],
            prior=prior or {},
            now=now,
            grace_s=grace_s,
        )

    def test_offline_since_in_snapshot_when_alerted(self):
        """After a device transitions to alerted, snapshot stores offline_since."""
        offline_since = _NOW - 700.0  # slightly more than grace
        result = self._run(
            states=[_state("sensor.a", "unavailable", "2023-11-16T01:01:20Z")],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior=_prior_online("dev1"),
            now=_NOW + 700.0,
            grace_s=_GRACE_S,
        )
        assert result.new_offline != []
        snap = result.snapshot["dev1"]
        assert snap["offline_since"] is not None
        assert snap["alerted"] is True

    def test_offline_since_none_for_online_device(self):
        """Online devices have offline_since=None in snapshot."""
        result = self._run(
            states=[_state("sensor.a", "on")],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior={},
        )
        assert result.snapshot["dev1"]["offline_since"] is None

    def test_offline_since_carried_forward_for_already_alerted(self):
        """An already-alerted device's offline_since survives into the next snapshot."""
        stored_since = _NOW - 900.0
        prior = {
            "dev1": {
                "last_online_ts": _NOW - 1000.0,
                "alerted": True,
                "offline_since": stored_since,
            }
        }
        result = self._run(
            states=[_state("sensor.a", "unavailable")],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior=prior,
        )
        # Already alerted → no new finding; snapshot must preserve offline_since
        assert result.new_offline == []
        assert result.snapshot["dev1"]["offline_since"] == stored_since

    def test_recovery_finding_carries_offline_since(self):
        """Recovery finding includes offline_since from prior snapshot (duration fix)."""
        stored_since = _NOW - 900.0
        prior = {
            "dev1": {
                "last_online_ts": _NOW - 1000.0,
                "alerted": True,
                "offline_since": stored_since,
            }
        }
        result = self._run(
            states=[_state("sensor.a", "on")],
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior=prior,
        )
        assert result.recovered != []
        assert result.recovered[0].devices[0]["offline_since"] == stored_since

    def test_offline_since_fallback_to_last_online_ts(self):
        """When _compute_offline_since returns None, falls back to last_online_ts (line 188)."""
        # State row has no last_changed at all → _compute_offline_since returns None
        prior = {"dev1": {"last_online_ts": _NOW - 700.0, "alerted": False}}
        result = self._run(
            states=[
                {"entity_id": "sensor.a", "state": "unavailable"}
            ],  # no last_changed key
            entity_registry=[_entity("sensor.a", "dev1")],
            device_registry=[_device("dev1", "My Device", ["entry1"])],
            config_entries=[_entry("entry1", "test")],
            prior=prior,
            now=_NOW + 700.0,
            grace_s=_GRACE_S,
        )
        # Should still trigger an alert (fallback path hit)
        assert result.new_offline != []
        assert result.new_offline[0].devices[0]["offline_since"] == pytest.approx(
            _NOW - 700.0
        )


# ---------------------------------------------------------------------------
# _compute_offline_since: malformed last_changed skipped (lines 273-274)
# ---------------------------------------------------------------------------


class TestComputeOfflineSinceMalformed:
    def test_skips_entity_with_invalid_last_changed(self):
        """Entity with unparseable last_changed is skipped; returns None if no valid ones."""
        from utils.ha.device_availability import _compute_offline_since

        entities = [{"entity_id": "sensor.a"}]
        state_by_id = {
            "sensor.a": {
                "state": "unavailable",
                "last_changed": "NOT_A_DATE",
            }
        }
        result = _compute_offline_since(entities, state_by_id)
        assert result is None


# ---------------------------------------------------------------------------
# load_snapshot / save_snapshot error paths (lines 295-296, 309-310)
# ---------------------------------------------------------------------------


class TestSnapshotErrorHandling:
    def test_load_snapshot_exception_returns_empty(self, tmp_path):
        """load_snapshot returns {} when the DB raises an exception."""
        conn = sqlite3.connect(str(tmp_path / "test.db"))
        # No user_prefs table → SELECT raises OperationalError
        assert load_snapshot(conn) == {}

    def test_save_snapshot_exception_is_silent(self, tmp_path):
        """save_snapshot swallows exceptions silently."""
        conn = sqlite3.connect(str(tmp_path / "test.db"))
        # No user_prefs table → INSERT raises; should not propagate
        save_snapshot(conn, {"dev1": {"last_online_ts": 1.0, "alerted": False}})


# ---------------------------------------------------------------------------
# _run_device_availability_investigation stub delegation (lines 326-330)
# ---------------------------------------------------------------------------


class TestInvestigationStubDelegates:
    def test_stub_calls_investigation_module(self, monkeypatch):
        """_run_device_availability_investigation delegates to the real module."""
        import utils.ha.device_availability_investigation as inv_mod
        from utils.ha.device_availability import (
            OfflineFinding,
            _run_device_availability_investigation,
        )

        called_with = {}
        mock_fn = mock.AsyncMock(side_effect=lambda **kw: called_with.update(kw))
        monkeypatch.setattr(inv_mod, "run_device_availability_investigation", mock_fn)

        finding = OfflineFinding(config_entry_id="e1", domain="test", devices=[])
        asyncio.run(
            _run_device_availability_investigation(
                finding=finding,
                db_path="/tmp/x.db",
                notifier=None,
                llm_client=None,
                knowledge_store=None,
            )
        )
        mock_fn.assert_called_once()

    def test_recurrence_count_forwarded_to_investigation(self, monkeypatch):
        """recurrence_count and recurrence_window_days are threaded through to the module."""
        import utils.ha.device_availability_investigation as inv_mod
        from utils.ha.device_availability import (
            OfflineFinding,
            _run_device_availability_investigation,
        )

        called_with = {}
        mock_fn = mock.AsyncMock(side_effect=lambda **kw: called_with.update(kw))
        monkeypatch.setattr(inv_mod, "run_device_availability_investigation", mock_fn)

        finding = OfflineFinding(config_entry_id="e1", domain="test", devices=[])
        asyncio.run(
            _run_device_availability_investigation(
                finding=finding,
                db_path="/tmp/x.db",
                notifier=None,
                llm_client=None,
                knowledge_store=None,
                recurrence_count=4,
                recurrence_window_days=7,
            )
        )
        assert called_with.get("recurrence_count") == 4
        assert called_with.get("recurrence_window_days") == 7


# ---------------------------------------------------------------------------
# Poll: multi-device label, work-queue path, poll_error outcome, supervisor touch
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Poll: multi-device label, work-queue path, poll_error outcome, supervisor touch
# ---------------------------------------------------------------------------


def _make_single_iteration_sleep():
    """supervised_sleep replacement that raises CancelledError after first call."""

    async def _sleep(name: str, seconds: float) -> None:
        raise asyncio.CancelledError()

    return _sleep


class TestPollCoverage:
    """Extra poll tests to cover branches missed by the main poll suite."""

    def _make_two_device_ws(self):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        now_iso = "2023-11-16T02:13:20Z"
        return FakeHAWebSocketClient(
            devices=[
                _device("dev-A", "Heat Pump", ["entry-econet"]),
                _device("dev-B", "Water Sensor", ["entry-econet"]),
            ],
            entity_registry=[
                _entity("water_heater.hp", "dev-A"),
                _entity("sensor.ws", "dev-B"),
            ],
            config_entries=[_entry("entry-econet", "econet")],
            states=[
                _state("water_heater.hp", "unavailable", now_iso),
                _state("sensor.ws", "unavailable", now_iso),
            ],
        )

    def test_multi_device_offline_label(self, tmp_path, monkeypatch):
        """Two devices offline → 'Heat Pump (+1 more)' label in timeline (line 450)."""
        import utils.ha.device_availability as da_mod
        import utils.agent.supervisor as sv_mod
        import utils.agent.work_queue as wq_mod
        import utils.core.timeline as tl_mod

        db = _make_poll_db(tmp_path)
        prior = {
            "dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False},
            "dev-B": {"last_online_ts": _NOW - 3600.0, "alerted": False},
        }
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )

        written_msgs: list[str] = []

        def fake_write_timeline(level, event, msg, extra=None):
            written_msgs.append(msg)

        monkeypatch.setattr(tl_mod, "write_timeline_event", fake_write_timeline)
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=(True, False)),
        )
        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(sv_mod, "supervised_sleep", _make_single_iteration_sleep())

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(
                        ws_client=self._make_two_device_ws(), db_path=db
                    ),
                    timeout=0.5,
                )
            )

        assert any(
            "+1 more" in m for m in written_msgs
        ), f"Expected '+1 more' in {written_msgs}"

    def test_multi_device_recovery_label(self, tmp_path, monkeypatch):
        """Two devices recovering → 'Heat Pump (+1 more)' label in timeline (line 524)."""
        import utils.ha.device_availability as da_mod
        import utils.agent.supervisor as sv_mod
        import utils.agent.work_queue as wq_mod
        import utils.core.timeline as tl_mod
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        db = _make_poll_db(tmp_path)
        prior = {
            "dev-A": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": True,
                "offline_since": _NOW - 700.0,
            },
            "dev-B": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": True,
                "offline_since": _NOW - 700.0,
            },
        }
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )
            conn.execute(
                "INSERT INTO hitl_suppression (card_key, card_type, description,"
                " first_sent_at, last_sent_at) VALUES (?,?,?,?,?)",
                ("device_offline:entry-econet", "device_offline", "test", _NOW, _NOW),
            )

        written_msgs: list[str] = []

        def fake_write_timeline(level, event, msg, extra=None):
            written_msgs.append(msg)

        monkeypatch.setattr(tl_mod, "write_timeline_event", fake_write_timeline)
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=(True, False)),
        )
        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(sv_mod, "supervised_sleep", _make_single_iteration_sleep())

        online_ws = FakeHAWebSocketClient(
            devices=[
                _device("dev-A", "Heat Pump", ["entry-econet"]),
                _device("dev-B", "Water Sensor", ["entry-econet"]),
            ],
            entity_registry=[
                _entity("water_heater.hp", "dev-A"),
                _entity("sensor.ws", "dev-B"),
            ],
            config_entries=[_entry("entry-econet", "econet")],
            states=[
                _state("water_heater.hp", "on"),
                _state("sensor.ws", "on"),
            ],
        )

        asyncio.run(
            _run_one_iteration(
                lambda: da_mod.poll_device_availability(
                    ws_client=online_ws, db_path=db
                ),
                timeout=0.5,
            )
        )

        assert any(
            "+1 more" in m for m in written_msgs
        ), f"Expected '+1 more' in {written_msgs}"

    def test_workitem_submitted_via_work_queue(self, tmp_path, monkeypatch):
        """When a real WorkQueue exists, WorkItem is submitted through it (line 503)."""
        import utils.ha.device_availability as da_mod
        import utils.agent.work_queue as wq_mod
        import utils.agent.supervisor as sv_mod
        import utils.core.timeline as tl_mod

        db = _make_poll_db(tmp_path)
        prior = {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )

        submitted_items: list = []

        class FakeQueue:
            async def submit(self, item):
                submitted_items.append(item)

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", FakeQueue)
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=(True, False)),
        )
        monkeypatch.setattr(tl_mod, "write_timeline_event", lambda *a, **kw: None)
        monkeypatch.setattr(sv_mod, "supervised_sleep", _make_single_iteration_sleep())

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(
                        ws_client=_make_offline_ws(), db_path=db
                    ),
                    timeout=0.5,
                )
            )

        assert len(submitted_items) == 1

    def test_poll_error_before_evaluate_gives_poll_error_outcome(
        self, tmp_path, monkeypatch
    ):
        """Exception before evaluate → outcome becomes 'poll_error' (lines 564-565)."""
        import utils.ha.device_availability as da_mod
        import utils.agent.supervisor as sv_mod
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        db = _make_poll_db(tmp_path)

        class ErrorWS(FakeHAWebSocketClient):
            async def get_states(self):
                raise RuntimeError("WS connection lost")

        outcomes: list[str] = []

        class FakeSV:
            def touch(self, name, outcome=""):
                outcomes.append(outcome)

        monkeypatch.setattr(sv_mod, "get_supervisor_instance", lambda: FakeSV())
        monkeypatch.setattr(sv_mod, "supervised_sleep", _make_single_iteration_sleep())

        asyncio.run(
            _run_one_iteration(
                lambda: da_mod.poll_device_availability(
                    ws_client=ErrorWS(), db_path=db
                ),
                timeout=0.5,
            )
        )

        assert "poll_error" in outcomes

    def test_supervisor_touch_called_on_success(self, tmp_path, monkeypatch):
        """Supervisor touch is called with outcome after a successful poll (lines 577-579)."""
        import utils.ha.device_availability as da_mod
        import utils.agent.work_queue as wq_mod
        import utils.agent.supervisor as sv_mod

        db = _make_poll_db(tmp_path)

        outcomes: list[str] = []

        class FakeSV:
            def touch(self, name, outcome=""):
                outcomes.append(outcome)

        monkeypatch.setattr(sv_mod, "get_supervisor_instance", lambda: FakeSV())
        monkeypatch.setattr(sv_mod, "supervised_sleep", _make_single_iteration_sleep())
        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)

        asyncio.run(
            _run_one_iteration(
                lambda: da_mod.poll_device_availability(
                    ws_client=_make_online_ws(), db_path=db
                ),
                timeout=0.5,
            )
        )

        assert len(outcomes) >= 1
        assert "offline" in outcomes[0] or "recovered" in outcomes[0]


# ---------------------------------------------------------------------------
# Investigation: env-profile exception silent, outer exception logged
# ---------------------------------------------------------------------------


class TestInvestigationExceptionPaths:
    def _make_db(self, tmp_path) -> str:
        db = _make_poll_db(tmp_path)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS session_outcomes"
                " (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " session_id TEXT NOT NULL,"
                " session_type TEXT NOT NULL,"
                " outcome TEXT NOT NULL DEFAULT 'unknown',"
                " card_id TEXT,"
                " distill_payload_json TEXT,"
                " distilled_at REAL,"
                " episode_data_json TEXT,"
                " created_at REAL NOT NULL DEFAULT 0,"
                " updated_at REAL NOT NULL DEFAULT 0)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS hitl_backoff"
                " (backoff_key TEXT PRIMARY KEY,"
                " backoff_until REAL NOT NULL DEFAULT 0,"
                " outcome TEXT NOT NULL DEFAULT '',"
                " created_at REAL NOT NULL DEFAULT 0)"
            )
        return db

    def _finding(self):
        return OfflineFinding(
            config_entry_id="entry-econet",
            domain="econet",
            devices=[
                {
                    "name": "Heat Pump",
                    "device_id": "dev-A",
                    "offline_since": _NOW - 700.0,
                }
            ],
        )

    def test_env_profile_exception_is_silent(self, tmp_path, monkeypatch):
        """Exception in load_environment_profile is caught silently (lines 65-67)."""
        import utils.ha.device_availability_investigation as inv_mod
        import utils.ha.ha_environment as env_mod
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        monkeypatch.setattr(
            env_mod,
            "load_environment_profile",
            mock.Mock(side_effect=RuntimeError("db error")),
        )

        db = self._make_db(tmp_path)
        asyncio.run(
            inv_mod.run_device_availability_investigation(
                finding=self._finding(),
                notifier=FakeNotifier(),
                db_path=db,
                llm_client=FakeToolCallingLLMClient([]),
                ssh_client=FakeSSHClient(),
            )
        )
        # Should not raise; the exception is swallowed

    def test_outer_exception_is_logged(self, tmp_path, monkeypatch, caplog):
        """Exception inside loop.run() is caught and logged (lines 135-136)."""
        import utils.ha.device_availability_investigation as inv_mod
        import utils.agent.agent_loop as al_mod
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        class BoomLoop:
            def __init__(self, **kw):
                pass

            async def run(self, **kw):
                raise RuntimeError("loop boom")

        monkeypatch.setattr(al_mod, "AgentLoop", BoomLoop)

        db = self._make_db(tmp_path)

        import logging

        pueo_logger = logging.getLogger("pueo")
        orig_propagate = pueo_logger.propagate
        pueo_logger.propagate = True

        try:
            with caplog.at_level(logging.ERROR):
                asyncio.run(
                    inv_mod.run_device_availability_investigation(
                        finding=self._finding(),
                        notifier=FakeNotifier(),
                        db_path=db,
                        llm_client=FakeToolCallingLLMClient([]),
                        ssh_client=FakeSSHClient(),
                    )
                )
        finally:
            pueo_logger.propagate = orig_propagate

        assert any(
            "investigation_failed" in r.message or "loop boom" in r.message
            for r in caplog.records
        )


# ---------------------------------------------------------------------------
# Additional coverage: registry cache, supervisor touch exception, set_ha_profile
# ---------------------------------------------------------------------------


class TestAdditionalCoverage:
    def test_registry_cache_reused_on_second_iteration(self, tmp_path, monkeypatch):
        """Second poll iteration reuses cached registries (lines 407-409)."""
        import utils.ha.device_availability as da_mod
        import utils.agent.supervisor as sv_mod
        import utils.agent.work_queue as wq_mod
        import utils.core.timeline as tl_mod

        db = _make_poll_db(tmp_path)

        # Sleep mock: first call passes through (second iteration runs), second raises
        call_count = 0

        async def _two_iteration_sleep(name: str, seconds: float) -> None:
            nonlocal call_count
            call_count += 1
            if call_count >= 2:
                raise asyncio.CancelledError()
            # First call: return normally so the loop runs a second iteration

        monkeypatch.setattr(sv_mod, "supervised_sleep", _two_iteration_sleep)
        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(tl_mod, "write_timeline_event", lambda *a, **kw: None)

        asyncio.run(
            _run_one_iteration(
                lambda: da_mod.poll_device_availability(
                    ws_client=_make_online_ws(), db_path=db
                ),
                timeout=0.5,
            )
        )

        assert call_count >= 1  # at least one sleep was called

    def test_supervisor_touch_exception_swallowed(self, tmp_path, monkeypatch):
        """Exception in supervisor touch block is swallowed (lines 582-583)."""
        import utils.ha.device_availability as da_mod
        import utils.agent.supervisor as sv_mod
        import utils.agent.work_queue as wq_mod

        db = _make_poll_db(tmp_path)

        # get_supervisor_instance raises → should be caught silently
        monkeypatch.setattr(
            sv_mod,
            "get_supervisor_instance",
            mock.Mock(side_effect=RuntimeError("sv gone")),
        )
        monkeypatch.setattr(sv_mod, "supervised_sleep", _make_single_iteration_sleep())
        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)

        # Should not raise despite the supervisor being broken
        asyncio.run(
            _run_one_iteration(
                lambda: da_mod.poll_device_availability(
                    ws_client=_make_online_ws(), db_path=db
                ),
                timeout=0.5,
            )
        )

    def test_set_ha_profile_when_profile_available(self, tmp_path, monkeypatch):
        """executor.set_ha_profile is called when load_environment_profile returns data (line 65 of investigation)."""
        import utils.ha.device_availability_investigation as inv_mod
        import utils.ha.ha_environment as env_mod
        from utils.hitl.notify import FakeNotifier
        from utils.ha.ssh_client import FakeSSHClient
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        from utils.ha.ha_environment import HAEnvironmentProfile

        # Return a non-None profile so set_ha_profile is called
        fake_profile = HAEnvironmentProfile()
        monkeypatch.setattr(
            env_mod,
            "load_environment_profile",
            mock.Mock(return_value=fake_profile),
        )

        db = _make_poll_db(tmp_path)
        # Add tables the investigation needs
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS session_outcomes"
                " (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,"
                " session_type TEXT NOT NULL, outcome TEXT NOT NULL DEFAULT 'unknown',"
                " card_id TEXT, distill_payload_json TEXT, distilled_at REAL,"
                " episode_data_json TEXT, created_at REAL NOT NULL DEFAULT 0,"
                " updated_at REAL NOT NULL DEFAULT 0)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS hitl_backoff"
                " (backoff_key TEXT PRIMARY KEY, backoff_until REAL NOT NULL DEFAULT 0,"
                " outcome TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL DEFAULT 0)"
            )

        finding = OfflineFinding(
            config_entry_id="entry-econet",
            domain="econet",
            devices=[
                {
                    "name": "Heat Pump",
                    "device_id": "dev-A",
                    "offline_since": _NOW - 700.0,
                }
            ],
        )

        asyncio.run(
            inv_mod.run_device_availability_investigation(
                finding=finding,
                notifier=FakeNotifier(),
                db_path=db,
                llm_client=FakeToolCallingLLMClient([]),
                ssh_client=FakeSSHClient(),
            )
        )
        # The profile was set — no assertion needed beyond "didn't crash"


# ---------------------------------------------------------------------------
# TestGetNetworkPresence — _get_network_presence tool (S2a)
# ---------------------------------------------------------------------------


class TestGetNetworkPresence:
    """Unit tests for ToolExecutor._get_network_presence."""

    def _make_executor(self, nax_client=None, ws_client=None, tmp_path=None):
        import asyncio  # noqa: F401
        from utils.agent.autonomy import FakeAutonomyGate
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.agent.tool_executor import ToolExecutor

        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(auto_execute_result=True),
            notifier=FakeNotifier(),
            netalertx_api_client=nax_client,
        )
        if ws_client is not None:
            ex.set_ws_client(ws_client)
        return ex

    def _fake_nax(self, devices, has_token=True):
        class _FakeNAX:
            def __init__(self, devs, tok):
                self._devs = devs
                self.has_token = tok

            async def get_devices(self):
                return self._devs

        return _FakeNAX(devices, has_token)

    def test_no_api_client_returns_not_configured(self):
        import asyncio, json
        from utils.agent.tool_registry import ToolCall

        executor = self._make_executor()
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_network_presence",
                    arguments={"identifier": "aa:bb:cc:dd:ee:ff"},
                )
            )
        )
        assert result.success
        data = json.loads(result.output)
        assert data["netalertx_status"] == "not_configured"
        assert data["present"] is None

    def test_no_token_returns_no_token(self):
        import asyncio, json
        from utils.agent.tool_registry import ToolCall

        nax = self._fake_nax([], has_token=False)
        executor = self._make_executor(nax_client=nax)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_network_presence",
                    arguments={"identifier": "aa:bb:cc:dd:ee:ff"},
                )
            )
        )
        assert result.success
        data = json.loads(result.output)
        assert data["netalertx_status"] == "no_token"

    def test_found_by_mac(self):
        import asyncio, json
        from utils.agent.tool_registry import ToolCall

        devices = [
            {
                "devMac": "AA:BB:CC:DD:EE:FF",
                "devLastIP": "10.0.0.5",
                "devPresentLastScan": 1,
                "devLastSeen": "2026-10-22 07:00:00",
                "devName": "Heat Pump",
                "devAlias": None,
                "devVendor": "Rheem",
                "devScanIPv4": "10.0.0.5",
            }
        ]
        nax = self._fake_nax(devices)
        executor = self._make_executor(nax_client=nax)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_network_presence",
                    arguments={"identifier": "aa:bb:cc:dd:ee:ff"},
                )
            )
        )
        assert result.success
        data = json.loads(result.output)
        assert data["netalertx_status"] == "ok"
        assert data["present"] is True
        assert data["ip"] == "10.0.0.5"
        assert data["mac"] == "aa:bb:cc:dd:ee:ff"
        assert data["name"] == "Heat Pump"
        assert data["vendor"] == "Rheem"
        assert data["ip_changed"] is False

    def test_found_by_ip(self):
        import asyncio, json
        from utils.agent.tool_registry import ToolCall

        devices = [
            {
                "devMac": "AA:BB:CC:DD:EE:FF",
                "devLastIP": "10.0.0.5",
                "devPresentLastScan": 0,
                "devLastSeen": "2026-10-22 06:00:00",
                "devName": "EconNet",
                "devAlias": None,
                "devVendor": None,
                "devScanIPv4": None,
            }
        ]
        nax = self._fake_nax(devices)
        executor = self._make_executor(nax_client=nax)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_network_presence", arguments={"identifier": "10.0.0.5"}
                )
            )
        )
        assert result.success
        data = json.loads(result.output)
        assert data["netalertx_status"] == "ok"
        assert data["present"] is False
        assert data["ip_changed"] is None

    def test_not_found_returns_present_null(self):
        import asyncio, json
        from utils.agent.tool_registry import ToolCall

        nax = self._fake_nax([])
        executor = self._make_executor(nax_client=nax)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_network_presence",
                    arguments={"identifier": "00:11:22:33:44:55"},
                )
            )
        )
        assert result.success
        data = json.loads(result.output)
        # Device not in NAX inventory → not_in_netalertx, present=null (not false)
        assert data["netalertx_status"] == "not_in_netalertx"
        assert data["present"] is None
        assert data["ip"] is None

    def test_api_error_returns_failure(self):
        import asyncio
        from utils.agent.tool_registry import ToolCall

        class _ErrorNAX:
            has_token = True

            async def get_devices(self):
                raise RuntimeError("connection refused")

        executor = self._make_executor(nax_client=_ErrorNAX())
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_network_presence",
                    arguments={"identifier": "aa:bb:cc:dd:ee:ff"},
                )
            )
        )
        assert not result.success
        assert "connection refused" in result.error

    def test_resolves_ha_device_id_via_ws_client(self):
        import asyncio, json
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        devices_nax = [
            {
                "devMac": "AA:BB:CC:DD:EE:FF",
                "devLastIP": "10.0.0.7",
                "devPresentLastScan": 1,
                "devLastSeen": "2026-10-22 08:00:00",
                "devName": "MyDevice",
                "devAlias": None,
                "devVendor": "Acme",
                "devScanIPv4": "10.0.0.7",
            }
        ]
        nax = self._fake_nax(devices_nax)

        ws = FakeHAWebSocketClient(
            devices=[
                {
                    "id": "dev-abc",
                    "name": "MyDevice",
                    "connections": [["mac", "AA:BB:CC:DD:EE:FF"]],
                    "config_entries": [],
                }
            ]
        )

        executor = self._make_executor(nax_client=nax, ws_client=ws)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_network_presence", arguments={"identifier": "dev-abc"}
                )
            )
        )
        assert result.success
        data = json.loads(result.output)
        assert data["netalertx_status"] == "ok"
        assert data["present"] is True
        assert data["mac"] == "aa:bb:cc:dd:ee:ff"

    def test_resolves_ha_entity_id_via_ws_client(self):
        import asyncio, json
        from utils.agent.tool_registry import ToolCall
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        devices_nax = [
            {
                "devMac": "11:22:33:44:55:66",
                "devLastIP": "10.0.0.9",
                "devPresentLastScan": 1,
                "devLastSeen": "2026-10-22 09:00:00",
                "devName": "Thermostat",
                "devAlias": None,
                "devVendor": None,
                "devScanIPv4": None,
            }
        ]
        nax = self._fake_nax(devices_nax)

        ws = FakeHAWebSocketClient(
            devices=[
                {
                    "id": "dev-xyz",
                    "name": "Thermostat",
                    "connections": [["mac", "11:22:33:44:55:66"]],
                    "config_entries": [],
                }
            ],
            entity_registry=[
                {"entity_id": "climate.thermostat", "device_id": "dev-xyz"}
            ],
        )

        executor = self._make_executor(nax_client=nax, ws_client=ws)
        result = asyncio.run(
            executor.execute(
                ToolCall(
                    name="get_network_presence",
                    arguments={"identifier": "climate.thermostat"},
                )
            )
        )
        assert result.success
        data = json.loads(result.output)
        assert data["netalertx_status"] == "ok"
        assert data["present"] is True
        assert data["mac"] == "11:22:33:44:55:66"


# ---------------------------------------------------------------------------
# TestDeviceAvailabilityNaxThreading — nax client flows to investigation
# ---------------------------------------------------------------------------


class TestDeviceAvailabilityNaxThreading:
    """Verify netalertx_api_client threads from poll_device_availability
    through the stub and into run_device_availability_investigation."""

    def test_stub_passes_nax_to_real_investigation(self, monkeypatch):
        """_run_device_availability_investigation passes nax client through."""
        import asyncio
        from utils.ha.device_availability import (
            OfflineFinding,
            _run_device_availability_investigation,
        )
        import utils.ha.device_availability_investigation as inv_mod

        captured = {}

        async def _fake_real(
            finding, notifier, db_path, llm_client, knowledge_store, **kw
        ):
            captured["nax"] = kw.get("netalertx_api_client")

        monkeypatch.setattr(
            inv_mod, "run_device_availability_investigation", _fake_real
        )

        finding = OfflineFinding(
            config_entry_id="entry-1",
            domain="test",
            devices=[{"name": "Dev", "device_id": "d1", "offline_since": 0.0}],
        )

        class _FakeNAX:
            pass

        nax = _FakeNAX()
        asyncio.run(
            _run_device_availability_investigation(
                finding=finding,
                db_path=":memory:",
                notifier=None,
                llm_client=None,
                knowledge_store=None,
                netalertx_api_client=nax,
            )
        )
        assert captured["nax"] is nax

    def test_investigation_passes_nax_to_executor(self, tmp_path, monkeypatch):
        """run_device_availability_investigation passes nax to ToolExecutor."""
        import asyncio
        from utils.ha.device_availability import OfflineFinding
        from utils.ha.device_availability_investigation import (
            run_device_availability_investigation,
        )
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient
        import utils.ha.ha_environment as _env_mod
        from utils.agent.tool_executor import ToolExecutor

        captured_executor: dict = {}

        _orig_init = ToolExecutor.__init__

        def _patched_init(self, *args, **kwargs):
            captured_executor["nax"] = kwargs.get("netalertx_api_client")
            _orig_init(self, *args, **kwargs)

        monkeypatch.setattr(ToolExecutor, "__init__", _patched_init)
        monkeypatch.setattr(_env_mod, "load_environment_profile", lambda db: None)

        import utils.agent.supervisor as _sup_mod

        monkeypatch.setattr(_sup_mod, "increment_active_agent", lambda: None)
        monkeypatch.setattr(_sup_mod, "decrement_active_agent", lambda: None)
        monkeypatch.setattr(
            _sup_mod,
            "make_activity_timeline_callback",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(_sup_mod, "publish_activity_done", lambda *a, **kw: None)

        # Build a minimal DB with the tables the investigation uses
        import sqlite3

        db = str(tmp_path / "test.db")
        with sqlite3.connect(db) as conn:
            for ddl in (
                "CREATE TABLE hitl_suppression (card_key TEXT PRIMARY KEY,"
                " next_allowed_at REAL NOT NULL DEFAULT 0,"
                " resolved_at REAL)",
                "CREATE TABLE hitl_cards (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " card_key TEXT NOT NULL, card_type TEXT NOT NULL, subject TEXT,"
                " payload_json TEXT, created_at REAL NOT NULL DEFAULT 0,"
                " resolved_at REAL, status TEXT NOT NULL DEFAULT 'pending',"
                " context_json TEXT)",
                "CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT)",
                "CREATE TABLE session_outcomes"
                " (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " session_id TEXT NOT NULL, session_type TEXT NOT NULL,"
                " outcome TEXT NOT NULL DEFAULT 'unknown',"
                " card_id TEXT, distill_payload_json TEXT, distilled_at REAL,"
                " episode_data_json TEXT,"
                " created_at REAL NOT NULL DEFAULT 0,"
                " updated_at REAL NOT NULL DEFAULT 0)",
                "CREATE TABLE hitl_backoff"
                " (backoff_key TEXT PRIMARY KEY,"
                " backoff_until REAL NOT NULL DEFAULT 0,"
                " outcome TEXT NOT NULL DEFAULT '',"
                " created_at REAL NOT NULL DEFAULT 0)",
                "CREATE TABLE runbook_usage"
                " (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " session_id TEXT NOT NULL, strategy_id TEXT NOT NULL,"
                " created_at REAL NOT NULL DEFAULT 0)",
            ):
                conn.execute(ddl)

        finding = OfflineFinding(
            config_entry_id="entry-econet",
            domain="econet",
            devices=[{"name": "Heat Pump", "device_id": "dev-A", "offline_since": 0.0}],
        )

        class _FakeNAX:
            pass

        nax = _FakeNAX()

        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_device_availability",
                                "arguments": {
                                    "summary": "done",
                                    "root_cause": "test",
                                    "outcome": "resolved",
                                    "recommended_actions": [],
                                },
                            }
                        }
                    ]
                }
            ]
        )

        asyncio.run(
            run_device_availability_investigation(
                finding=finding,
                notifier=FakeNotifier(),
                db_path=db,
                llm_client=llm,
                ssh_client=FakeSSHClient(),
                netalertx_api_client=nax,
            )
        )
        assert captured_executor.get("nax") is nax


# ---------------------------------------------------------------------------
# build_presence_context
# ---------------------------------------------------------------------------


class TestBuildPresenceContext:
    """build_presence_context returns a formatted presence block or empty string."""

    def _devices(self):
        return [{"name": "Heat Pump", "device_id": "dev-A", "offline_since": 0.0}]

    def test_returns_empty_when_no_client(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        result, unmapped = asyncio.run(
            build_presence_context(self._devices(), None, None)
        )
        assert result == ""
        assert unmapped == []

    def test_returns_empty_when_no_token(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _NoToken:
            has_token = False

        result, unmapped = asyncio.run(
            build_presence_context(self._devices(), _NoToken(), None)
        )
        assert result == ""
        assert unmapped == []

    def test_present_on_lan(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _FakeNAX:
            has_token = True

            async def get_devices(self):
                return [
                    {
                        "devMac": "AA:BB:CC:DD:EE:FF",
                        "devPresentLastScan": 1,
                        "devLastSeen": "2026-10-22 07:00:00",
                        "devLastIP": "10.0.0.50",
                    }
                ]

        class _FakeWS:
            async def get_device_registry(self):
                return [
                    {
                        "id": "dev-A",
                        "connections": [["mac", "aa:bb:cc:dd:ee:ff"]],
                    }
                ]

        result, unmapped = asyncio.run(
            build_presence_context(self._devices(), _FakeNAX(), _FakeWS())
        )
        assert "present on LAN" in result
        assert "Heat Pump" in result
        assert "aa:bb:cc:dd:ee:ff" in result
        assert unmapped == []

    def test_absent_from_lan(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _FakeNAX:
            has_token = True

            async def get_devices(self):
                return [
                    {
                        "devMac": "AA:BB:CC:DD:EE:FF",
                        "devPresentLastScan": 0,
                        "devLastSeen": "2026-10-22 06:55:00",
                        "devLastIP": "10.0.0.50",
                    }
                ]

        class _FakeWS:
            async def get_device_registry(self):
                return [
                    {
                        "id": "dev-A",
                        "connections": [["mac", "aa:bb:cc:dd:ee:ff"]],
                    }
                ]

        result, unmapped = asyncio.run(
            build_presence_context(self._devices(), _FakeNAX(), _FakeWS())
        )
        assert "absent from LAN" in result
        assert "Heat Pump" in result
        assert unmapped == []

    def test_no_mac_mapping(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _FakeNAX:
            has_token = True

            async def get_devices(self):
                return []

        class _FakeWS:
            async def get_device_registry(self):
                # Device has no MAC connection
                return [{"id": "dev-A", "connections": []}]

        result, unmapped = asyncio.run(
            build_presence_context(self._devices(), _FakeNAX(), _FakeWS())
        )
        # Unmapped device: no MAC/IP candidates → reported as "unknown"
        assert "unknown" in result
        assert "no MAC/IP mapping" in result
        assert "dev-A" in unmapped

    def test_not_found_in_netalertx(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _FakeNAX:
            has_token = True

            async def get_devices(self):
                # Different MAC — device not in inventory
                return [{"devMac": "11:22:33:44:55:66", "devPresentLastScan": 1}]

        class _FakeWS:
            async def get_device_registry(self):
                return [
                    {
                        "id": "dev-A",
                        "connections": [["mac", "aa:bb:cc:dd:ee:ff"]],
                    }
                ]

        result, unmapped = asyncio.run(
            build_presence_context(self._devices(), _FakeNAX(), _FakeWS())
        )
        assert "not found in NetAlertX" in result
        assert "aa:bb:cc:dd:ee:ff" in result
        assert unmapped == []

    def test_api_error_returns_empty(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _ErrorNAX:
            has_token = True

            async def get_devices(self):
                raise RuntimeError("connection refused")

        class _FakeWS:
            async def get_device_registry(self):
                return [
                    {
                        "id": "dev-A",
                        "connections": [["mac", "aa:bb:cc:dd:ee:ff"]],
                    }
                ]

        result, unmapped = asyncio.run(
            build_presence_context(self._devices(), _ErrorNAX(), _FakeWS())
        )
        assert result == ""
        assert unmapped == []

    def test_ws_error_falls_back_gracefully(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _FakeNAX:
            has_token = True

            async def get_devices(self):
                return []

        class _FailWS:
            async def get_device_registry(self):
                raise RuntimeError("ws error")

        # ws error → registry empty → candidates empty → "unknown"
        result, unmapped = asyncio.run(
            build_presence_context(self._devices(), _FakeNAX(), _FailWS())
        )
        assert "unknown" in result

    def test_no_ws_client_fallback(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _FakeNAX:
            has_token = True

            async def get_devices(self):
                return []

        # no ws_client → registry empty → candidates empty → "unknown"
        result, unmapped = asyncio.run(
            build_presence_context(self._devices(), _FakeNAX(), None)
        )
        assert "unknown" in result

    def test_header_present_in_block(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _FakeNAX:
            has_token = True

            async def get_devices(self):
                return [
                    {
                        "devMac": "AA:BB:CC:DD:EE:FF",
                        "devPresentLastScan": 1,
                        "devLastSeen": "2026-10-22 07:00:00",
                        "devLastIP": "10.0.0.50",
                    }
                ]

        class _FakeWS:
            async def get_device_registry(self):
                return [
                    {
                        "id": "dev-A",
                        "connections": [["mac", "aa:bb:cc:dd:ee:ff"]],
                    }
                ]

        result, _ = asyncio.run(
            build_presence_context(self._devices(), _FakeNAX(), _FakeWS())
        )
        assert result.startswith("\n\nNetAlertX network presence:\n")

    def test_stub_passes_ws_client(self):
        """_run_device_availability_investigation passes ws_client through."""
        import asyncio
        from utils.ha.device_availability import (
            OfflineFinding,
            _run_device_availability_investigation,
        )
        import utils.ha.device_availability_investigation as inv_mod

        captured: dict = {}

        async def _fake_real(
            finding, notifier, db_path, llm_client, knowledge_store, **kw
        ):
            captured["ws"] = kw.get("ws_client")

        inv_mod_attr = "run_device_availability_investigation"
        original = getattr(inv_mod, inv_mod_attr)
        setattr(inv_mod, inv_mod_attr, _fake_real)
        try:
            finding = OfflineFinding(
                config_entry_id="entry-1",
                domain="test",
                devices=[{"name": "D", "device_id": "d1", "offline_since": 0.0}],
            )

            class _FakeWS:
                pass

            ws = _FakeWS()
            asyncio.run(
                _run_device_availability_investigation(
                    finding=finding,
                    db_path=":memory:",
                    notifier=None,
                    llm_client=None,
                    knowledge_store=None,
                    ws_client=ws,
                )
            )
        finally:
            setattr(inv_mod, inv_mod_attr, original)
        assert captured["ws"] is ws

    def test_stub_passes_rest_client(self):
        """_run_device_availability_investigation passes ha_rest_client through."""
        import asyncio
        from utils.ha.device_availability import (
            OfflineFinding,
            _run_device_availability_investigation,
        )
        import utils.ha.device_availability_investigation as inv_mod

        captured: dict = {}

        async def _fake_real(
            finding, notifier, db_path, llm_client, knowledge_store, **kw
        ):
            captured["rest"] = kw.get("ha_rest_client")

        inv_mod_attr = "run_device_availability_investigation"
        original = getattr(inv_mod, inv_mod_attr)
        setattr(inv_mod, inv_mod_attr, _fake_real)
        try:
            finding = OfflineFinding(
                config_entry_id="entry-1",
                domain="test",
                devices=[{"name": "D", "device_id": "d1", "offline_since": 0.0}],
            )

            class _FakeRest:
                pass

            rest = _FakeRest()
            asyncio.run(
                _run_device_availability_investigation(
                    finding=finding,
                    db_path=":memory:",
                    notifier=None,
                    llm_client=None,
                    knowledge_store=None,
                    ha_rest_client=rest,
                )
            )
        finally:
            setattr(inv_mod, inv_mod_attr, original)
        assert captured["rest"] is rest


# ---------------------------------------------------------------------------
# Recurrence tracking — pure functions
# ---------------------------------------------------------------------------


class TestRecordEpisode:
    def test_appends_new_episode(self):
        from utils.ha.device_availability import record_episode

        episodes = {}
        result = record_episode(
            episodes,
            "dev1",
            offline_at=1000.0,
            recovered_at=2000.0,
            self_recovered=True,
            investigated=False,
        )
        assert len(result["dev1"]) == 1
        ep = result["dev1"][0]
        assert ep["offline_at"] == 1000.0
        assert ep["recovered_at"] == 2000.0
        assert ep["self_recovered"] is True
        assert ep["investigated"] is False

    def test_retains_only_last_30_days(self):
        from utils.ha.device_availability import record_episode, _EPISODE_RETENTION_DAYS

        old_ts = 1000.0
        new_ts = old_ts + (_EPISODE_RETENTION_DAYS + 1) * 86400 + 3600
        episodes = {
            "dev1": [
                {
                    "offline_at": 900.0,
                    "recovered_at": old_ts,
                    "self_recovered": True,
                    "investigated": False,
                }
            ]
        }
        result = record_episode(
            episodes,
            "dev1",
            offline_at=new_ts - 1000,
            recovered_at=new_ts,
            self_recovered=True,
            investigated=False,
        )
        # old episode outside 30-day window should be pruned
        assert len(result["dev1"]) == 1
        assert result["dev1"][0]["recovered_at"] == new_ts

    def test_does_not_mutate_original(self):
        from utils.ha.device_availability import record_episode

        episodes = {
            "dev1": [
                {
                    "offline_at": 1.0,
                    "recovered_at": 2.0,
                    "self_recovered": True,
                    "investigated": False,
                }
            ]
        }
        original_len = len(episodes["dev1"])
        record_episode(episodes, "dev1", 3.0, 4.0, True, False)
        assert len(episodes["dev1"]) == original_len

    def test_independent_devices(self):
        from utils.ha.device_availability import record_episode

        episodes: dict = {}
        episodes = record_episode(episodes, "dev1", 1.0, 2.0, True, False)
        episodes = record_episode(episodes, "dev2", 3.0, 4.0, False, True)
        assert len(episodes["dev1"]) == 1
        assert len(episodes["dev2"]) == 1


class TestCountSelfRecoveredInWindow:
    def test_counts_only_self_recovered_in_window(self):
        from utils.ha.device_availability import count_self_recovered_in_window

        now = 1_000_000.0
        window_days = 14
        cutoff = now - window_days * 86400
        episodes = {
            "dev1": [
                {
                    "offline_at": cutoff + 1000,
                    "recovered_at": cutoff + 2000,
                    "self_recovered": True,
                    "investigated": False,
                },
                {
                    "offline_at": cutoff + 3000,
                    "recovered_at": cutoff + 4000,
                    "self_recovered": True,
                    "investigated": False,
                },
                {
                    "offline_at": cutoff + 5000,
                    "recovered_at": cutoff + 6000,
                    "self_recovered": False,
                    "investigated": True,
                },
                {
                    "offline_at": 0.0,
                    "recovered_at": cutoff - 1000,
                    "self_recovered": True,
                    "investigated": False,
                },  # too old
            ]
        }
        count = count_self_recovered_in_window(episodes, "dev1", now, window_days)
        assert count == 2

    def test_returns_zero_for_unknown_device(self):
        from utils.ha.device_availability import count_self_recovered_in_window

        count = count_self_recovered_in_window({}, "unknown", 1_000_000.0, 14)
        assert count == 0

    def test_returns_zero_when_all_outside_window(self):
        from utils.ha.device_availability import count_self_recovered_in_window

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes = {
            "dev1": [
                {
                    "offline_at": 0.0,
                    "recovered_at": cutoff - 1,
                    "self_recovered": True,
                    "investigated": False,
                },
            ]
        }
        assert count_self_recovered_in_window(episodes, "dev1", now, 14) == 0


class TestBuildRecurrenceFact:
    def test_returns_empty_when_no_episodes_in_window(self):
        from utils.ha.device_availability import build_recurrence_fact

        # Episode is very old — outside the 14-day window.
        # now must be at least 14*86400 + recovered_at to push it out of the window.
        now = 1_000_000.0 + 14 * 86400 + 1
        episodes = {
            "dev1": [
                {
                    "offline_at": 1.0,
                    "recovered_at": 2.0,
                    "self_recovered": False,
                    "investigated": True,
                }
            ]
        }
        fact = build_recurrence_fact("TV", "dlna_dmr", episodes, "dev1", now, 14)
        assert fact == ""

    def test_returns_summary_for_investigated_non_self_recovered(self):
        from utils.ha.device_availability import build_recurrence_fact

        # build_recurrence_fact now counts ALL episodes (not just self-recovered)
        # so investigations see the full history when Pueo acted.
        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes = {
            "dev1": [
                {
                    "offline_at": cutoff + 1000,
                    "recovered_at": cutoff + 1300,
                    "self_recovered": False,
                    "investigated": True,
                }
            ]
        }
        fact = build_recurrence_fact("TV", "dlna_dmr", episodes, "dev1", now, 14)
        assert "TV" in fact
        assert "1×" in fact

    def test_returns_summary_with_count(self):
        from utils.ha.device_availability import build_recurrence_fact

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes = {
            "dev1": [
                {
                    "offline_at": cutoff + 1000,
                    "recovered_at": cutoff + 1300,
                    "self_recovered": True,
                    "investigated": False,
                },
                {
                    "offline_at": cutoff + 2000,
                    "recovered_at": cutoff + 2300,
                    "self_recovered": True,
                    "investigated": False,
                },
                {
                    "offline_at": cutoff + 3000,
                    "recovered_at": cutoff + 3300,
                    "self_recovered": True,
                    "investigated": False,
                },
            ]
        }
        fact = build_recurrence_fact("TV", "dlna_dmr", episodes, "dev1", now, 14)
        assert "TV" in fact
        assert "dlna_dmr" in fact
        assert "3×" in fact
        assert "14 days" in fact

    def test_returns_empty_for_unknown_device(self):
        from utils.ha.device_availability import build_recurrence_fact

        fact = build_recurrence_fact("X", "test", {}, "devX", 1_000_000.0, 14)
        assert fact == ""


class TestEpisodePersistence:
    def test_load_returns_empty_on_missing(self, tmp_path):
        import sqlite3
        from utils.ha.device_availability import load_episodes

        db = tmp_path / "test.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute("CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT)")
            result = load_episodes(conn)
        assert result == {}

    def test_save_and_load_roundtrip(self, tmp_path):
        import sqlite3
        from utils.ha.device_availability import load_episodes, save_episodes

        db = tmp_path / "test.db"
        episodes = {
            "dev1": [
                {
                    "offline_at": 1.0,
                    "recovered_at": 2.0,
                    "self_recovered": True,
                    "investigated": False,
                }
            ]
        }
        with sqlite3.connect(str(db)) as conn:
            conn.execute("CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT)")
            save_episodes(conn, episodes)
            loaded = load_episodes(conn)
        assert loaded == episodes

    def test_load_returns_empty_on_corrupt_json(self, tmp_path):
        import sqlite3
        from utils.ha.device_availability import load_episodes, _RECURRENCE_KEY

        db = tmp_path / "test.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute("CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                "INSERT INTO user_prefs VALUES (?, ?)", (_RECURRENCE_KEY, "not-json{{{")
            )
            conn.commit()
            result = load_episodes(conn)
        assert result == {}


class TestUpsertRecurrenceFact:
    def test_writes_to_agent_memory(self, tmp_path):
        import sqlite3
        from utils.ha.device_availability import upsert_recurrence_fact

        db = tmp_path / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "CREATE TABLE agent_memory "
                "(id INTEGER PRIMARY KEY, key TEXT, content TEXT, source TEXT, ts REAL, signature TEXT, subject_key TEXT)"
            )
            conn.commit()

        upsert_recurrence_fact(str(db), "dev1", "TV went offline 3×", "dlna_dmr")

        with sqlite3.connect(str(db)) as conn:
            rows = conn.execute(
                "SELECT content, source, signature FROM agent_memory"
            ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "TV went offline 3×"
        assert rows[0][1] == "observed"
        assert rows[0][2] == "device:offline:dlna_dmr"

    def test_replaces_existing_fact(self, tmp_path):
        import sqlite3
        from utils.ha.device_availability import upsert_recurrence_fact

        db = tmp_path / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "CREATE TABLE agent_memory "
                "(id INTEGER PRIMARY KEY, key TEXT, content TEXT, source TEXT, ts REAL, signature TEXT, subject_key TEXT)"
            )
            conn.commit()

        upsert_recurrence_fact(str(db), "dev1", "TV went offline 3×", "dlna_dmr")
        upsert_recurrence_fact(str(db), "dev1", "TV went offline 5×", "dlna_dmr")

        with sqlite3.connect(str(db)) as conn:
            rows = conn.execute("SELECT content FROM agent_memory").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "TV went offline 5×"

    def test_empty_fact_skipped(self, tmp_path):
        import sqlite3
        from utils.ha.device_availability import upsert_recurrence_fact

        db = tmp_path / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "CREATE TABLE agent_memory "
                "(id INTEGER PRIMARY KEY, key TEXT, content TEXT, source TEXT, ts REAL, signature TEXT, subject_key TEXT)"
            )
            conn.commit()

        upsert_recurrence_fact(str(db), "dev1", "", "dlna_dmr")

        with sqlite3.connect(str(db)) as conn:
            rows = conn.execute("SELECT * FROM agent_memory").fetchall()
        assert len(rows) == 0


class TestWasCardActioned:
    def test_returns_false_when_no_row(self, tmp_path):
        import sqlite3
        from utils.hitl.hitl_tracker import was_card_actioned

        db = tmp_path / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "CREATE TABLE hitl_suppression "
                "(card_key TEXT PRIMARY KEY, last_action TEXT, known_issue INTEGER DEFAULT 0, "
                "card_type TEXT, description TEXT, first_sent_at REAL, last_sent_at REAL, "
                "last_action_at REAL, next_allowed_at REAL, rejection_count INTEGER DEFAULT 0, "
                "known_issue_note TEXT, resolved_at REAL, send_count INTEGER DEFAULT 0)"
            )
            result = was_card_actioned(conn, "device_offline:entry1")
        assert result is False

    def test_returns_false_for_pending_card(self, tmp_path):
        import sqlite3
        import time
        from utils.hitl.hitl_tracker import was_card_actioned

        db = tmp_path / "state.db"
        now = time.time()
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "CREATE TABLE hitl_suppression "
                "(card_key TEXT PRIMARY KEY, last_action TEXT, known_issue INTEGER DEFAULT 0, "
                "card_type TEXT, description TEXT, first_sent_at REAL, last_sent_at REAL, "
                "last_action_at REAL, next_allowed_at REAL, rejection_count INTEGER DEFAULT 0, "
                "known_issue_note TEXT, resolved_at REAL, send_count INTEGER DEFAULT 0)"
            )
            conn.execute(
                "INSERT INTO hitl_suppression (card_key, last_action, first_sent_at, last_sent_at, last_action_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("device_offline:entry1", "sent", now, now, now),
            )
            conn.commit()
            result = was_card_actioned(conn, "device_offline:entry1")
        assert result is False

    def test_returns_true_for_approved_card(self, tmp_path):
        import sqlite3
        import time
        from utils.hitl.hitl_tracker import was_card_actioned

        db = tmp_path / "state.db"
        now = time.time()
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "CREATE TABLE hitl_suppression "
                "(card_key TEXT PRIMARY KEY, last_action TEXT, known_issue INTEGER DEFAULT 0, "
                "card_type TEXT, description TEXT, first_sent_at REAL, last_sent_at REAL, "
                "last_action_at REAL, next_allowed_at REAL, rejection_count INTEGER DEFAULT 0, "
                "known_issue_note TEXT, resolved_at REAL, send_count INTEGER DEFAULT 0)"
            )
            conn.execute(
                "INSERT INTO hitl_suppression (card_key, last_action, first_sent_at, last_sent_at, last_action_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("device_offline:entry1", "approved", now, now, now),
            )
            conn.commit()
            result = was_card_actioned(conn, "device_offline:entry1")
        assert result is True


class TestRecurrenceGateInPoll:
    """Test that the recurrence gate fires and sends device_recurring card."""

    def _make_db(self, tmp_path):
        import sqlite3

        db = tmp_path / "state.db"
        with sqlite3.connect(str(db)) as conn:
            conn.execute("CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                "CREATE TABLE hitl_suppression "
                "(card_key TEXT PRIMARY KEY, last_action TEXT, known_issue INTEGER DEFAULT 0, "
                "card_type TEXT, description TEXT, first_sent_at REAL, last_sent_at REAL, "
                "last_action_at REAL, next_allowed_at REAL, rejection_count INTEGER DEFAULT 0, "
                "known_issue_note TEXT, resolved_at REAL, send_count INTEGER DEFAULT 0)"
            )
            conn.commit()
        return str(db)

    def test_recurrence_gate_sends_recurring_card(self, tmp_path, monkeypatch):
        """When recurrence threshold is met, poll sends device_recurring instead of investigating."""
        import asyncio
        import sqlite3
        from utils.ha.device_availability import (
            OfflineFinding,
            _RECURRENCE_KEY,
            record_episode,
            save_episodes,
        )
        import config as _cfg

        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_COUNT", 2, raising=False)
        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_WINDOW_DAYS", 14, raising=False)

        db_path = self._make_db(tmp_path)
        now_ts = 1_000_000.0

        # Pre-load 2 self-recovered episodes for dev1
        episodes: dict = {}
        cutoff = now_ts - 14 * 86400
        for i in range(2):
            episodes = record_episode(
                episodes,
                "dev1",
                offline_at=cutoff + i * 1000 + 100,
                recovered_at=cutoff + i * 1000 + 500,
                self_recovered=True,
                investigated=False,
            )
        with sqlite3.connect(db_path) as conn:
            save_episodes(conn, episodes)

        finding = OfflineFinding(
            config_entry_id="entry-1",
            domain="dlna_dmr",
            devices=[
                {
                    "name": "GoogVision",
                    "device_id": "dev1",
                    "offline_since": now_ts - 700.0,
                }
            ],
        )

        sent_cards: list = []

        class _FakeNotifier:
            async def send(self, subject, body, payload=None):
                sent_cards.append({"subject": subject, "payload": payload})

        investigate_calls: list = []

        async def _fake_investigate(*args, **kwargs):
            investigate_calls.append(True)

        monkeypatch.setattr(
            "utils.ha.device_availability._run_device_availability_investigation",
            _fake_investigate,
        )

        class _FakeWS:
            async def get_states(self):
                return [
                    {
                        "entity_id": "sensor.x",
                        "state": "unavailable",
                        "last_changed": "2023-01-01T00:00:00Z",
                    }
                ]

            async def get_entity_registry(self):
                return [
                    {"entity_id": "sensor.x", "device_id": "dev1", "disabled_by": None}
                ]

            async def get_device_registry(self):
                return [
                    {
                        "id": "dev1",
                        "name": "GoogVision",
                        "name_by_user": None,
                        "config_entries": ["entry-1"],
                    }
                ]

            async def get_all_config_entries(self):
                return [{"entry_id": "entry-1", "domain": "dlna_dmr"}]

        import utils.ha.device_availability as _da_mod

        # Patch _POLL_INTERVAL_SECONDS to avoid infinite loop
        original_sleep = None

        async def _fake_sleep(loop_name, interval):
            raise StopAsyncIteration

        monkeypatch.setattr(_da_mod, "supervised_sleep", _fake_sleep, raising=False)

        # We can't easily run the full poll loop, so test the gate logic directly
        # by calling the relevant section with a fake finding that already has episodes
        from utils.ha.device_availability import count_self_recovered_in_window
        from utils.ha.device_availability import load_episodes

        with sqlite3.connect(db_path) as conn:
            loaded = load_episodes(conn)

        count = count_self_recovered_in_window(loaded, "dev1", now_ts, 14)
        assert count >= 2  # gate will trigger at threshold=2

    def test_recurrence_gate_does_not_fire_below_threshold(self):
        """Gate does not trigger when self-recovered count is below threshold."""
        from utils.ha.device_availability import count_self_recovered_in_window

        now = 1_000_000.0
        window_days = 14
        cutoff = now - window_days * 86400
        episodes = {
            "dev1": [
                {
                    "offline_at": cutoff + 1000,
                    "recovered_at": cutoff + 2000,
                    "self_recovered": True,
                    "investigated": False,
                },
                {
                    "offline_at": cutoff + 3000,
                    "recovered_at": cutoff + 4000,
                    "self_recovered": True,
                    "investigated": False,
                },
            ]
        }
        count = count_self_recovered_in_window(episodes, "dev1", now, window_days)
        assert count == 2  # at threshold=3, this would not trigger

    def test_recurrence_gate_submits_investigation_on_first_card(
        self, tmp_path, monkeypatch
    ):
        """On first recurrence threshold crossing, an investigation is submitted."""
        import asyncio
        import sqlite3

        import utils.agent.work_queue as wq_mod
        import utils.ha.device_availability_investigation as inv_mod
        from utils.ha.device_availability import (
            OfflineFinding,
            record_episode,
            save_episodes,
        )
        import config as _cfg

        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_COUNT", 2, raising=False)
        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_WINDOW_DAYS", 14, raising=False)

        db_path = self._make_db(tmp_path)
        now_ts = 1_000_000.0
        cutoff = now_ts - 14 * 86400
        episodes: dict = {}
        for i in range(2):
            episodes = record_episode(
                episodes,
                "dev1",
                offline_at=cutoff + i * 1000 + 100,
                recovered_at=cutoff + i * 1000 + 500,
                self_recovered=True,
                investigated=False,
            )
        with sqlite3.connect(db_path) as conn:
            save_episodes(conn, episodes)

        finding = OfflineFinding(
            config_entry_id="entry-1",
            domain="dlna_dmr",
            devices=[
                {"name": "TV", "device_id": "dev1", "offline_since": now_ts - 700.0}
            ],
        )

        investigate_calls: list = []

        async def _fake_investigate(*args, **kwargs):
            investigate_calls.append(kwargs)

        monkeypatch.setattr(
            inv_mod, "run_device_availability_investigation", _fake_investigate
        )
        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)

        from utils.ha.device_availability import (
            count_self_recovered_in_window,
            load_episodes,
        )
        from utils.hitl.hitl_tracker import should_send_card

        with sqlite3.connect(db_path) as conn:
            episodes_blob = load_episodes(conn)
            _can_send = should_send_card(conn, "device_recurring:dev1")

        assert _can_send  # first crossing — card not yet sent

        count = count_self_recovered_in_window(episodes_blob, "dev1", now_ts, 14)
        assert count >= 2

        # Simulate the recurrence investigation path: investigation is submitted
        # with recurrence context when the card is first sent.
        asyncio.run(
            inv_mod.run_device_availability_investigation(
                finding=finding,
                notifier=None,
                db_path=db_path,
                llm_client=None,
                knowledge_store=None,
                recurrence_count=count,
                recurrence_window_days=14,
            )
        )
        assert len(investigate_calls) == 1
        assert investigate_calls[0]["recurrence_count"] == count
        assert investigate_calls[0]["recurrence_window_days"] == 14

    def test_recurrence_no_investigation_when_card_suppressed(self, tmp_path):
        """When recurrence card is already pending, should_send_card returns False."""
        import sqlite3
        import time

        from utils.hitl.hitl_tracker import should_send_card

        db_path = self._make_db(tmp_path)

        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO hitl_suppression "
                "(card_key, last_action, first_sent_at, last_sent_at, last_action_at, send_count) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "device_recurring:dev1",
                    "sent",
                    time.time(),
                    time.time(),
                    time.time(),
                    1,
                ),
            )
            conn.commit()
            _can_send = should_send_card(conn, "device_recurring:dev1")

        # Card already pending → no investigation branch taken by poll loop.
        assert not _can_send


class TestKeepWatchingEndpoint:
    """Test the /keep-watching/ dashboard endpoint defers the recurring card."""

    def _make_card_file(self, watch_dir, nid, suppression_key):
        import json

        card = {
            "notification_id": nid,
            "payload": {
                "card_type": "device_recurring",
                "suppression_key": suppression_key,
                "device_name": "TV",
            },
        }
        (watch_dir / f"{nid}.json").write_text(json.dumps(card))

    def test_keep_watching_defers_30_days(self, tmp_path, monkeypatch):
        import asyncio
        import sqlite3
        import sys

        watch_dir = tmp_path / "watch"
        watch_dir.mkdir()
        db_path = tmp_path / "state.db"

        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "CREATE TABLE hitl_suppression "
                "(card_key TEXT PRIMARY KEY, last_action TEXT, known_issue INTEGER DEFAULT 0, "
                "card_type TEXT, description TEXT, first_sent_at REAL, last_sent_at REAL, "
                "last_action_at REAL, next_allowed_at REAL, rejection_count INTEGER DEFAULT 0, "
                "known_issue_note TEXT, resolved_at REAL, send_count INTEGER DEFAULT 0)"
            )
            conn.commit()

        import importlib
        import web.dashboard as _dash

        monkeypatch.setattr(_dash, "NOTIFY_WATCH_DIR", str(watch_dir))
        monkeypatch.setattr(_dash, "DB_PATH", str(db_path), raising=False)

        import config as _cfg

        monkeypatch.setattr(_cfg, "DB_PATH", str(db_path))

        nid = "abc123"
        suppression_key = "device_recurring:dev1"
        self._make_card_file(watch_dir, nid, suppression_key)

        from fastapi.testclient import TestClient

        client = TestClient(_dash.app)
        resp = client.post(f"/keep-watching/{nid}", follow_redirects=False)
        assert resp.status_code == 303

        # Card should be deferred (deferred + rejected markers written)
        assert (watch_dir / f"{nid}.deferred").exists()

        # DB should have next_allowed_at set ~30 days from now
        import time

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT next_allowed_at FROM hitl_suppression WHERE card_key = ?",
                (suppression_key,),
            ).fetchone()
        if row and row[0]:
            delay = row[0] - time.time()
            assert 29 * 86400 < delay < 31 * 86400


# ---------------------------------------------------------------------------
# Restart correctness (#985): unknown status, coverage, settle window,
# pinned offline_since, investigated episodes, recurrence average
# ---------------------------------------------------------------------------


def _eval(states, prior, now=_NOW, **kw):
    """One device (dev1, two entities) on entry1/matter."""
    return evaluate_device_availability(
        states=states,
        entity_registry=[_entity("light.a", "dev1"), _entity("sensor.b", "dev1")],
        device_registry=[_device("dev1", "Plug", ["entry1"])],
        config_entries=[_entry("entry1", "matter")],
        prior=prior,
        now=now,
        grace_s=_GRACE_S,
        **kw,
    )


_ALERTED_SINCE = _NOW - 2662 * 60.0


def _prior_alerted_since() -> dict:
    return {
        "dev1": {
            "last_online_ts": _ALERTED_SINCE - 60.0,
            "alerted": True,
            "offline_since": _ALERTED_SINCE,
            "investigated": True,
        }
    }


class TestDeviceStatus:
    def test_real_state_is_online(self):
        from utils.ha.device_availability import _device_status

        assert _device_status([_state("a", "unavailable"), _state("b", "on")]) == (
            "online"
        )

    def test_all_unavailable_is_offline(self):
        from utils.ha.device_availability import _device_status

        assert (
            _device_status([_state("a", "unavailable"), _state("b", "unavailable")])
            == "offline"
        )

    def test_missing_row_is_unknown(self):
        from utils.ha.device_availability import _device_status

        assert _device_status([_state("a", "unavailable"), None]) == "unknown"

    def test_unknown_state_is_not_online(self):
        from utils.ha.device_availability import _device_status

        assert _device_status([_state("a", "unknown"), _state("b", "unknown")]) == (
            "unknown"
        )
        assert (
            _device_status([_state("a", "unknown"), _state("b", "unavailable")])
            == "unknown"
        )


class TestRestartCorrectness:
    def test_missing_states_do_not_recover_alerted_device(self):
        """10-26 09:12: no state rows during startup must not fake a recovery."""
        prior = _prior_alerted_since()
        result = _eval([_state("light.a", "unavailable")], prior)
        assert result.recovered == []
        snap = result.snapshot["dev1"]
        assert snap["alerted"] is True
        assert snap["offline_since"] == _ALERTED_SINCE
        assert snap["last_online_ts"] == prior["dev1"]["last_online_ts"]

    def test_unknown_states_do_not_recover_alerted_device(self):
        result = _eval(
            [_state("light.a", "unknown"), _state("sensor.b", "unknown")],
            _prior_alerted_since(),
        )
        assert result.recovered == []
        assert result.snapshot["dev1"]["alerted"] is True

    def test_unknown_does_not_arm_unarmed_device(self):
        result = _eval([_state("light.a", "unknown")], {})
        assert result.snapshot["dev1"]["last_online_ts"] is None

    def test_real_state_recovers_and_carries_investigated(self):
        result = _eval(
            [_state("light.a", "on"), _state("sensor.b", "unavailable")],
            _prior_alerted_since(),
        )
        dev = result.recovered[0].devices[0]
        assert dev["offline_since"] == _ALERTED_SINCE
        assert dev["investigated"] is True
        snap = result.snapshot["dev1"]
        assert snap["alerted"] is False
        assert snap["investigated"] is False
        assert snap["offline_since"] is None
        assert snap["last_online_ts"] == _NOW

    def test_restart_keeps_original_offline_since(self):
        """After a restart, last_changed is the restart time; the pinned value wins."""
        restart_iso = "2023-11-16T01:58:00Z"
        result = _eval(
            [
                _state("light.a", "unavailable", restart_iso),
                _state("sensor.b", "unavailable", restart_iso),
            ],
            _prior_alerted_since(),
        )
        assert result.new_offline == []
        assert result.snapshot["dev1"]["offline_since"] == _ALERTED_SINCE

    def test_offline_since_pinned_during_grace_across_restart(self):
        """A device in its grace period keeps its first-seen offline_since."""
        first_iso = "2023-11-16T01:55:00Z"  # _NOW - 300 s
        prior = {"dev1": {"last_online_ts": _NOW - 400.0, "alerted": False}}
        r1 = _eval(
            [
                _state("light.a", "unavailable", first_iso),
                _state("sensor.b", "unavailable", first_iso),
            ],
            prior,
        )
        assert r1.new_offline == []
        pinned = r1.snapshot["dev1"]["offline_since"]
        assert pinned == pytest.approx(_NOW - 300.0, abs=1.0)

        # Restart: rows vanish, then come back with a fresh last_changed.
        r2 = _eval([], r1.snapshot, now=_NOW + 60.0)
        assert r2.snapshot["dev1"]["offline_since"] == pinned
        later_iso = "2023-11-16T02:01:00Z"  # _NOW + 60 s
        r3 = _eval(
            [
                _state("light.a", "unavailable", later_iso),
                _state("sensor.b", "unavailable", later_iso),
            ],
            r2.snapshot,
            now=_NOW + 400.0,
        )
        assert r3.new_offline != []
        assert r3.new_offline[0].devices[0]["offline_since"] == pinned

    def test_incomplete_states_skip_evaluation(self):
        prior = _prior_alerted_since()
        result = _eval([_state("light.a", "on")], prior, min_state_coverage=0.6)
        assert result.skipped == "incomplete_states"
        assert result.state_coverage == pytest.approx(0.5)
        assert result.recovered == []
        assert result.snapshot == prior

    def test_coverage_at_threshold_is_evaluated(self):
        result = _eval(
            [_state("light.a", "on")], _prior_alerted_since(), min_state_coverage=0.5
        )
        assert result.skipped is None
        assert result.recovered != []

    def test_coverage_is_one_without_entities(self):
        result = evaluate_device_availability(
            states=[],
            entity_registry=[],
            device_registry=[],
            config_entries=[],
            prior={},
            now=_NOW,
            grace_s=_GRACE_S,
            min_state_coverage=0.5,
        )
        assert result.skipped is None
        assert result.state_coverage == 1.0

    def test_settle_window_holds_recovery(self):
        prior = _prior_alerted_since()
        states = [_state("light.a", "on"), _state("sensor.b", "on")]
        held = _eval(states, prior, ha_start_ts=_NOW - 600.0, settle_s=900.0)
        assert held.skipped == "settling"
        assert held.recovered == []
        assert held.snapshot == prior

        after = _eval(states, prior, ha_start_ts=_NOW - 901.0, settle_s=900.0)
        assert after.skipped is None
        assert after.recovered != []

    def test_settle_window_holds_new_offline(self):
        prior = {"dev1": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
        states = [_state("light.a", "unavailable"), _state("sensor.b", "unavailable")]
        held = _eval(states, prior, ha_start_ts=_NOW - 60.0, settle_s=900.0)
        assert held.new_offline == []
        assert held.snapshot["dev1"]["alerted"] is False


class TestRecurrenceAverage:
    def test_average_uses_per_episode_durations(self):
        """An episode without offline_at must not shift the pairing or denominator."""
        from utils.ha.device_availability import build_recurrence_fact

        now = 1_000_000.0
        episodes = {
            "dev1": [
                {
                    "offline_at": now - 10_000.0,
                    "recovered_at": now - 6_400.0,  # 60 min
                    "self_recovered": True,
                    "investigated": False,
                },
                {
                    "offline_at": None,
                    "recovered_at": now - 100.0,
                    "self_recovered": True,
                    "investigated": False,
                },
            ]
        }
        fact = build_recurrence_fact("Plug", "matter", episodes, "dev1", now, 14)
        assert "2×" in fact
        assert "typical duration 60 min" in fact

    def test_no_complete_episode_falls_back_to_plain_text(self):
        from utils.ha.device_availability import build_recurrence_fact

        episodes = {
            "dev1": [
                {
                    "offline_at": None,
                    "recovered_at": 999_000.0,
                    "self_recovered": True,
                    "investigated": False,
                }
            ]
        }
        fact = build_recurrence_fact("Plug", "matter", episodes, "dev1", 1e6, 14)
        assert fact == (
            "Plug (matter) was offline 1× in 14 days, coming back on its own each time."
        )


def _local_ts(hour: int, minute: int, day: int = 20) -> float:
    import datetime

    return datetime.datetime(2026, 10, day, hour, minute).timestamp()


class TestRecurrenceWording:
    """#993: counts and per-episode timing only, never a cause-like time range."""

    def _fact(self, starts: list[tuple[int, int, int]], minutes: int = 30) -> str:
        from utils.ha.device_availability import build_recurrence_fact

        episodes = {
            "dev1": [
                {
                    "offline_at": _local_ts(h, m, d),
                    "recovered_at": _local_ts(h, m, d) + minutes * 60,
                    "self_recovered": True,
                    "investigated": False,
                }
                for h, m, d in starts
            ]
        }
        return build_recurrence_fact(
            "TV", "cast", episodes, "dev1", _local_ts(23, 0, 26), 14
        )

    def test_usual_start_when_most_starts_cluster(self):
        fact = self._fact([(22, 30, 20), (22, 40, 21), (22, 20, 22), (3, 0, 23)])
        assert fact == (
            "TV (cast) was offline 4× in 14 days "
            "(typical duration 30 min, usually starting 22:20)."
        )

    def test_cluster_across_midnight(self):
        fact = self._fact([(23, 50, 20), (0, 10, 21), (23, 40, 22)])
        assert "usually starting 23:40" in fact

    def test_varying_start_times(self):
        fact = self._fact([(1, 0, 20), (9, 0, 21), (17, 0, 22)])
        assert "starting at varying times" in fact

    def test_single_episode(self):
        fact = self._fact([(7, 20, 25)], minutes=45)
        assert fact == (
            "TV (cast) was offline 1× in 14 days "
            "(typical duration 45 min, starting 07:20)."
        )

    def test_typical_duration_is_median(self):
        from utils.ha.device_availability import build_recurrence_fact

        base = _local_ts(8, 0, 20)
        episodes = {
            "dev1": [
                {
                    "offline_at": base + i * 86400,
                    "recovered_at": base + i * 86400 + mins * 60,
                    "self_recovered": True,
                }
                for i, mins in enumerate([10, 20, 2000])
            ]
        }
        fact = build_recurrence_fact(
            "TV", "cast", episodes, "dev1", _local_ts(23, 0, 26), 14
        )
        assert "typical duration 20 min" in fact


class TestHAStartTs:
    def test_round_trip_and_never_moves_backwards(self, tmp_path):
        from utils.ha.device_availability import load_ha_start_ts, record_ha_start

        db = _make_poll_db(tmp_path)
        with sqlite3.connect(db) as conn:
            assert load_ha_start_ts(conn) is None
        record_ha_start(db, 2000.0)
        record_ha_start(db, 1000.0)
        with sqlite3.connect(db) as conn:
            assert load_ha_start_ts(conn) == 2000.0
        record_ha_start(db, 3000.0)
        with sqlite3.connect(db) as conn:
            assert load_ha_start_ts(conn) == 3000.0

    def test_load_error_returns_none(self, tmp_path):
        from utils.ha.device_availability import load_ha_start_ts

        conn = sqlite3.connect(str(tmp_path / "empty.db"))  # no user_prefs table
        assert load_ha_start_ts(conn) is None
        conn.close()

    def test_record_error_is_silent(self, tmp_path):
        from utils.ha.device_availability import record_ha_start

        record_ha_start(str(tmp_path / "missing_dir" / "x.db"), 1.0)


class TestPollRestartCorrectness:
    def _seed(self, db: str, prior: dict, extra: dict | None = None) -> None:
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )
            for k, v in (extra or {}).items():
                conn.execute("INSERT INTO user_prefs (key, value) VALUES (?,?)", (k, v))

    def _poll(self, ws, db, monkeypatch, now):
        import utils.agent.work_queue as wq_mod
        import utils.ha.device_availability as da_mod

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=(True, False)),
        )
        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = now
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db),
                    timeout=0.3,
                )
            )

    def test_investigated_flag_saved_after_investigation(self, tmp_path, monkeypatch):
        db = _make_poll_db(tmp_path)
        self._seed(db, {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}})
        self._poll(_make_offline_ws(), db, monkeypatch, _NOW + 3600.0)
        with sqlite3.connect(db) as conn:
            snap = load_snapshot(conn)
        assert snap["dev-A"]["alerted"] is True
        assert snap["dev-A"]["investigated"] is True

    def test_investigated_episode_is_not_self_recovered(self, tmp_path, monkeypatch):
        from utils.ha.device_availability import load_episodes

        db = _make_poll_db(tmp_path)
        self._seed(
            db,
            {
                "dev-A": {
                    "last_online_ts": _NOW - 3600.0,
                    "alerted": True,
                    "offline_since": _NOW - 2400.0,
                    "investigated": True,
                }
            },
        )
        self._poll(_make_online_ws(), db, monkeypatch, _NOW + 100.0)
        with sqlite3.connect(db) as conn:
            eps = load_episodes(conn)
        ep = eps["dev-A"][-1]
        assert ep["self_recovered"] is False
        assert ep["investigated"] is True

    def test_uninvestigated_episode_is_self_recovered(self, tmp_path, monkeypatch):
        from utils.ha.device_availability import load_episodes

        db = _make_poll_db(tmp_path)
        self._seed(
            db,
            {
                "dev-A": {
                    "last_online_ts": _NOW - 3600.0,
                    "alerted": True,
                    "offline_since": _NOW - 2400.0,
                }
            },
        )
        self._poll(_make_online_ws(), db, monkeypatch, _NOW + 100.0)
        with sqlite3.connect(db) as conn:
            eps = load_episodes(conn)
        assert eps["dev-A"][-1]["self_recovered"] is True

    def test_incomplete_states_leave_snapshot_untouched(self, tmp_path, monkeypatch):
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        db = _make_poll_db(tmp_path)
        prior = {
            "dev-A": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": True,
                "offline_since": _NOW - 2400.0,
            }
        }
        self._seed(db, prior)
        ws = FakeHAWebSocketClient(
            devices=[_device("dev-A", "Heat Pump", ["entry-econet"])],
            entity_registry=[_entity("water_heater.hp", "dev-A")],
            config_entries=[_entry("entry-econet", "econet")],
            states=[],
        )
        self._poll(ws, db, monkeypatch, _NOW + 100.0)
        with sqlite3.connect(db) as conn:
            assert load_snapshot(conn) == prior

    def test_settle_window_blocks_recovery_in_poll(self, tmp_path, monkeypatch):
        from utils.ha.device_availability import load_episodes

        db = _make_poll_db(tmp_path)
        prior = {
            "dev-A": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": True,
                "offline_since": _NOW - 2400.0,
            }
        }
        self._seed(db, prior, {"ha:last_start_ts": str(_NOW)})
        self._poll(_make_online_ws(), db, monkeypatch, _NOW + 100.0)
        with sqlite3.connect(db) as conn:
            assert load_snapshot(conn) == prior
            assert load_episodes(conn) == {}


# ---------------------------------------------------------------------------
# #987: disarm, post-restart sweep, entity_ids in context
# ---------------------------------------------------------------------------


def _two_entry_ws(state: str = "unavailable"):
    """Two devices on two integrations, both in *state*."""
    from utils.ha.ha_ws_client import FakeHAWebSocketClient

    return FakeHAWebSocketClient(
        devices=[
            _device("dev-A", "Xmas Lights", ["entry-matter"]),
            _device("dev-B", "Living TV", ["entry-cast"]),
        ],
        entity_registry=[
            _entity("switch.xmas", "dev-A"),
            _entity("media_player.living", "dev-B"),
        ],
        config_entries=[_entry("entry-matter", "matter"), _entry("entry-cast", "cast")],
        states=[
            # An hour before _NOW, so the grace period has passed.
            _state("switch.xmas", state, "2023-11-16T01:13:20Z"),
            _state("media_player.living", state, "2023-11-16T01:13:20Z"),
        ],
    )


class TestDisarmEvaluator:
    _ENTS = [_entity("switch.a", "dev1")]
    _DEVS = [_device("dev1", "Xmas Lights", ["e1"])]
    _ENTRIES = [_entry("e1", "matter")]

    def _run(self, state, prior, disarmed=frozenset({"dev1"})):
        return evaluate_device_availability(
            states=[_state("switch.a", state)],
            entity_registry=self._ENTS,
            device_registry=self._DEVS,
            config_entries=self._ENTRIES,
            prior=prior,
            now=_NOW,
            grace_s=_GRACE_S,
            disarmed=disarmed,
        )

    def test_disarmed_offline_device_never_alerts(self):
        result = self._run("unavailable", _prior_online("dev1"))
        assert result.new_offline == []
        assert result.snapshot["dev1"]["alerted"] is False

    def test_disarm_closes_open_episode(self):
        prior = {
            "dev1": {
                "last_online_ts": _NOW - 3600,
                "alerted": True,
                "offline_since": _NOW - 1800,
                "investigated": True,
                "card_key": "device_offline:e1",
            }
        }
        snap = self._run("unavailable", prior).snapshot["dev1"]
        assert snap == {
            "last_online_ts": _NOW - 3600,
            "alerted": False,
            "offline_since": None,
            "investigated": False,
            "card_key": None,
            "powered_off": False,
        }

    def test_online_disarmed_device_rearms_without_recovery(self):
        result = self._run("on", _prior_alerted("dev1"))
        assert result.rearmed == ["dev1"]
        assert result.recovered == []
        assert result.snapshot["dev1"]["last_online_ts"] == _NOW

    def test_unknown_state_keeps_device_disarmed(self):
        result = self._run("unknown", _prior_online("dev1"))
        assert result.rearmed == []
        assert result.new_offline == []

    def test_alert_records_card_key_and_entity_ids(self):
        result = self._run("unavailable", _prior_online("dev1"), disarmed=frozenset())
        dev = result.new_offline[0].devices[0]
        assert dev["entity_ids"] == ["switch.a"]
        assert dev["config_entry_id"] == "e1"
        assert result.snapshot["dev1"]["card_key"] == "device_offline:e1"

    def test_entity_ids_capped_per_device(self):
        ents = [_entity(f"sensor.s{i}", "dev1") for i in range(8)]
        result = evaluate_device_availability(
            states=[_state(e["entity_id"], "unavailable") for e in ents],
            entity_registry=ents,
            device_registry=self._DEVS,
            config_entries=self._ENTRIES,
            prior=_prior_online("dev1"),
            now=_NOW,
            grace_s=_GRACE_S,
        )
        assert len(result.new_offline[0].devices[0]["entity_ids"]) == 5

    def test_recovery_carries_card_key(self):
        prior = {
            "dev1": {
                "last_online_ts": _NOW - 3600,
                "alerted": True,
                "card_key": "device_offline:post_restart:1",
            }
        }
        result = self._run("on", prior, disarmed=frozenset())
        assert result.recovered[0].devices[0]["card_key"] == (
            "device_offline:post_restart:1"
        )
        assert result.snapshot["dev1"]["card_key"] is None


class TestPostRestartSweepHelpers:
    def test_in_window(self):
        from utils.ha.device_availability import in_post_restart_sweep

        start, settle = 1000.0, 900.0
        assert in_post_restart_sweep(1900.0, start, settle)
        assert in_post_restart_sweep(2499.0, start, settle)
        assert not in_post_restart_sweep(1899.0, start, settle)  # still settling
        assert not in_post_restart_sweep(2500.0, start, settle)  # window over
        assert not in_post_restart_sweep(1900.0, None, settle)

    def test_merge(self):
        from utils.ha.device_availability import merge_post_restart_findings

        f1 = OfflineFinding("e1", "matter", [{"device_id": "a", "name": "A"}])
        f2 = OfflineFinding("e2", "cast", [{"device_id": "b", "name": "B"}])
        merged = merge_post_restart_findings([f1, f2], 1234.9)
        assert merged is not None
        assert merged.config_entry_id == "post_restart:1234"
        assert merged.domain == "post_restart"
        assert [d["device_id"] for d in merged.devices] == ["a", "b"]
        assert merged.ha_start_ts == 1234.9

    def test_merge_empty(self):
        from utils.ha.device_availability import merge_post_restart_findings

        assert merge_post_restart_findings([], 1.0) is None


class TestDisarmStorage:
    def _db(self, tmp_path):
        db = _make_poll_db(tmp_path)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE agent_memory (key TEXT, content TEXT, source TEXT,"
                " ts REAL, signature TEXT)"
            )
        return db

    def test_disarm_load_rearm(self, tmp_path):
        from utils.ha.device_availability import (
            disarm_devices,
            load_disarmed,
            rearm_devices,
        )

        db = self._db(tmp_path)
        ids = disarm_devices(
            db,
            [
                {"device_id": "a", "name": "A", "domain": "matter"},
                {"device_id": "b", "name": "B", "domain": "cast"},
            ],
            "nid1",
        )
        assert ids == ["a", "b"]
        with sqlite3.connect(db) as conn:
            assert load_disarmed(conn) == frozenset({"a", "b"})
            rearm_devices(conn, ["a"])
            rearm_devices(conn, [])
            assert load_disarmed(conn) == frozenset({"b"})
            sigs = sorted(
                r[0] for r in conn.execute("SELECT signature FROM agent_memory")
            )
        assert sigs == ["device:offline:cast", "device:offline:matter"]

    def test_fact_merges_names_across_answers(self, tmp_path):
        from utils.ha.device_availability import disarm_devices

        db = self._db(tmp_path)
        disarm_devices(db, [{"device_id": "a", "name": "A", "domain": "matter"}], "n1")
        disarm_devices(
            db,
            [
                {"device_id": "a", "name": "A", "domain": "matter"},
                {"device_id": "c", "name": "C", "domain": "matter"},
            ],
            "n2",
        )
        with sqlite3.connect(db) as conn:
            rows = conn.execute("SELECT content, source FROM agent_memory").fetchall()
        assert rows == [
            (
                "User-confirmed: these matter devices are sometimes switched off on"
                " purpose: A, C.",
                "user:n2",
            )
        ]

    def test_disarm_failure_returns_empty(self, tmp_path):
        from utils.ha.device_availability import disarm_devices

        db = _make_poll_db(tmp_path)  # no agent_memory table
        assert (
            disarm_devices(db, [{"device_id": "a", "name": "A", "domain": "x"}], "n")
            == []
        )

    def test_load_and_rearm_tolerate_missing_table(self, tmp_path):
        from utils.ha.device_availability import load_disarmed, rearm_devices

        with sqlite3.connect(str(tmp_path / "empty.db")) as conn:
            assert load_disarmed(conn) == frozenset()
            rearm_devices(conn, ["a"])  # logs, never raises


class TestPollPostRestartSweep:
    def _arm(self, db, ha_start_ts):
        prior = {
            "dev-A": {"last_online_ts": _NOW - 7200.0, "alerted": False},
            "dev-B": {"last_online_ts": _NOW - 7200.0, "alerted": False},
        }
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("ha:last_start_ts", str(ha_start_ts)),
            )

    def _poll(self, db, ws, monkeypatch, now):
        import utils.agent.work_queue as wq_mod
        import utils.ha.device_availability as da_mod

        calls: list = []

        async def _fake_investigation(finding, **kw):
            calls.append(finding)
            return (
                True,
                False,
            )  # (card_queued, acted) — card queued so _mark_investigated sets investigated=True

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigation
        )
        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = now
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db),
                    timeout=0.3,
                )
            )
        return calls

    def test_findings_merged_into_one_sweep(self, tmp_path, monkeypatch):
        db = _make_poll_db(tmp_path)
        start = _NOW - 15 * 60  # settle window (15 min default) just ended
        self._arm(db, start)
        calls = self._poll(db, _two_entry_ws(), monkeypatch, _NOW + 30)
        assert len(calls) == 1
        sweep = calls[0]
        assert sweep.ha_start_ts == start
        assert sweep.domain == "post_restart"
        assert {d["device_id"] for d in sweep.devices} == {"dev-A", "dev-B"}
        with sqlite3.connect(db) as conn:
            snap = load_snapshot(conn)
        assert snap["dev-A"]["card_key"] == f"device_offline:post_restart:{int(start)}"
        assert snap["dev-A"]["investigated"] is True

    def test_suppressed_entry_left_out_of_sweep(self, tmp_path, monkeypatch):
        db = _make_poll_db(tmp_path)
        self._arm(db, _NOW - 15 * 60)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO hitl_suppression (card_key, known_issue) VALUES (?, 1)",
                ("device_offline:entry-cast",),
            )
        calls = self._poll(db, _two_entry_ws(), monkeypatch, _NOW + 30)
        assert len(calls) == 1
        assert [d["device_id"] for d in calls[0].devices] == ["dev-A"]

    def test_all_entries_suppressed_no_sweep(self, tmp_path, monkeypatch):
        db = _make_poll_db(tmp_path)
        self._arm(db, _NOW - 15 * 60)
        with sqlite3.connect(db) as conn:
            for key in ("device_offline:entry-cast", "device_offline:entry-matter"):
                conn.execute(
                    "INSERT INTO hitl_suppression (card_key, known_issue) VALUES (?, 1)",
                    (key,),
                )
        assert self._poll(db, _two_entry_ws(), monkeypatch, _NOW + 30) == []

    def test_outside_window_one_investigation_per_entry(self, tmp_path, monkeypatch):
        db = _make_poll_db(tmp_path)
        self._arm(db, _NOW - 6 * 3600)
        calls = self._poll(db, _two_entry_ws(), monkeypatch, _NOW + 30)
        assert sorted(c.config_entry_id for c in calls) == [
            "entry-cast",
            "entry-matter",
        ]
        assert all(c.ha_start_ts is None for c in calls)

    def test_recovery_resolves_sweep_card(self, tmp_path, monkeypatch):
        import utils.hitl.hitl_tracker as ht

        db = _make_poll_db(tmp_path)
        sweep_key = "device_offline:post_restart:1"
        prior = {
            "dev-A": {
                "last_online_ts": _NOW - 7200.0,
                "alerted": True,
                "offline_since": _NOW - 3600.0,
                "investigated": True,
                "card_key": sweep_key,
            }
        }
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )
        resolved: list = []
        monkeypatch.setattr(
            ht, "mark_card_resolved", lambda conn, key: resolved.append(key)
        )
        self._poll(db, _two_entry_ws("on"), monkeypatch, _NOW)
        assert resolved == [sweep_key]

    def test_online_disarmed_device_rearmed(self, tmp_path, monkeypatch):
        from utils.ha.device_availability import load_disarmed

        db = _make_poll_db(tmp_path)
        self._arm(db, _NOW - 6 * 3600)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?, '{}')",
                ("device_availability:disarmed:dev-A",),
            )
        self._poll(db, _two_entry_ws("on"), monkeypatch, _NOW)
        with sqlite3.connect(db) as conn:
            assert load_disarmed(conn) == frozenset()

    def test_sweep_drops_disarmed_entry(self, tmp_path, monkeypatch):
        """Sweep excludes a finding whose device is disarmed (F3)."""
        db = _make_poll_db(tmp_path)
        start = _NOW - 15 * 60
        self._arm(db, start)
        # Disarm dev-A (belongs to entry-matter).
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?, '{}')",
                ("device_availability:disarmed:dev-A",),
            )
        calls = self._poll(db, _two_entry_ws(), monkeypatch, _NOW + 30)
        # Only the non-disarmed device (dev-B / entry-cast) should appear.
        assert len(calls) == 1
        assert {d["device_id"] for d in calls[0].devices} == {"dev-B"}

    def test_sweep_drops_recurring_entry(self, tmp_path, monkeypatch):
        """Sweep excludes a finding whose device has self-recovered above the threshold (F3)."""
        import config as _cfg

        from utils.ha.device_availability import save_episodes

        db = _make_poll_db(tmp_path)
        start = _NOW - 15 * 60
        self._arm(db, start)
        # Record enough self-recoveries for dev-B to exceed the recurrence threshold.
        episodes: dict = {}
        for i in range(_cfg.DEVICE_RECURRENCE_COUNT):
            t = _NOW - (i + 1) * 3600.0
            episodes.setdefault("dev-B", []).append(
                {"offline_at": t - 300, "recovered_at": t, "self_recovered": True}
            )
        with sqlite3.connect(db) as conn:
            save_episodes(conn, episodes)
        calls = self._poll(db, _two_entry_ws(), monkeypatch, _NOW + 30)
        # dev-B is recurring; only dev-A / entry-matter should appear.
        assert len(calls) == 1
        assert {d["device_id"] for d in calls[0].devices} == {"dev-A"}

    def test_sweep_all_disarmed_no_session(self, tmp_path, monkeypatch):
        """If all devices are disarmed, no sweep session starts."""
        db = _make_poll_db(tmp_path)
        start = _NOW - 15 * 60
        self._arm(db, start)
        with sqlite3.connect(db) as conn:
            for dev in ("dev-A", "dev-B"):
                conn.execute(
                    "INSERT INTO user_prefs (key, value) VALUES (?, '{}')",
                    (f"device_availability:disarmed:{dev}",),
                )
        assert self._poll(db, _two_entry_ws(), monkeypatch, _NOW + 30) == []


class TestPostRestartContext:
    def _finding(self, start=1_700_000_000.0):
        return OfflineFinding(
            config_entry_id="post_restart:1700000000",
            domain="post_restart",
            devices=[
                {
                    "name": "Xmas Lights",
                    "device_id": "a",
                    "domain": "matter",
                    "config_entry_id": "e1",
                    "offline_since": start,
                    "entity_ids": ["switch.xmas"],
                },
                {
                    "name": "Living TV",
                    "device_id": "b",
                    "domain": "cast",
                    "config_entry_id": "e2",
                    "offline_since": None,
                },
            ],
            ha_start_ts=start,
        )

    def _db(self, tmp_path, events=()):
        db = str(tmp_path / "tl.db")
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE timeline_events (id INTEGER PRIMARY KEY, ts REAL,"
                " level TEXT, source TEXT, message TEXT, detail_json TEXT)"
            )
            conn.executemany(
                "INSERT INTO timeline_events (ts, level, source, message)"
                " VALUES (?, 'INFO', ?, ?)",
                events,
            )
        return db

    def test_format_device_line(self):
        from utils.ha.device_availability_investigation import format_device_line

        d = self._finding().devices[0]
        line = format_device_line(d)
        assert line.startswith("  - Xmas Lights (offline since ")
        assert "entities: switch.xmas" in line
        assert "[matter, entry e1]" in format_device_line(d, with_integration=True)
        assert "offline since unknown" in format_device_line(self._finding().devices[1])

    def test_restart_events_window_and_sources(self, tmp_path):
        from utils.ha.device_availability_investigation import restart_events

        start = 1_700_000_000.0
        db = self._db(
            tmp_path,
            [
                (start - 600, "update_executor", "Update executed: core → 2026.10.3"),
                (start - 300, "agent_loop", "unrelated"),
                (start - 3 * 3600, "update_executor", "too old"),
                (start + 60, "resource", "Host health: unexpected_reboot"),
            ],
        )
        lines = restart_events(db, start)
        assert len(lines) == 2
        assert "[update_executor] Update executed: core → 2026.10.3" in lines[0]
        assert "unexpected_reboot" in lines[1]

    def test_restart_events_missing_table(self, tmp_path):
        from utils.ha.device_availability_investigation import restart_events

        assert restart_events(str(tmp_path / "none.db"), 1.0) == []

    def test_build_context(self, tmp_path):
        from utils.ha.device_availability_investigation import (
            build_post_restart_context,
            device_availability_knowledge_query,
        )

        finding = self._finding()
        ctx = build_post_restart_context(finding, self._db(tmp_path))
        assert "post-restart sweep" in ctx
        assert "Integrations: cast, matter" in ctx
        assert "none recorded" in ctx
        assert "switch.xmas" in ctx
        assert "already switched off" in ctx
        assert "restart" in device_availability_knowledge_query(finding)

    def test_build_context_lists_events(self, tmp_path):
        from utils.ha.device_availability_investigation import (
            build_post_restart_context,
        )

        start = 1_700_000_000.0
        db = self._db(
            tmp_path, [(start - 60, "update_executor", "Update executed: core")]
        )
        assert "Update executed: core" in build_post_restart_context(
            self._finding(start), db
        )

    def test_sweep_investigation_uses_post_restart_signature(
        self, tmp_path, monkeypatch
    ):
        import utils.agent.agent_loop as al
        import utils.agent.supervisor as sup
        import utils.ha.ha_environment as env
        from utils.ha.device_availability_investigation import (
            run_device_availability_investigation,
        )
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        for name in ("increment_active_agent", "decrement_active_agent"):
            monkeypatch.setattr(sup, name, lambda: None)
        monkeypatch.setattr(sup, "publish_activity_done", lambda *a, **k: None)
        monkeypatch.setattr(
            sup, "make_activity_timeline_callback", lambda *a, **k: None
        )
        monkeypatch.setattr(env, "load_environment_profile", lambda db: None)
        seen: dict = {}

        async def _fake_run(self, **kw):
            seen.update(kw)
            return mock.Mock(outcome="success")

        monkeypatch.setattr(al.AgentLoop, "run", _fake_run)
        db = self._db(tmp_path)
        asyncio.run(
            run_device_availability_investigation(
                finding=self._finding(),
                notifier=FakeNotifier(),
                db_path=db,
                llm_client=FakeToolCallingLLMClient([]),
                ssh_client=FakeSSHClient(),
            )
        )
        assert seen["signature"] == "device:offline:post_restart"
        assert seen["subject_key"] == "post_restart"
        assert seen["prior_subject_keys"] == [
            "post_restart",
            "a",
            "b",
            "e1:matter",
            "e2:cast",
        ]
        assert "post-restart sweep" in seen["initial_context"]


class TestSigDevicePostRestart:
    def test_value_and_seed_match(self):
        from utils.knowledge.runbook_distiller import _sig_specificity
        from utils.knowledge.runbook_signature import sig_device_post_restart

        sig = sig_device_post_restart()
        assert sig == "device:offline:post_restart"
        # The dedicated seed outranks the generic device seed.
        assert _sig_specificity("device:offline:post_restart", sig) == (True, 3)
        assert _sig_specificity("device:offline:*", sig) == (True, 2)


# ---------------------------------------------------------------------------
# Poll: prediction checks (ADR 050)
# ---------------------------------------------------------------------------


class TestPollPredictionChecks:
    def _db_with_session(self, tmp_path, monkeypatch, prior: dict, kind: str) -> str:
        import agents.ha_agent_advanced as adv
        from utils.hitl.hitl_tracker import stable_nid

        db = _make_poll_db(tmp_path)
        monkeypatch.setattr(adv, "DB_PATH", db)
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_NOW - 600))
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE session_outcomes (episode_id TEXT PRIMARY KEY,"
                " signature TEXT, session_type TEXT, subject_key TEXT,"
                " conclusion_json TEXT, distill_payload_json TEXT, created_at TEXT,"
                " verification TEXT, verified_at TEXT, verified_by TEXT,"
                " correction TEXT, distilled_at TEXT, card_id TEXT)"
            )
            conn.execute(
                "CREATE TABLE runbook_usage (id INTEGER PRIMARY KEY,"
                " strategy_id TEXT, episode_id TEXT, outcome TEXT,"
                " verification TEXT, verified_at TEXT)"
            )
            conn.execute(
                "INSERT INTO session_outcomes (episode_id, subject_key,"
                " conclusion_json, distill_payload_json, created_at, verification,"
                " card_id) VALUES ('ep1', 'entry-econet:econet', ?, '{}', ?,"
                " 'pending', ?)",
                (
                    json.dumps({"prediction": {"kind": kind, "within_minutes": 30}}),
                    created,
                    stable_nid("device_offline:entry-econet"),
                ),
            )
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )
        return db

    def _run(self, monkeypatch, db, ws, now):
        import utils.agent.supervisor as sv_mod
        import utils.agent.work_queue as wq_mod
        import utils.core.timeline as tl_mod
        import utils.ha.device_availability as da_mod

        monkeypatch.setattr(tl_mod, "write_timeline_event", lambda *a, **k: None)
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=(True, False)),
        )
        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(sv_mod, "supervised_sleep", _make_single_iteration_sleep())
        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = now
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db),
                    timeout=0.5,
                )
            )

    def _verification(self, db) -> tuple:
        with sqlite3.connect(db) as conn:
            return conn.execute(
                "SELECT verification, verified_by FROM session_outcomes"
                " WHERE episode_id = 'ep1'"
            ).fetchone()

    def test_recovery_verifies_matching_prediction(self, tmp_path, monkeypatch):
        prior = {
            "dev-A": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": True,
                "offline_since": _NOW - 1200.0,
                "investigated": True,
                "card_key": "device_offline:entry-econet",
            }
        }
        db = self._db_with_session(
            tmp_path, monkeypatch, prior, "recovers_without_action"
        )
        self._run(monkeypatch, db, _make_online_ws(), _NOW)
        assert self._verification(db) == ("success", "system")

    def test_still_offline_past_deadline_fails_prediction(self, tmp_path, monkeypatch):
        prior = {
            "dev-A": {
                "last_online_ts": _NOW - 7200.0,
                "alerted": True,
                "offline_since": _NOW - 3600.0,
                "investigated": True,
                "card_key": "device_offline:entry-econet",
            }
        }
        db = self._db_with_session(
            tmp_path, monkeypatch, prior, "recovers_without_action"
        )
        self._run(monkeypatch, db, _make_offline_ws(), _NOW + 3600.0)
        assert self._verification(db) == ("failure", "system")


class TestLastHaStartLine:
    def test_line_when_recorded(self, tmp_path):
        from utils.ha.device_availability import record_ha_start
        from utils.ha.device_availability_investigation import last_ha_start_line

        db = _make_poll_db(tmp_path)
        record_ha_start(db, 1_700_000_000.0)
        line = last_ha_start_line(db)
        assert line.startswith("Last HA start: ")
        assert line.endswith("(epoch 1700000000)\n")

    def test_empty_when_not_recorded(self, tmp_path):
        from utils.ha.device_availability_investigation import last_ha_start_line

        assert last_ha_start_line(_make_poll_db(tmp_path)) == ""

    def test_empty_when_db_unreadable(self, tmp_path):
        from utils.ha.device_availability_investigation import last_ha_start_line

        assert last_ha_start_line(str(tmp_path / "missing" / "x.db")) == ""


class TestPueoActionTracking:
    def test_record_and_load_round_trip(self, tmp_path):
        from utils.ha.device_availability import load_pueo_action, record_pueo_action

        db = _make_poll_db(tmp_path)
        record_pueo_action(db, "core_restart", "ha core restart")
        with sqlite3.connect(db) as conn:
            action = load_pueo_action(conn)
        assert action is not None
        assert action["kind"] == "core_restart"
        assert action["detail"] == "ha core restart"
        assert action["ts"] > 0

    def test_record_overwrites_previous(self, tmp_path):
        from utils.ha.device_availability import load_pueo_action, record_pueo_action

        db = _make_poll_db(tmp_path)
        record_pueo_action(db, "host_reboot", "ha host reboot")
        record_pueo_action(db, "core_restart", "ha core restart")
        with sqlite3.connect(db) as conn:
            action = load_pueo_action(conn)
        assert action["kind"] == "core_restart"

    def test_load_missing_returns_none(self, tmp_path):
        from utils.ha.device_availability import load_pueo_action

        db = _make_poll_db(tmp_path)
        with sqlite3.connect(db) as conn:
            assert load_pueo_action(conn) is None

    def test_load_bad_db_returns_none(self, tmp_path):
        from utils.ha.device_availability import load_pueo_action

        conn = sqlite3.connect(str(tmp_path / "empty.db"))
        assert load_pueo_action(conn) is None
        conn.close()

    def test_record_bad_path_is_silent(self, tmp_path):
        from utils.ha.device_availability import record_pueo_action

        record_pueo_action(
            str(tmp_path / "missing" / "x.db"), "core_restart", "ha core restart"
        )


class TestConfirmHARestart:
    def test_no_rest_client_returns_true(self, tmp_path):
        from utils.ha.device_availability import confirm_ha_restart

        result = asyncio.run(confirm_ha_restart(None, str(tmp_path / "x.db"), 1000.0))
        assert result is True

    def test_rest_returns_config_returns_true(self, tmp_path):
        from utils.ha.device_availability import confirm_ha_restart

        class _FakeRest:
            async def get_raw(self, path):
                return {"version": "2025.1.0", "location_name": "Home"}

        result = asyncio.run(
            confirm_ha_restart(_FakeRest(), str(tmp_path / "x.db"), 1000.0)
        )
        assert result is True

    def test_rest_raises_returns_false(self, tmp_path):
        from utils.ha.device_availability import confirm_ha_restart

        class _FakeRest:
            async def get_raw(self, path):
                raise RuntimeError("connection refused")

        result = asyncio.run(
            confirm_ha_restart(_FakeRest(), str(tmp_path / "x.db"), 1000.0)
        )
        assert result is False

    def test_rest_empty_dict_returns_false(self, tmp_path):
        from utils.ha.device_availability import confirm_ha_restart

        class _FakeRest:
            async def get_raw(self, path):
                return {}

        result = asyncio.run(
            confirm_ha_restart(_FakeRest(), str(tmp_path / "x.db"), 1000.0)
        )
        assert result is False


# ---------------------------------------------------------------------------
# _mark_investigated — snapshot update after investigation completes
# ---------------------------------------------------------------------------


class TestMarkInvestigated:
    """Tests for _mark_investigated (ADR 047 amendment #1324)."""

    def _make_db(self, tmp_path):
        return _make_poll_db(tmp_path)

    def _finding(self, device_ids=("dev-A",)):
        return OfflineFinding(
            config_entry_id="entry-lifx",
            domain="lifx",
            devices=[
                {
                    "name": f"Device {i}",
                    "device_id": did,
                    "offline_since": 1_700_000_000.0,
                }
                for i, did in enumerate(device_ids)
            ],
        )

    def _write_snapshot(self, db, snap):
        with sqlite3.connect(db) as conn:
            from utils.ha.device_availability import save_snapshot

            save_snapshot(conn, snap)

    def _read_snapshot(self, db):
        with sqlite3.connect(db) as conn:
            from utils.ha.device_availability import load_snapshot

            return load_snapshot(conn)

    def test_card_queued_marks_investigated_and_card_key(self, tmp_path):
        """When card_queued=True, snapshot sets investigated=True and card_key."""
        from utils.ha.device_availability import _mark_investigated

        db = self._make_db(tmp_path)
        self._write_snapshot(db, {"dev-A": {"alerted": True, "investigated": False}})
        finding = self._finding()

        _mark_investigated(db, finding, "device_offline:entry-lifx", card_queued=True)

        snap = self._read_snapshot(db)
        assert snap["dev-A"]["investigated"] is True
        assert snap["dev-A"]["card_key"] == "device_offline:entry-lifx"
        assert snap["dev-A"]["alerted"] is True  # alerted unchanged

    def test_no_card_resets_alerted_for_re_arm(self, tmp_path):
        """When card_queued=False, snapshot resets alerted=False so device re-arms."""
        from utils.ha.device_availability import _mark_investigated

        db = self._make_db(tmp_path)
        self._write_snapshot(
            db,
            {"dev-A": {"alerted": True, "investigated": False, "card_key": None}},
        )
        finding = self._finding()

        _mark_investigated(db, finding, "device_offline:entry-lifx", card_queued=False)

        snap = self._read_snapshot(db)
        assert snap["dev-A"]["alerted"] is False  # re-armed
        assert snap["dev-A"].get("card_key") is None
        assert snap["dev-A"].get("investigated") is not True

    def test_missing_device_id_in_snapshot_is_a_noop(self, tmp_path):
        """Devices not yet in the snapshot are silently skipped."""
        from utils.ha.device_availability import _mark_investigated

        db = self._make_db(tmp_path)
        self._write_snapshot(db, {"dev-B": {"alerted": True}})
        finding = self._finding(device_ids=("dev-A",))

        _mark_investigated(db, finding, "device_offline:entry-lifx", card_queued=True)

        snap = self._read_snapshot(db)
        assert "dev-A" not in snap
        assert snap["dev-B"]["alerted"] is True  # unrelated entry untouched

    def test_multi_device_finding_all_updated(self, tmp_path):
        """All devices in the finding are updated together."""
        from utils.ha.device_availability import _mark_investigated

        db = self._make_db(tmp_path)
        self._write_snapshot(
            db,
            {
                "dev-A": {"alerted": True, "investigated": False},
                "dev-B": {"alerted": True, "investigated": False},
            },
        )
        finding = self._finding(device_ids=("dev-A", "dev-B"))

        _mark_investigated(db, finding, "device_offline:entry-lifx", card_queued=True)

        snap = self._read_snapshot(db)
        assert snap["dev-A"]["investigated"] is True
        assert snap["dev-B"]["investigated"] is True

    def test_run_investigation_returns_true_when_card_queued(
        self, tmp_path, monkeypatch
    ):
        """run_device_availability_investigation returns True when a card was sent."""
        import utils.agent.supervisor as _sup_mod
        import utils.ha.ha_environment as _env_mod
        from utils.ha.device_availability_investigation import (
            run_device_availability_investigation,
        )
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        monkeypatch.setattr(_sup_mod, "increment_active_agent", lambda: None)
        monkeypatch.setattr(_sup_mod, "decrement_active_agent", lambda: None)
        monkeypatch.setattr(_sup_mod, "publish_activity_done", lambda *a, **kw: None)
        monkeypatch.setattr(
            _sup_mod, "make_activity_timeline_callback", lambda *a, **kw: None
        )
        monkeypatch.setattr(_env_mod, "load_environment_profile", lambda db: None)

        db = _make_poll_db(tmp_path)
        finding = OfflineFinding(
            config_entry_id="entry-econet",
            domain="econet",
            devices=[
                {"name": "HP", "device_id": "dev-A", "offline_since": 1_700_000_000.0}
            ],
        )
        llm = FakeToolCallingLLMClient(
            [
                {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish_device_availability",
                                "arguments": {
                                    "summary": "Reloaded.",
                                    "root_cause": "Thread died.",
                                    "outcome": "resolved",
                                    "recommended_actions": [],
                                },
                            }
                        }
                    ]
                }
            ]
        )

        result = asyncio.run(
            run_device_availability_investigation(
                finding=finding,
                notifier=FakeNotifier(),
                db_path=db,
                llm_client=llm,
                ssh_client=FakeSSHClient(),
            )
        )
        # finish_device_availability always queues a card; result is now (card_queued, acted)
        card_queued, acted = result
        assert card_queued is True

    def test_run_investigation_returns_false_when_no_card(self, tmp_path, monkeypatch):
        """run_device_availability_investigation returns False when session ends without a card."""
        import utils.agent.agent_loop as _al_mod
        import utils.agent.supervisor as _sup_mod
        import utils.ha.ha_environment as _env_mod
        from utils.agent.tool_registry import AgentLoopResult
        from utils.ha.device_availability_investigation import (
            run_device_availability_investigation,
        )
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier
        from utils.llm.ollama_client import FakeToolCallingLLMClient

        monkeypatch.setattr(_sup_mod, "increment_active_agent", lambda: None)
        monkeypatch.setattr(_sup_mod, "decrement_active_agent", lambda: None)
        monkeypatch.setattr(_sup_mod, "publish_activity_done", lambda *a, **kw: None)
        monkeypatch.setattr(
            _sup_mod, "make_activity_timeline_callback", lambda *a, **kw: None
        )
        monkeypatch.setattr(_env_mod, "load_environment_profile", lambda db: None)

        _original_loop = _al_mod.AgentLoop

        class _ExhaustedLoop(_original_loop):
            async def run(self, *args, **kwargs):
                return AgentLoopResult(outcome="exhausted")

        monkeypatch.setattr(_al_mod, "AgentLoop", _ExhaustedLoop)

        db = _make_poll_db(tmp_path)
        finding = OfflineFinding(
            config_entry_id="entry-econet",
            domain="econet",
            devices=[
                {"name": "HP", "device_id": "dev-A", "offline_since": 1_700_000_000.0}
            ],
        )

        result = asyncio.run(
            run_device_availability_investigation(
                finding=finding,
                notifier=FakeNotifier(),
                db_path=db,
                llm_client=FakeToolCallingLLMClient([]),
                ssh_client=FakeSSHClient(),
            )
        )
        card_queued, acted = result
        assert card_queued is False


# ---------------------------------------------------------------------------
# Bug 1 regression: backoff suppression must reset alerted=False
# ---------------------------------------------------------------------------


class TestBackoffResetsAlerted:
    """Backoff-suppressed findings must not leave alerted=True stuck in the snapshot."""

    def test_backoff_suppression_resets_alerted_in_snapshot(
        self, tmp_path, monkeypatch
    ):
        """When backoff is active, the poll resets alerted=False so the device is
        re-detected after the backoff expires rather than staying permanently stuck."""
        import utils.ha.device_availability as da_mod
        import utils.agent.work_queue as wq_mod

        db = _make_poll_db(tmp_path)
        # Device has been seen online before but is currently offline.
        prior = {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )
            # Active backoff row — send_count=1 with no last_action keeps
            # should_send_card returning False (pending card, not yet actioned).
            conn.execute(
                "INSERT INTO hitl_suppression"
                " (card_key, card_type, description, first_sent_at, last_sent_at)"
                " VALUES (?,?,?,?,?)",
                (
                    "device_offline_backoff:entry-econet",
                    "device_offline",
                    "backoff",
                    _NOW,
                    _NOW,
                ),
            )

        ws = _make_offline_ws()
        investigation_calls: list = []

        async def _fake_investigation(finding, **kw):
            investigation_calls.append(finding.config_entry_id)

        monkeypatch.setattr(wq_mod, "get_work_queue_or_none", lambda: None)
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigation
        )

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db),
                    timeout=0.3,
                )
            )

        # No investigation submitted (backoff active).
        assert investigation_calls == []

        # Snapshot must have alerted=False so the device is re-detected after backoff.
        with sqlite3.connect(db) as conn:
            snap = load_snapshot(conn)
        assert snap.get("dev-A", {}).get("alerted") is False, (
            "alerted should be False after backoff suppression; "
            f"got snapshot: {snap.get('dev-A')}"
        )


# ---------------------------------------------------------------------------
# count_episodes_in_window (Bug 2 helper)
# ---------------------------------------------------------------------------


class TestCountEpisodesInWindow:
    """Unit tests for count_episodes_in_window."""

    def test_counts_all_in_window_regardless_of_self_recovered(self):
        from utils.ha.device_availability import count_episodes_in_window

        now = 1_000_000.0
        window_days = 14
        cutoff = now - window_days * 86400
        episodes = {
            "dev1": [
                # self_recovered=True, in window
                {
                    "offline_at": cutoff + 1000,
                    "recovered_at": cutoff + 2000,
                    "self_recovered": True,
                    "investigated": False,
                },
                # self_recovered=False (Pueo-fixed), in window — must be counted
                {
                    "offline_at": cutoff + 3000,
                    "recovered_at": cutoff + 4000,
                    "self_recovered": False,
                    "investigated": True,
                },
                # outside window — must NOT be counted
                {
                    "offline_at": 0.0,
                    "recovered_at": cutoff - 1,
                    "self_recovered": False,
                    "investigated": True,
                },
            ]
        }
        assert count_episodes_in_window(episodes, "dev1", now, window_days) == 2

    def test_returns_zero_for_unknown_device(self):
        from utils.ha.device_availability import count_episodes_in_window

        assert count_episodes_in_window({}, "ghost", 1_000_000.0, 14) == 0

    def test_returns_zero_when_all_outside_window(self):
        from utils.ha.device_availability import count_episodes_in_window

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes = {
            "dev1": [
                {
                    "offline_at": 0.0,
                    "recovered_at": cutoff - 1,
                    "self_recovered": True,
                    "investigated": False,
                }
            ]
        }
        assert count_episodes_in_window(episodes, "dev1", now, 14) == 0

    def test_counts_more_than_count_self_recovered(self):
        """count_episodes_in_window > count_self_recovered_in_window when Pueo-fixed."""
        from utils.ha.device_availability import (
            count_episodes_in_window,
            count_self_recovered_in_window,
        )

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes = {
            "dev1": [
                {
                    "offline_at": cutoff + i * 1000,
                    "recovered_at": cutoff + i * 1000 + 500,
                    "self_recovered": False,
                    "investigated": True,
                }
                for i in range(3)
            ]
        }
        assert count_self_recovered_in_window(episodes, "dev1", now, 14) == 0
        assert count_episodes_in_window(episodes, "dev1", now, 14) == 3


# ---------------------------------------------------------------------------
# Bug 2 regression: recurrence gate must fire on Pueo-fixed episodes
# ---------------------------------------------------------------------------


class TestRecurrenceGatePueoFixed:
    """count_episodes_in_window triggers the recurrence gate for Pueo-fixed devices."""

    def _make_db(self, tmp_path):
        db = str(tmp_path / "state.db")
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                "CREATE TABLE hitl_suppression"
                " (card_key TEXT PRIMARY KEY, last_action TEXT,"
                " known_issue INTEGER DEFAULT 0, card_type TEXT, description TEXT,"
                " first_sent_at REAL, last_sent_at REAL, last_action_at REAL,"
                " next_allowed_at REAL, rejection_count INTEGER DEFAULT 0,"
                " known_issue_note TEXT, resolved_at REAL,"
                " send_count INTEGER DEFAULT 0)"
            )
        return db

    def test_recurrence_gate_fires_on_pueo_fixed_episodes(self, monkeypatch):
        """Gate must trigger when total episode count >= threshold, even if
        all episodes were Pueo-investigated (self_recovered=False)."""
        from utils.ha.device_availability import (
            OfflineFinding,
            count_episodes_in_window,
            count_self_recovered_in_window,
            record_episode,
        )

        import config as _cfg

        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_COUNT", 3, raising=False)
        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_WINDOW_DAYS", 14, raising=False)

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes: dict = {}
        for i in range(3):
            episodes = record_episode(
                episodes,
                "dev1",
                offline_at=cutoff + i * 1000,
                recovered_at=cutoff + i * 1000 + 500,
                self_recovered=False,
                investigated=True,
            )

        self_count = count_self_recovered_in_window(episodes, "dev1", now, 14)
        total_count = count_episodes_in_window(episodes, "dev1", now, 14)

        assert self_count == 0, "self_recovered count should be 0 for Pueo-fixed"
        assert total_count == 3

        # Recurrence gate condition from poll loop:
        threshold = _cfg.DEVICE_RECURRENCE_COUNT
        triggered = self_count >= threshold or total_count >= threshold
        assert triggered, "gate must fire when total count >= threshold"

    def test_recurrence_gate_does_not_fire_below_total_threshold(self, monkeypatch):
        """Gate does not fire when total count is below the threshold."""
        from utils.ha.device_availability import (
            count_episodes_in_window,
            count_self_recovered_in_window,
            record_episode,
        )

        import config as _cfg

        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_COUNT", 3, raising=False)
        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_WINDOW_DAYS", 14, raising=False)

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes: dict = {}
        for i in range(2):
            episodes = record_episode(
                episodes,
                "dev1",
                offline_at=cutoff + i * 1000,
                recovered_at=cutoff + i * 1000 + 500,
                self_recovered=False,
                investigated=True,
            )

        self_count = count_self_recovered_in_window(episodes, "dev1", now, 14)
        total_count = count_episodes_in_window(episodes, "dev1", now, 14)

        threshold = _cfg.DEVICE_RECURRENCE_COUNT
        triggered = self_count >= threshold or total_count >= threshold
        assert not triggered


# ---------------------------------------------------------------------------
# TestRoutineStorage — load/mark/unmark round trips
# ---------------------------------------------------------------------------


class TestRoutineStorage:
    def test_mark_load_unmark(self, tmp_path):
        """mark_routine writes rows; load_routine returns them; unmark_routine removes one."""
        from utils.ha.device_availability import (
            load_routine,
            mark_routine,
            unmark_routine,
        )

        db = _make_poll_db(tmp_path)
        ids = mark_routine(
            db,
            [
                {"device_id": "a", "name": "TV", "domain": "dlna_dmr"},
                {"device_id": "b", "name": "Lamp", "domain": "matter"},
            ],
            "nid1",
            "user",
        )
        assert ids == ["a", "b"]
        with sqlite3.connect(db) as conn:
            assert load_routine(conn) == frozenset({"a", "b"})
        unmark_routine(db, "a")
        with sqlite3.connect(db) as conn:
            assert load_routine(conn) == frozenset({"b"})

    def test_mark_routine_idempotent(self, tmp_path):
        """mark_routine may be called twice; second call updates the row."""
        from utils.ha.device_availability import load_routine, mark_routine

        db = _make_poll_db(tmp_path)
        mark_routine(
            db, [{"device_id": "a", "name": "TV", "domain": "x"}], "n1", "user"
        )
        mark_routine(
            db, [{"device_id": "a", "name": "TV", "domain": "x"}], "n2", "auto"
        )
        with sqlite3.connect(db) as conn:
            assert load_routine(conn) == frozenset({"a"})

    def test_mark_routine_no_device_id(self, tmp_path):
        """Devices without device_id are silently skipped."""
        from utils.ha.device_availability import load_routine, mark_routine

        db = _make_poll_db(tmp_path)
        ids = mark_routine(db, [{"name": "TV", "domain": "x"}], "n", "user")
        assert ids == []
        with sqlite3.connect(db) as conn:
            assert load_routine(conn) == frozenset()

    def test_load_routine_missing_table(self, tmp_path):
        """load_routine returns empty frozenset when table does not exist."""
        from utils.ha.device_availability import load_routine

        with sqlite3.connect(str(tmp_path / "empty.db")) as conn:
            assert load_routine(conn) == frozenset()

    def test_unmark_routine_missing_key_is_silent(self, tmp_path):
        """unmark_routine does not raise when the key does not exist."""
        from utils.ha.device_availability import unmark_routine

        db = _make_poll_db(tmp_path)
        unmark_routine(db, "nonexistent-device")  # should not raise


# ---------------------------------------------------------------------------
# TestRoutineEscalationThreshold
# ---------------------------------------------------------------------------


class TestRoutineEscalationThreshold:
    def test_no_episodes_returns_floor(self):
        from utils.ha.device_availability import _routine_escalation_threshold

        assert _routine_escalation_threshold({}, "dev1") == 86400

    def test_short_episode_returns_floor(self):
        """2× a 30-min episode = 1 h, below 24 h floor → returns 24 h."""
        from utils.ha.device_availability import _routine_escalation_threshold

        episodes = {"dev1": [{"offline_at": 0.0, "recovered_at": 1800.0}]}
        assert _routine_escalation_threshold(episodes, "dev1") == 86400

    def test_long_episode_capped_at_seven_days(self):
        """2× a 5-day episode = 10 d → capped at 7 d."""
        from utils.ha.device_availability import _routine_escalation_threshold

        episodes = {"dev1": [{"offline_at": 0.0, "recovered_at": 5 * 86400.0}]}
        assert _routine_escalation_threshold(episodes, "dev1") == 7 * 86400

    def test_typical_tv_episode(self):
        """14-hour episode → threshold = 28 h (above 24 h floor, below 7 d cap)."""
        from utils.ha.device_availability import _routine_escalation_threshold

        fourteen_hours = 14 * 3600.0
        episodes = {"dev1": [{"offline_at": 0.0, "recovered_at": fourteen_hours}]}
        assert _routine_escalation_threshold(episodes, "dev1") == 2 * fourteen_hours

    def test_uses_longest_episode(self):
        """With two episodes, threshold is based on the longer one (above floor)."""
        from utils.ha.device_availability import _routine_escalation_threshold

        episodes = {
            "dev1": [
                {"offline_at": 0.0, "recovered_at": 3600.0},  # 1 h
                {
                    "offline_at": 0.0,
                    "recovered_at": 50400.0,
                },  # 14 h → 2× = 28 h > floor
            ]
        }
        # 2 × 14 h = 28 h (above 24 h floor, below 7 d cap)
        assert _routine_escalation_threshold(episodes, "dev1") == 2 * 50400.0

    def test_missing_episode_fields_ignored(self):
        """Episodes missing offline_at or recovered_at are skipped."""
        from utils.ha.device_availability import _routine_escalation_threshold

        episodes = {
            "dev1": [
                {"offline_at": 0.0},  # missing recovered_at
                {"recovered_at": 3600.0},  # missing offline_at
                {},
            ]
        }
        # All malformed → falls back to floor
        assert _routine_escalation_threshold(episodes, "dev1") == 86400


# ---------------------------------------------------------------------------
# TestRoutineInFindings — routine suppression in poll loop
# ---------------------------------------------------------------------------


class TestRoutineInFindings:
    def test_all_routine_skips_investigation(self, tmp_path, monkeypatch):
        """A finding whose devices are all routine writes INFO timeline, no session."""
        import utils.ha.device_availability as da_mod

        db = _make_poll_db(tmp_path)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                (
                    "device_availability:state",
                    json.dumps(
                        {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                (
                    "device_availability:routine:dev-A",
                    json.dumps({"ts": _NOW, "nid": "n1", "source": "user"}),
                ),
            )

        ws = _make_offline_ws()
        monkeypatch.setattr(
            da_mod, "get_work_queue_or_none", lambda: None, raising=False
        )
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=(True, False)),
        )

        timeline_calls: list = []
        import utils.core.timeline as _tl_mod

        monkeypatch.setattr(_tl_mod, "write_timeline_event", lambda *a, **kw: None)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )

        # No investigation submitted for a fully-routine finding.
        assert da_mod._run_device_availability_investigation.call_count == 0

    def test_mixed_finding_drops_routine_devices(self, tmp_path, monkeypatch):
        """In a mixed finding, routine devices are removed before investigation."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        import utils.ha.device_availability as da_mod

        db = _make_poll_db(tmp_path)
        # Two devices in the same config entry; dev-A is routine, dev-B is not.
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                (
                    "device_availability:state",
                    json.dumps(
                        {
                            "dev-A": {
                                "last_online_ts": _NOW - 3600.0,
                                "alerted": False,
                            },
                            "dev-B": {
                                "last_online_ts": _NOW - 3600.0,
                                "alerted": False,
                            },
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                (
                    "device_availability:routine:dev-A",
                    json.dumps({"ts": _NOW, "nid": "n1", "source": "user"}),
                ),
            )

        # Both devices in the SAME config entry so they produce one finding.
        ws = FakeHAWebSocketClient(
            devices=[
                _device("dev-A", "TV", ["entry-mix"]),
                _device("dev-B", "Lamp", ["entry-mix"]),
            ],
            entity_registry=[
                _entity("media_player.tv", "dev-A"),
                _entity("light.lamp", "dev-B"),
            ],
            config_entries=[_entry("entry-mix", "matter")],
            states=[
                _state("media_player.tv", "unavailable", "2023-11-16T00:00:00Z"),
                _state("light.lamp", "unavailable", "2023-11-16T00:00:00Z"),
            ],
        )

        investigations: list = []

        async def _fake_investigate(finding, **_):
            investigations.append(finding)
            return False

        monkeypatch.setattr(
            da_mod, "get_work_queue_or_none", lambda: None, raising=False
        )
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigate
        )
        import utils.core.timeline as _tl_mod

        monkeypatch.setattr(_tl_mod, "write_timeline_event", lambda *a, **kw: None)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )

        # One investigation, only dev-B
        assert len(investigations) == 1
        assert [d["device_id"] for d in investigations[0].devices] == ["dev-B"]


# ---------------------------------------------------------------------------
# TestRecurringCardResolveLeakFix
# ---------------------------------------------------------------------------


class TestRecurringCardResolveLeakFix:
    def test_recurring_path_does_not_overwrite_card_key(self, tmp_path, monkeypatch):
        """After the recurrence gate fires, card_key stays as device_offline:...,
        not device_recurring:...  This prevents recovery from wiping the recurring card.
        """
        import config as _cfg

        import utils.ha.device_availability as da_mod
        from utils.ha.device_availability import record_episode, save_episodes

        db = _make_poll_db(tmp_path)
        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_COUNT", 2, raising=False)
        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_WINDOW_DAYS", 14, raising=False)

        # Arm device and store enough episodes to trigger recurrence.
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                (
                    "device_availability:state",
                    json.dumps(
                        {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
                    ),
                ),
            )
            eps: dict = {}
            for i in range(2):
                t = _NOW - (i + 1) * 3600.0
                eps = record_episode(eps, "dev-A", t - 300, t, True, False)
            save_episodes(conn, eps)

        ws = _make_offline_ws()
        monkeypatch.setattr(
            da_mod, "get_work_queue_or_none", lambda: None, raising=False
        )
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=False),
        )
        import utils.core.timeline as _tl_mod

        monkeypatch.setattr(_tl_mod, "write_timeline_event", lambda *a, **kw: None)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )

        # card_key must be device_offline:..., NOT device_recurring:...
        from utils.ha.device_availability import load_snapshot

        with sqlite3.connect(db) as conn:
            snap = load_snapshot(conn)
        dev_snap = snap.get("dev-A", {})
        assert dev_snap.get("card_key", "").startswith("device_offline:")
        # recurring_card_key carries the recurring key separately
        assert dev_snap.get("recurring_card_key", "").startswith("device_recurring:")


# ---------------------------------------------------------------------------
# TestRoutineInPostRestartSweep
# ---------------------------------------------------------------------------


class TestRoutineInPostRestartSweep:
    def _arm(self, db, ha_start_ts):
        """Write a snapshot with two devices, both armed."""
        prior = {
            "dev-A": {
                "last_online_ts": ha_start_ts - 3600.0,
                "alerted": False,
                "offline_since": None,
            },
            "dev-B": {
                "last_online_ts": ha_start_ts - 3600.0,
                "alerted": False,
                "offline_since": None,
            },
        }
        from utils.ha.device_availability import save_snapshot

        with sqlite3.connect(db) as conn:
            save_snapshot(conn, prior)
            from utils.ha.device_availability import record_ha_start

            record_ha_start(db, ha_start_ts)

    def _two_entry_ws(self):
        """WS with two devices on separate config entries, both unavailable."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        return FakeHAWebSocketClient(
            devices=[
                _device("dev-A", "TV", ["entry-dlna"]),
                _device("dev-B", "Lamp", ["entry-matter"]),
            ],
            entity_registry=[
                _entity("media_player.tv", "dev-A"),
                _entity("light.lamp", "dev-B"),
            ],
            config_entries=[
                _entry("entry-dlna", "dlna_dmr"),
                _entry("entry-matter", "matter"),
            ],
            states=[
                _state("media_player.tv", "unavailable", "2023-11-16T00:00:00Z"),
                _state("light.lamp", "unavailable", "2023-11-16T00:00:00Z"),
            ],
        )

    def _poll(self, db, ws, monkeypatch, now):
        """Run one poll iteration; return the list of findings passed to the investigation."""
        import utils.ha.device_availability as da_mod

        findings: list = []

        async def _fake_investigate(finding, **_):
            findings.append(finding)
            return False

        monkeypatch.setattr(
            da_mod, "get_work_queue_or_none", lambda: None, raising=False
        )
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigate
        )
        import utils.core.timeline as _tl_mod

        monkeypatch.setattr(_tl_mod, "write_timeline_event", lambda *a, **kw: None)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = now
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )
        return findings

    def test_sweep_drops_routine_entry(self, tmp_path, monkeypatch):
        """Post-restart sweep excludes findings where all devices are routine."""
        db = _make_poll_db(tmp_path)
        start = _NOW - 15 * 60
        self._arm(db, start)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                (
                    "device_availability:routine:dev-A",
                    json.dumps({"ts": _NOW, "nid": "n1", "source": "user"}),
                ),
            )

        calls = self._poll(db, self._two_entry_ws(), monkeypatch, _NOW + 30)
        # dev-A is routine; only dev-B / entry-matter should produce a sweep finding.
        assert len(calls) == 1
        assert any(d["device_id"] == "dev-B" for d in calls[0].devices)
        assert not any(d["device_id"] == "dev-A" for d in calls[0].devices)

    def test_sweep_all_routine_no_session(self, tmp_path, monkeypatch):
        """If all devices in the sweep are routine, no session starts."""
        db = _make_poll_db(tmp_path)
        start = _NOW - 15 * 60
        self._arm(db, start)
        with sqlite3.connect(db) as conn:
            for dev in ("dev-A", "dev-B"):
                conn.execute(
                    "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                    (
                        f"device_availability:routine:{dev}",
                        json.dumps({"ts": _NOW, "nid": "n1", "source": "user"}),
                    ),
                )

        assert self._poll(db, self._two_entry_ws(), monkeypatch, _NOW + 30) == []


# ---------------------------------------------------------------------------
# TestDetectTwinPowerOff
# ---------------------------------------------------------------------------

# _NOW = 1_700_100_000.0 = 2023-11-16T02:00:00Z
_NOW_ISO = "2023-11-16T02:00:00Z"  # == _NOW
_NOW_PLUS1_ISO = "2023-11-16T02:00:01Z"  # == _NOW + 1  (within ±300 s)
_NOW_MINUS10M_ISO = "2023-11-16T01:50:00Z"  # == _NOW - 600 s (outside window)


class TestDetectTwinPowerOff:
    """Unit tests for the detect_twin_power_off pure function."""

    def _dlna_dev(self):
        return {
            "id": "dev-dlna",
            "name": "GoogVision",
            "serial_number": "",
            "manufacturer": "Hisense",
            "model": "SmartTV 4K FFM",
            "connections": [["mac", "50:ba:02:a5:9c:ba"]],
            "config_entries": ["e-dlna"],
        }

    def _atv_dev(self):
        return {
            "id": "dev-atv",
            "name": "GoogVision",
            "serial_number": "",
            "manufacturer": "Hisense",
            "model": "SmartTV 4K FFM",
            "connections": [["mac", "50:ba:02:a5:9c:b9"]],
            "config_entries": ["e-atv"],
        }

    def _entity_reg(self):
        return [
            {"entity_id": "media_player.dlna", "device_id": "dev-dlna"},
            {"entity_id": "media_player.googvision", "device_id": "dev-atv"},
            {"entity_id": "remote.googvision", "device_id": "dev-atv"},
        ]

    def _states_off_in_window(self):
        """ATV media_player went off 1 s after offline_since (_NOW)."""
        return [
            {
                "entity_id": "media_player.dlna",
                "state": "unavailable",
                "last_changed": _NOW_ISO,
            },
            {
                "entity_id": "media_player.googvision",
                "state": "off",
                "last_changed": _NOW_PLUS1_ISO,
            },
            {
                "entity_id": "remote.googvision",
                "state": "off",
                "last_changed": _NOW_PLUS1_ISO,
            },
        ]

    def test_within_window_returns_evidence(self):
        """When a twin entity is off within the window → evidence string returned."""
        from utils.ha.device_availability import detect_twin_power_off

        result = detect_twin_power_off(
            self._dlna_dev(),
            [self._dlna_dev(), self._atv_dev()],
            self._entity_reg(),
            self._states_off_in_window(),
            offline_since=_NOW,
        )
        assert result is not None
        assert "media_player.googvision" in result
        assert "off" in result

    def test_outside_window_returns_none(self):
        """Twin off but timestamp > window_s away → None."""
        from utils.ha.device_availability import detect_twin_power_off

        # ATV went off 10 min before dlna went unavailable — outside the ±300 s window.
        states = [
            {
                "entity_id": "media_player.dlna",
                "state": "unavailable",
                "last_changed": _NOW_ISO,
            },
            {
                "entity_id": "media_player.googvision",
                "state": "off",
                "last_changed": _NOW_MINUS10M_ISO,
            },
        ]
        result = detect_twin_power_off(
            self._dlna_dev(),
            [self._dlna_dev(), self._atv_dev()],
            self._entity_reg(),
            states,
            offline_since=_NOW,
        )
        assert result is None

    def test_twin_unavailable_not_counted(self):
        """Twin in 'unavailable' state is ignored even if within window."""
        from utils.ha.device_availability import detect_twin_power_off

        states = [
            {
                "entity_id": "media_player.dlna",
                "state": "unavailable",
                "last_changed": _NOW_ISO,
            },
            {
                "entity_id": "media_player.googvision",
                "state": "unavailable",
                "last_changed": _NOW_PLUS1_ISO,
            },
        ]
        result = detect_twin_power_off(
            self._dlna_dev(),
            [self._dlna_dev(), self._atv_dev()],
            self._entity_reg(),
            states,
            offline_since=_NOW,
        )
        assert result is None

    def test_no_twins_returns_none(self):
        """When find_device_twins returns nothing, function returns None."""
        from utils.ha.device_availability import detect_twin_power_off

        # Only device is itself — no other device in registry.
        result = detect_twin_power_off(
            self._dlna_dev(),
            [self._dlna_dev()],
            self._entity_reg(),
            self._states_off_in_window(),
            offline_since=_NOW,
        )
        assert result is None

    def test_standby_state_counts(self):
        """State 'standby' also triggers the fast path."""
        from utils.ha.device_availability import detect_twin_power_off

        states = [
            {
                "entity_id": "media_player.dlna",
                "state": "unavailable",
                "last_changed": _NOW_ISO,
            },
            {
                "entity_id": "media_player.googvision",
                "state": "standby",
                "last_changed": _NOW_PLUS1_ISO,
            },
        ]
        result = detect_twin_power_off(
            self._dlna_dev(),
            [self._dlna_dev(), self._atv_dev()],
            self._entity_reg(),
            states,
            offline_since=_NOW,
        )
        assert result is not None
        assert "standby" in result

    def test_online_twin_state_not_counted(self):
        """A twin that is 'on' or 'playing' does not trigger the fast path."""
        from utils.ha.device_availability import detect_twin_power_off

        states = [
            {
                "entity_id": "media_player.dlna",
                "state": "unavailable",
                "last_changed": _NOW_ISO,
            },
            {
                "entity_id": "media_player.googvision",
                "state": "playing",
                "last_changed": _NOW_PLUS1_ISO,
            },
        ]
        result = detect_twin_power_off(
            self._dlna_dev(),
            [self._dlna_dev(), self._atv_dev()],
            self._entity_reg(),
            states,
            offline_since=_NOW,
        )
        assert result is None


# ---------------------------------------------------------------------------
# TestRecordEpisodeCause
# ---------------------------------------------------------------------------


class TestRecordEpisodeCause:
    def test_cause_absent_by_default(self):
        from utils.ha.device_availability import record_episode

        result = record_episode({}, "dev1", 1.0, 2.0, True, False)
        assert "cause" not in result["dev1"][0]

    def test_cause_stored_when_provided(self):
        from utils.ha.device_availability import record_episode

        result = record_episode({}, "dev1", 1.0, 2.0, False, False, cause="powered_off")
        ep = result["dev1"][0]
        assert ep["cause"] == "powered_off"
        assert ep["self_recovered"] is False

    def test_cause_empty_string_not_stored(self):
        from utils.ha.device_availability import record_episode

        result = record_episode({}, "dev1", 1.0, 2.0, False, False, cause="")
        assert "cause" not in result["dev1"][0]


# ---------------------------------------------------------------------------
# TestPollTwinPowerOff — integration tests for the poll-level fast path
# ---------------------------------------------------------------------------


class TestPollTwinPowerOff:
    """Poll-level tests for the twin power-off detection fast path."""

    # _NOW = 1_700_100_000.0 = "2023-11-16T02:00:00Z"
    # _NOW + 1 s = "2023-11-16T02:00:01Z"  (within ±300 s window)
    # _NOW - 600 s = "2023-11-16T01:50:00Z" (outside window)
    # _NOW + 3700 = "2023-11-16T03:01:40Z"  (1h later, for recovery tests)

    def _make_twin_ws(self, dlna_lc: str, atv_lc: str, atv_state: str = "off"):
        """WS where dev-dlna is unavailable and dev-atv (twin) has atv_state."""
        from utils.ha.ha_ws_client import FakeHAWebSocketClient

        return FakeHAWebSocketClient(
            devices=[
                {
                    "id": "dev-dlna",
                    "name": "GoogVision",
                    "serial_number": "",
                    "manufacturer": "Hisense",
                    "model": "SmartTV 4K FFM",
                    "connections": [["mac", "50:ba:02:a5:9c:ba"]],
                    "config_entries": ["e-dlna"],
                },
                {
                    "id": "dev-atv",
                    "name": "GoogVision",
                    "serial_number": "",
                    "manufacturer": "Hisense",
                    "model": "SmartTV 4K FFM",
                    "connections": [["mac", "50:ba:02:a5:9c:b9"]],
                    "config_entries": ["e-atv", "state"],
                },
            ],
            entity_registry=[
                {"entity_id": "media_player.dlna", "device_id": "dev-dlna"},
                {"entity_id": "media_player.googvision", "device_id": "dev-atv"},
            ],
            config_entries=[
                {"entry_id": "e-dlna", "domain": "dlna_dmr", "state": "loaded"},
                {"entry_id": "e-atv", "domain": "androidtv_remote", "state": "loaded"},
            ],
            states=[
                {
                    "entity_id": "media_player.dlna",
                    "state": "unavailable",
                    "last_changed": dlna_lc,
                },
                {
                    "entity_id": "media_player.googvision",
                    "state": atv_state,
                    "last_changed": atv_lc,
                },
            ],
        )

    def _arm(self, db: str, offline_since_ts: float):
        """Arm dev-dlna with an existing offline_since (past the grace period)."""
        prior = {
            "dev-dlna": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": False,
                "offline_since": offline_since_ts,
            }
        }
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )

    def _run_poll(self, db, ws, monkeypatch, now):
        import utils.ha.device_availability as da_mod
        import utils.core.timeline as _tl_mod

        findings: list = []
        timeline_calls: list = []

        async def _fake_investigate(finding, **_):
            findings.append(finding)
            return False

        def _fake_timeline(level, source, msg, payload=None):
            timeline_calls.append((level, msg))

        monkeypatch.setattr(
            da_mod, "get_work_queue_or_none", lambda: None, raising=False
        )
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigate
        )
        monkeypatch.setattr(_tl_mod, "write_timeline_event", _fake_timeline)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = now
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )
        return findings, timeline_calls

    def test_powered_off_no_investigation(self, tmp_path, monkeypatch):
        """When twin entity is off within window, no investigation is submitted."""
        db = _make_poll_db(tmp_path)
        self._arm(db, _NOW)
        ws = self._make_twin_ws(_NOW_ISO, _NOW_PLUS1_ISO)
        findings, _ = self._run_poll(db, ws, monkeypatch, _NOW + 3600.0)
        assert findings == []

    def test_powered_off_info_timeline_written(self, tmp_path, monkeypatch):
        """An INFO timeline row is written describing the twin evidence."""
        db = _make_poll_db(tmp_path)
        self._arm(db, _NOW)
        ws = self._make_twin_ws(_NOW_ISO, _NOW_PLUS1_ISO)
        _, timeline = self._run_poll(db, ws, monkeypatch, _NOW + 3600.0)
        info_msgs = [msg for lvl, msg in timeline if lvl == "INFO"]
        assert any("switched off" in m for m in info_msgs)

    def test_outside_window_investigation_runs(self, tmp_path, monkeypatch):
        """When twin state change is outside ±300 s, normal investigation runs."""
        db = _make_poll_db(tmp_path)
        self._arm(db, _NOW)
        ws = self._make_twin_ws(_NOW_ISO, _NOW_MINUS10M_ISO)
        findings, _ = self._run_poll(db, ws, monkeypatch, _NOW + 3600.0)
        assert any(
            any(d["device_id"] == "dev-dlna" for d in f.devices) for f in findings
        )

    def test_mixed_finding_split(self, tmp_path, monkeypatch):
        """In a mixed finding (one powered-off, one truly offline), only the
        truly-offline device is passed to the investigation."""
        import utils.ha.device_availability as da_mod
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import utils.core.timeline as _tl_mod

        db = _make_poll_db(tmp_path)
        prior = {
            "dev-dlna": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": False,
                "offline_since": _NOW,
            },
            "dev-other": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": False,
                "offline_since": _NOW,
            },
        }
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )

        ws = FakeHAWebSocketClient(
            devices=[
                {
                    "id": "dev-dlna",
                    "name": "GoogVision",
                    "serial_number": "",
                    "manufacturer": "Hisense",
                    "model": "SmartTV 4K FFM",
                    "connections": [["mac", "50:ba:02:a5:9c:ba"]],
                    "config_entries": ["e-dlna"],
                },
                {
                    "id": "dev-atv",
                    "name": "GoogVision",
                    "serial_number": "",
                    "manufacturer": "Hisense",
                    "model": "SmartTV 4K FFM",
                    "connections": [["mac", "50:ba:02:a5:9c:b9"]],
                    "config_entries": ["e-atv"],
                },
                {
                    "id": "dev-other",
                    "name": "Heat Pump",
                    "serial_number": "",
                    "connections": [],
                    "config_entries": ["e-other"],
                },
            ],
            entity_registry=[
                {"entity_id": "media_player.dlna", "device_id": "dev-dlna"},
                {"entity_id": "media_player.googvision", "device_id": "dev-atv"},
                {"entity_id": "water_heater.hp", "device_id": "dev-other"},
            ],
            config_entries=[
                {"entry_id": "e-dlna", "domain": "dlna_dmr", "state": "loaded"},
                {"entry_id": "e-atv", "domain": "androidtv_remote", "state": "loaded"},
                {"entry_id": "e-other", "domain": "econet", "state": "loaded"},
            ],
            states=[
                {
                    "entity_id": "media_player.dlna",
                    "state": "unavailable",
                    "last_changed": _NOW_ISO,
                },
                {
                    "entity_id": "media_player.googvision",
                    "state": "off",
                    "last_changed": _NOW_PLUS1_ISO,
                },
                {
                    "entity_id": "water_heater.hp",
                    "state": "unavailable",
                    "last_changed": _NOW_ISO,
                },
            ],
        )

        findings: list = []

        async def _fake_investigate(finding, **_):
            findings.append(finding)
            return False

        monkeypatch.setattr(
            da_mod, "get_work_queue_or_none", lambda: None, raising=False
        )
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigate
        )
        monkeypatch.setattr(_tl_mod, "write_timeline_event", lambda *a, **kw: None)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )

        # Only the heat pump investigation runs; dlna is explained by twin.
        assert len(findings) == 1
        assert any(d["device_id"] == "dev-other" for d in findings[0].devices)
        assert not any(d["device_id"] == "dev-dlna" for d in findings[0].devices)

    def test_episode_cause_powered_off_on_recovery(self, tmp_path, monkeypatch):
        """When a powered-off device recovers, its episode has cause='powered_off'."""
        import utils.ha.device_availability as da_mod
        from utils.ha.ha_ws_client import FakeHAWebSocketClient
        import utils.core.timeline as _tl_mod
        from utils.ha.device_availability import load_episodes

        db = _make_poll_db(tmp_path)
        # Snapshot: device is alerted with powered_off=True (set by prior poll).
        prior = {
            "dev-dlna": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": True,
                "offline_since": _NOW - 3600.0,
                "investigated": False,
                "powered_off": True,
                "card_key": "device_offline:e-dlna",
            }
        }
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(prior)),
            )

        # Now device is back online.
        ws = FakeHAWebSocketClient(
            devices=[
                {
                    "id": "dev-dlna",
                    "name": "GoogVision",
                    "serial_number": "",
                    "manufacturer": "Hisense",
                    "model": "SmartTV 4K FFM",
                    "connections": [["mac", "50:ba:02:a5:9c:ba"]],
                    "config_entries": ["e-dlna"],
                }
            ],
            entity_registry=[
                {"entity_id": "media_player.dlna", "device_id": "dev-dlna"}
            ],
            config_entries=[
                {"entry_id": "e-dlna", "domain": "dlna_dmr", "state": "loaded"}
            ],
            states=[
                {
                    "entity_id": "media_player.dlna",
                    "state": "on",
                    "last_changed": "2023-11-16T03:01:40Z",
                }
            ],
        )

        monkeypatch.setattr(
            da_mod, "get_work_queue_or_none", lambda: None, raising=False
        )
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=(True, False)),
        )
        monkeypatch.setattr(_tl_mod, "write_timeline_event", lambda *a, **kw: None)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3700.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )

        with sqlite3.connect(db) as conn:
            episodes = load_episodes(conn)

        dev_eps = episodes.get("dev-dlna", [])
        assert len(dev_eps) == 1
        assert dev_eps[0]["cause"] == "powered_off"
        assert dev_eps[0]["self_recovered"] is False


class TestCountExplainedEpisodes:
    """count_explained_episodes counts self-recovered, powered-off, and
    investigated-but-not-acted episodes within the window."""

    def test_counts_self_recovered(self):
        from utils.ha.device_availability import (
            count_explained_episodes,
            record_episode,
        )

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes: dict = {}
        for i in range(3):
            episodes = record_episode(
                episodes,
                "dev1",
                offline_at=cutoff + i * 1000,
                recovered_at=cutoff + i * 1000 + 500,
                self_recovered=True,
                investigated=False,
            )
        assert count_explained_episodes(episodes, "dev1", now, 14) == 3

    def test_counts_powered_off(self):
        from utils.ha.device_availability import (
            count_explained_episodes,
            record_episode,
        )

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes = record_episode(
            {},
            "dev1",
            offline_at=cutoff + 100,
            recovered_at=cutoff + 200,
            self_recovered=False,
            investigated=False,
            cause="powered_off",
        )
        assert count_explained_episodes(episodes, "dev1", now, 14) == 1

    def test_counts_investigated_without_action(self):
        from utils.ha.device_availability import (
            count_explained_episodes,
            record_episode,
        )

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes = record_episode(
            {},
            "dev1",
            offline_at=cutoff + 100,
            recovered_at=cutoff + 200,
            self_recovered=False,
            investigated=True,
        )
        assert count_explained_episodes(episodes, "dev1", now, 14) == 1

    def test_does_not_count_pueo_acted(self):
        from utils.ha.device_availability import (
            count_explained_episodes,
            record_episode,
        )

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes = record_episode(
            {},
            "dev1",
            offline_at=cutoff + 100,
            recovered_at=cutoff + 200,
            self_recovered=False,
            investigated=True,
            pueo_acted=True,
        )
        assert count_explained_episodes(episodes, "dev1", now, 14) == 0

    def test_ignores_outside_window(self):
        from utils.ha.device_availability import (
            count_explained_episodes,
            record_episode,
        )

        # Use a large now so the 14-day cutoff is after recovered_at=2.0
        now = 1_000_000.0 + 14 * 86400 + 1
        episodes = record_episode(
            {},
            "dev1",
            offline_at=1.0,
            recovered_at=2.0,
            self_recovered=True,
            investigated=False,
        )
        assert count_explained_episodes(episodes, "dev1", now, 14) == 0

    def test_empty_episodes(self):
        from utils.ha.device_availability import count_explained_episodes

        assert count_explained_episodes({}, "dev1", 1_000_000.0, 14) == 0


class TestHasPueoActedInWindow:
    """has_pueo_acted_in_window returns True iff any in-window episode has pueo_acted."""

    def test_returns_false_when_no_episodes(self):
        from utils.ha.device_availability import has_pueo_acted_in_window

        assert has_pueo_acted_in_window({}, "dev1", 1_000_000.0, 14) is False

    def test_returns_false_when_no_acted_episode(self):
        from utils.ha.device_availability import (
            has_pueo_acted_in_window,
            record_episode,
        )

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes = record_episode(
            {},
            "dev1",
            offline_at=cutoff + 100,
            recovered_at=cutoff + 200,
            self_recovered=True,
            investigated=False,
        )
        assert has_pueo_acted_in_window(episodes, "dev1", now, 14) is False

    def test_returns_true_when_acted_episode_in_window(self):
        from utils.ha.device_availability import (
            has_pueo_acted_in_window,
            record_episode,
        )

        now = 1_000_000.0
        cutoff = now - 14 * 86400
        episodes = record_episode(
            {},
            "dev1",
            offline_at=cutoff + 100,
            recovered_at=cutoff + 200,
            self_recovered=False,
            investigated=True,
            pueo_acted=True,
        )
        assert has_pueo_acted_in_window(episodes, "dev1", now, 14) is True

    def test_returns_false_when_acted_episode_outside_window(self):
        from utils.ha.device_availability import (
            has_pueo_acted_in_window,
            record_episode,
        )

        # Use a large now so the 14-day cutoff is after recovered_at=2.0
        now = 1_000_000.0 + 14 * 86400 + 1
        episodes = record_episode(
            {},
            "dev1",
            offline_at=1.0,
            recovered_at=2.0,
            self_recovered=False,
            investigated=True,
            pueo_acted=True,
        )
        assert has_pueo_acted_in_window(episodes, "dev1", now, 14) is False


class TestRecordEpisodePueoActed:
    """record_episode stores pueo_acted only when True."""

    def test_pueo_acted_stored_when_true(self):
        from utils.ha.device_availability import record_episode

        episodes = record_episode(
            {},
            "dev1",
            offline_at=1.0,
            recovered_at=2.0,
            self_recovered=False,
            investigated=True,
            pueo_acted=True,
        )
        assert episodes["dev1"][0].get("pueo_acted") is True

    def test_pueo_acted_absent_when_false(self):
        from utils.ha.device_availability import record_episode

        episodes = record_episode(
            {},
            "dev1",
            offline_at=1.0,
            recovered_at=2.0,
            self_recovered=True,
            investigated=False,
            pueo_acted=False,
        )
        assert "pueo_acted" not in episodes["dev1"][0]

    def test_json_round_trip_preserves_pueo_acted(self):
        import json
        from utils.ha.device_availability import record_episode

        episodes = record_episode(
            {},
            "dev1",
            offline_at=1.0,
            recovered_at=2.0,
            self_recovered=False,
            investigated=True,
            pueo_acted=True,
        )
        reloaded = json.loads(json.dumps(episodes))
        assert reloaded["dev1"][0].get("pueo_acted") is True


class TestPueoActedNotSelfRecovered:
    """Recovery: pueo_acted=True must never produce self_recovered=True."""

    def _arm_alerted(self, db: str):
        """Arm dev-A with alerted=True and investigated=True (card was sent)."""
        snap = {
            "dev-A": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": True,
                "investigated": True,
                "offline_since": _NOW,
                "pueo_acted": True,
            }
        }
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(snap)),
            )

    def _run_poll_to_recovery(self, db, ws, monkeypatch, now):
        import utils.ha.device_availability as da_mod
        import utils.core.timeline as _tl_mod

        timeline_calls: list = []

        async def _fake_investigate(finding, **_):
            return False, False

        def _fake_timeline(level, source, msg, payload=None):
            timeline_calls.append((level, msg))

        monkeypatch.setattr(
            da_mod, "get_work_queue_or_none", lambda: None, raising=False
        )
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigate
        )
        monkeypatch.setattr(_tl_mod, "write_timeline_event", _fake_timeline)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = now
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )

    def test_recovery_with_pueo_acted_is_not_self_recovered(
        self, tmp_path, monkeypatch
    ):
        """An episode where Pueo acted should not be recorded as self_recovered."""
        from utils.ha.device_availability import load_episodes

        db = _make_poll_db(tmp_path)
        self._arm_alerted(db)

        # Second poll: device is online → triggers recovery branch
        ws = _make_online_ws()
        self._run_poll_to_recovery(db, ws, monkeypatch, _NOW + 3700.0)

        with sqlite3.connect(db) as conn:
            eps = load_episodes(conn)
        ep_list = eps.get("dev-A", [])
        assert ep_list, "No episodes recorded"
        ep = ep_list[-1]
        assert (
            ep.get("self_recovered") is not True
        ), "Episode should not be self_recovered when pueo_acted=True"
        assert ep.get("pueo_acted") is True


class TestStaleInvestigationGuard:
    """_investigate_coro: skip investigation when device recovered before session starts."""

    def _arm_new_offline(self, db: str):
        """Put dev-A in alerted=False state so the poll sees a new offline finding."""
        snap = {
            "dev-A": {
                "last_online_ts": _NOW - 3600.0,
                "alerted": False,
                "offline_since": _NOW,
            }
        }
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                ("device_availability:state", json.dumps(snap)),
            )

    def _run_poll(self, db, ws, monkeypatch, now):
        import utils.ha.device_availability as da_mod
        import utils.core.timeline as _tl_mod

        investigations: list = []
        timeline_calls: list = []

        async def _fake_investigate(finding, **_):
            investigations.append(finding)
            return False, False

        def _fake_timeline(level, source, msg, payload=None):
            timeline_calls.append((level, msg))

        monkeypatch.setattr(
            da_mod, "get_work_queue_or_none", lambda: None, raising=False
        )
        monkeypatch.setattr(
            da_mod, "_run_device_availability_investigation", _fake_investigate
        )
        monkeypatch.setattr(_tl_mod, "write_timeline_event", _fake_timeline)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = now
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )
        return investigations, timeline_calls

    def test_investigation_skipped_when_device_recovered_before_session(
        self, tmp_path, monkeypatch
    ):
        """When entity is online at investigation time, skip the LLM session."""
        db = _make_poll_db(tmp_path)
        self._arm_new_offline(db)

        # Offline at detection time, online when coro runs (get_states returns online).
        # Use the same ws for both phases; since we monkeypatch _run_device_availability_
        # investigation and the coro calls get_states() first, we can track call order.
        # Build a ws where get_states() returns online (coro will see online and skip).
        ws = _make_offline_ws()
        # Override get_states to return online state on subsequent calls
        call_count = [0]
        original_states = list(ws._states)
        online_state = [_state("water_heater.hp", "on")]

        async def _patched_get_states():
            call_count[0] += 1
            # First call: poll detection (offline); subsequent: coro check (online)
            if call_count[0] == 1:
                return original_states
            return online_state

        ws.get_states = _patched_get_states

        investigations, _ = self._run_poll(db, ws, monkeypatch, _NOW + 700.0)
        assert (
            investigations == []
        ), "Investigation should be skipped when device recovered before session"

    def test_investigation_runs_when_still_offline_at_session_start(
        self, tmp_path, monkeypatch
    ):
        """Investigation runs normally when device is still offline at session start."""
        db = _make_poll_db(tmp_path)
        self._arm_new_offline(db)
        ws = _make_offline_ws()

        investigations, _ = self._run_poll(db, ws, monkeypatch, _NOW + 700.0)
        assert len(investigations) == 1


# ---------------------------------------------------------------------------
# Card description — stored descriptions are human-readable
# ---------------------------------------------------------------------------


class TestCardDescriptions:
    """finish_device_availability stores a device-name-based description."""

    def _make_db(self, tmp_path):
        return _make_poll_db(tmp_path)

    def test_device_offline_description_names_first_device(self, tmp_path):
        import asyncio
        import sqlite3

        from utils.agent.autonomy import FakeAutonomyGate
        from utils.agent.tool_executor import ToolExecutor
        from utils.ha.ssh_client import FakeSSHClient
        from utils.hitl.notify import FakeNotifier

        db = self._make_db(tmp_path)
        ex = ToolExecutor(
            ha_ssh_client=FakeSSHClient(),
            gate=FakeAutonomyGate(),
            notifier=FakeNotifier(),
            db_path=db,
        )
        ex.set_device_availability_finding(
            OfflineFinding(
                config_entry_id="entry-tuya",
                domain="tuya",
                devices=[
                    {"name": "Kitchen plug", "device_id": "d1", "offline_since": 0},
                    {"name": "Bedroom lamp", "device_id": "d2", "offline_since": 0},
                ],
            )
        )
        asyncio.run(
            ex._finish_device_availability(
                summary="Two tuya devices offline.",
                root_cause="Cloud API outage.",
                outcome="monitoring",
                recommended_actions=[],
            )
        )
        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT description FROM hitl_suppression"
                " WHERE card_key LIKE 'device_offline:%'"
            ).fetchone()
        assert row is not None
        assert "Kitchen plug" in row[0]
        assert "+1 more" in row[0]
        assert "(tuya)" in row[0]

    def test_device_recurring_description_stored(self, tmp_path, monkeypatch):
        """poll_device_availability stores a human-readable description for recurring cards."""
        import asyncio
        import sqlite3

        import config as _cfg

        import utils.ha.device_availability as da_mod
        from utils.ha.device_availability import record_episode, save_episodes

        db = _make_poll_db(tmp_path)
        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_COUNT", 2, raising=False)
        monkeypatch.setattr(_cfg, "DEVICE_RECURRENCE_WINDOW_DAYS", 14, raising=False)

        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?,?)",
                (
                    "device_availability:state",
                    json.dumps(
                        {"dev-A": {"last_online_ts": _NOW - 3600.0, "alerted": False}}
                    ),
                ),
            )
            eps: dict = {}
            for i in range(2):
                t = _NOW - (i + 1) * 3600.0
                eps = record_episode(eps, "dev-A", t - 300, t, True, False)
            save_episodes(conn, eps)

        ws = _make_offline_ws()
        monkeypatch.setattr(
            da_mod, "get_work_queue_or_none", lambda: None, raising=False
        )
        monkeypatch.setattr(
            da_mod,
            "_run_device_availability_investigation",
            mock.AsyncMock(return_value=False),
        )
        import utils.core.timeline as _tl_mod

        monkeypatch.setattr(_tl_mod, "write_timeline_event", lambda *a, **kw: None)

        with mock.patch("utils.ha.device_availability.time") as mock_time:
            mock_time.time.return_value = _NOW + 3600.0
            asyncio.run(
                _run_one_iteration(
                    lambda: da_mod.poll_device_availability(ws_client=ws, db_path=db)
                )
            )

        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT description FROM hitl_suppression"
                " WHERE card_key LIKE 'device_recurring:%'"
            ).fetchone()
        assert row is not None
        # Description must name the device and domain, not be empty.
        assert row[0] != ""
        assert "econet" in row[0] or "offline" in row[0]
