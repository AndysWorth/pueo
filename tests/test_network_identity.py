"""Tests for utils/ha/network_identity.py — pure mapping logic."""

import asyncio
import json
import sqlite3

import pytest


# ---------------------------------------------------------------------------
# candidates_for_device
# ---------------------------------------------------------------------------


class TestCandidatesForDevice:
    """candidates_for_device returns (kind, value) tuples in reliability order."""

    def test_empty_device_returns_empty(self):
        from utils.ha.network_identity import candidates_for_device

        assert candidates_for_device({}, {}, {}) == []

    def test_mac_connection(self):
        from utils.ha.network_identity import candidates_for_device

        dev = {
            "id": "d1",
            "connections": [["mac", "AA:BB:CC:DD:EE:FF"]],
            "config_entries": [],
        }
        result = candidates_for_device(dev, {}, {})
        assert result == [("mac", "aa:bb:cc:dd:ee:ff")]

    def test_multiple_macs_all_returned(self):
        from utils.ha.network_identity import candidates_for_device

        dev = {
            "id": "d1",
            "connections": [
                ["mac", "AA:BB:CC:DD:EE:FF"],
                ["mac", "11:22:33:44:55:66"],
            ],
            "config_entries": [],
        }
        result = candidates_for_device(dev, {}, {})
        assert result == [
            ("mac", "aa:bb:cc:dd:ee:ff"),
            ("mac", "11:22:33:44:55:66"),
        ]

    def test_ip_connection(self):
        from utils.ha.network_identity import candidates_for_device

        dev = {"id": "d1", "connections": [["ip", "10.0.0.5"]], "config_entries": []}
        result = candidates_for_device(dev, {}, {})
        assert result == [("ip", "10.0.0.5")]

    def test_port_stripped_from_ip(self):
        from utils.ha.network_identity import candidates_for_device

        dev = {
            "id": "d1",
            "connections": [["ip", "10.0.0.5:8123"]],
            "config_entries": [],
        }
        result = candidates_for_device(dev, {}, {})
        assert result == [("ip", "10.0.0.5")]

    def test_config_entry_host(self):
        from utils.ha.network_identity import candidates_for_device

        dev = {"id": "d1", "connections": [], "config_entries": ["entry-1"]}
        host_by_entry = {"entry-1": "192.168.1.100"}
        result = candidates_for_device(dev, host_by_entry, {})
        assert result == [("config_entry", "192.168.1.100")]

    def test_config_entry_host_port_stripped(self):
        from utils.ha.network_identity import candidates_for_device

        dev = {"id": "d1", "connections": [], "config_entries": ["entry-1"]}
        host_by_entry = {"entry-1": "192.168.1.100:1234"}
        result = candidates_for_device(dev, host_by_entry, {})
        assert result == [("config_entry", "192.168.1.100")]

    def test_manual_link_first(self):
        from utils.ha.network_identity import candidates_for_device

        dev = {
            "id": "d1",
            "connections": [["mac", "AA:BB:CC:DD:EE:FF"]],
            "config_entries": [],
        }
        manual_links = {"d1": "11:22:33:44:55:66"}
        result = candidates_for_device(dev, {}, manual_links)
        assert result[0] == ("manual", "11:22:33:44:55:66")
        assert result[1] == ("mac", "aa:bb:cc:dd:ee:ff")

    def test_mac_before_ip_before_config_entry(self):
        from utils.ha.network_identity import candidates_for_device

        dev = {
            "id": "d1",
            "connections": [["ip", "10.0.0.5"], ["mac", "AA:BB:CC:DD:EE:FF"]],
            "config_entries": ["e1"],
        }
        host_by_entry = {"e1": "10.0.0.99"}
        result = candidates_for_device(dev, host_by_entry, {})
        kinds = [k for k, _ in result]
        # MAC and IP appear first (from connections, in order), then config_entry
        assert "config_entry" in kinds
        assert kinds.index("ip") < kinds.index("config_entry")

    def test_apple_tv_ip_fallback(self):
        """Apple TV registry MAC differs from NetAlertX; config-entry address matches."""
        from utils.ha.network_identity import candidates_for_device

        dev = {
            "id": "atv-1",
            "connections": [["mac", "AA:BB:CC:DD:EE:01"]],
            "config_entries": ["atv-entry"],
        }
        host_by_entry = {"atv-entry": "10.0.0.42"}
        result = candidates_for_device(dev, host_by_entry, {})
        assert ("mac", "aa:bb:cc:dd:ee:01") in result
        assert ("config_entry", "10.0.0.42") in result


# ---------------------------------------------------------------------------
# match_netalertx
# ---------------------------------------------------------------------------


class TestMatchNetalertx:
    def _nax(self, mac="AA:BB:CC:DD:EE:FF", ip="10.0.0.50", present=1):
        return {
            "devMac": mac,
            "devLastIP": ip,
            "devPresentLastScan": present,
            "devLastSeen": "2026-10-01 10:00:00",
        }

    def test_empty_candidates_returns_unmapped(self):
        from utils.ha.network_identity import match_netalertx

        nax, method = match_netalertx([], [self._nax()])
        assert nax is None
        assert method == "unmapped"

    def test_mac_match(self):
        from utils.ha.network_identity import match_netalertx

        candidates = [("mac", "aa:bb:cc:dd:ee:ff")]
        nax, method = match_netalertx(candidates, [self._nax()])
        assert nax is not None
        assert method == "mac"

    def test_ip_match_when_no_mac(self):
        from utils.ha.network_identity import match_netalertx

        candidates = [("ip", "10.0.0.50")]
        nax, method = match_netalertx(candidates, [self._nax()])
        assert nax is not None
        assert method == "ip"

    def test_config_entry_match(self):
        from utils.ha.network_identity import match_netalertx

        candidates = [("config_entry", "10.0.0.50")]
        nax, method = match_netalertx(candidates, [self._nax()])
        assert nax is not None
        assert method == "config_entry"

    def test_manual_match(self):
        from utils.ha.network_identity import match_netalertx

        candidates = [("manual", "aa:bb:cc:dd:ee:ff")]
        nax, method = match_netalertx(candidates, [self._nax()])
        assert nax is not None
        assert method == "manual"

    def test_no_match_returns_not_in_netalertx(self):
        from utils.ha.network_identity import match_netalertx

        candidates = [("mac", "11:22:33:44:55:66")]
        nax, method = match_netalertx(candidates, [self._nax()])
        assert nax is None
        assert method == "not_in_netalertx"

    def test_mac_preferred_over_ip(self):
        """MAC candidate matched; IP candidate not reached."""
        from utils.ha.network_identity import match_netalertx

        nax_devices = [self._nax(mac="AA:BB:CC:DD:EE:FF", ip="10.0.0.50")]
        candidates = [("mac", "aa:bb:cc:dd:ee:ff"), ("ip", "10.0.0.50")]
        nax, method = match_netalertx(candidates, nax_devices)
        assert method == "mac"

    def test_apple_tv_ip_fallback_match(self):
        """Registry MAC doesn't match but config-entry IP does (Apple TV case)."""
        from utils.ha.network_identity import match_netalertx

        nax_devices = [self._nax(mac="00:11:22:33:44:55", ip="10.0.0.42")]
        # Registry MAC differs; config-entry IP matches
        candidates = [("mac", "aa:bb:cc:dd:ee:01"), ("config_entry", "10.0.0.42")]
        nax, method = match_netalertx(candidates, nax_devices)
        assert nax is not None
        assert method == "config_entry"

    def test_empty_nax_returns_not_in_netalertx(self):
        from utils.ha.network_identity import match_netalertx

        candidates = [("mac", "aa:bb:cc:dd:ee:ff")]
        nax, method = match_netalertx(candidates, [])
        assert nax is None
        assert method == "not_in_netalertx"


# ---------------------------------------------------------------------------
# load_config_entry_hosts
# ---------------------------------------------------------------------------


class TestLoadConfigEntryHosts:
    def _storage_json(self, entries):
        return json.dumps({"version": 1, "data": {"entries": entries}})

    def test_extracts_host(self):
        from utils.ha.network_identity import load_config_entry_hosts

        class _SSH:
            async def read_file(self, path):
                return self._storage_json(
                    [{"entry_id": "e1", "data": {"host": "10.0.0.5"}, "domain": "x"}]
                )

            _storage_json = staticmethod(
                lambda entries: json.dumps({"version": 1, "data": {"entries": entries}})
            )

        result = asyncio.run(load_config_entry_hosts(_SSH()))
        assert result == {"e1": "10.0.0.5"}

    def test_extracts_address(self):
        from utils.ha.network_identity import load_config_entry_hosts

        class _SSH:
            async def read_file(self, path):
                return json.dumps(
                    {
                        "data": {
                            "entries": [
                                {"entry_id": "e2", "data": {"address": "192.168.1.1"}}
                            ]
                        }
                    }
                )

        result = asyncio.run(load_config_entry_hosts(_SSH()))
        assert result == {"e2": "192.168.1.1"}

    def test_extracts_ip_address(self):
        from utils.ha.network_identity import load_config_entry_hosts

        class _SSH:
            async def read_file(self, path):
                return json.dumps(
                    {
                        "data": {
                            "entries": [
                                {
                                    "entry_id": "e3",
                                    "data": {"ip_address": "172.16.0.1"},
                                }
                            ]
                        }
                    }
                )

        result = asyncio.run(load_config_entry_hosts(_SSH()))
        assert result == {"e3": "172.16.0.1"}

    def test_ignores_entries_without_host(self):
        from utils.ha.network_identity import load_config_entry_hosts

        class _SSH:
            async def read_file(self, path):
                return json.dumps(
                    {
                        "data": {
                            "entries": [
                                {"entry_id": "e1", "data": {"token": "abc"}},
                                {"entry_id": "e2", "data": {"host": "10.0.0.5"}},
                            ]
                        }
                    }
                )

        result = asyncio.run(load_config_entry_hosts(_SSH()))
        assert "e1" not in result
        assert result["e2"] == "10.0.0.5"

    def test_returns_empty_on_ssh_error(self):
        from utils.ha.network_identity import load_config_entry_hosts

        class _SSH:
            async def read_file(self, path):
                raise OSError("not found")

        result = asyncio.run(load_config_entry_hosts(_SSH()))
        assert result == {}

    def test_returns_empty_on_parse_error(self):
        from utils.ha.network_identity import load_config_entry_hosts

        class _SSH:
            async def read_file(self, path):
                return "not json {"

        result = asyncio.run(load_config_entry_hosts(_SSH()))
        assert result == {}

    def test_only_reads_config_entries_path(self):
        from utils.ha.network_identity import load_config_entry_hosts

        paths_read: list = []

        class _SSH:
            async def read_file(self, path):
                paths_read.append(path)
                return json.dumps({"data": {"entries": []}})

        asyncio.run(load_config_entry_hosts(_SSH()))
        assert paths_read == ["/config/.storage/core.config_entries"]


# ---------------------------------------------------------------------------
# load_manual_links
# ---------------------------------------------------------------------------


class TestLoadManualLinks:
    def _make_db(self, tmp_path, rows):
        db = str(tmp_path / "state.db")
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE user_prefs (key TEXT PRIMARY KEY, value TEXT)")
            conn.executemany(
                "INSERT INTO user_prefs VALUES (?, ?)",
                rows,
            )
        return db

    def test_reads_link_rows(self, tmp_path):
        from utils.ha.network_identity import load_manual_links

        db = self._make_db(
            tmp_path,
            [("netalertx:link:dev-1", "AA:BB:CC:DD:EE:FF")],
        )
        result = load_manual_links(db)
        assert result == {"dev-1": "aa:bb:cc:dd:ee:ff"}

    def test_lowercases_mac(self, tmp_path):
        from utils.ha.network_identity import load_manual_links

        db = self._make_db(
            tmp_path,
            [("netalertx:link:dev-X", "AA:BB:CC:DD:EE:FF")],
        )
        result = load_manual_links(db)
        assert result["dev-X"] == "aa:bb:cc:dd:ee:ff"

    def test_ignores_non_link_rows(self, tmp_path):
        from utils.ha.network_identity import load_manual_links

        db = self._make_db(
            tmp_path,
            [
                ("netalertx:link:dev-1", "AA:BB:CC:DD:EE:FF"),
                ("other:key", "value"),
            ],
        )
        result = load_manual_links(db)
        assert "other:key" not in result
        assert len(result) == 1

    def test_returns_empty_on_missing_db(self, tmp_path):
        from utils.ha.network_identity import load_manual_links

        result = load_manual_links(str(tmp_path / "nonexistent.db"))
        assert result == {}

    def test_returns_empty_when_no_table(self, tmp_path):
        from utils.ha.network_identity import load_manual_links

        db = str(tmp_path / "empty.db")
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE other (k TEXT)")
        result = load_manual_links(db)
        assert result == {}


# ---------------------------------------------------------------------------
# build_presence_context — new mapping paths
# ---------------------------------------------------------------------------


class TestBuildPresenceContextNewPaths:
    """Tests for the IP-match and unknown-mapping paths in build_presence_context."""

    def _devices(self):
        return [{"name": "Apple TV", "device_id": "dev-atv", "offline_since": 0.0}]

    def test_ip_match_via_config_entry(self):
        """Apple TV: registry MAC differs, but config-entry IP matches NAX."""
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _FakeNAX:
            has_token = True

            async def get_devices(self):
                return [
                    {
                        "devMac": "00:11:22:33:44:55",
                        "devLastIP": "10.0.0.42",
                        "devPresentLastScan": 1,
                        "devLastSeen": "2026-10-01 10:00:00",
                    }
                ]

        class _FakeWS:
            async def get_device_registry(self):
                return [
                    {
                        "id": "dev-atv",
                        # Registry MAC is different from NAX's MAC
                        "connections": [["mac", "aa:bb:cc:dd:ee:01"]],
                        "config_entries": ["atv-entry"],
                    }
                ]

        class _FakeSSH:
            async def read_file(self, path):
                return json.dumps(
                    {
                        "data": {
                            "entries": [
                                {
                                    "entry_id": "atv-entry",
                                    "data": {"host": "10.0.0.42"},
                                }
                            ]
                        }
                    }
                )

        result, unmapped = asyncio.run(
            build_presence_context(
                self._devices(), _FakeNAX(), _FakeWS(), ssh_client=_FakeSSH()
            )
        )
        assert "present on LAN" in result
        assert "Apple TV" in result
        assert "matched by config_entry" in result
        assert unmapped == []

    def test_unmapped_reports_unknown_not_absent(self):
        """Matter/Tuya with no MAC, no IP → 'unknown', never 'absent'."""
        import asyncio
        from utils.ha.device_availability_investigation import build_presence_context

        class _FakeNAX:
            has_token = True

            async def get_devices(self):
                return [{"devMac": "FF:EE:DD:CC:BB:AA", "devLastIP": "10.0.0.1"}]

        class _FakeWS:
            async def get_device_registry(self):
                # Device has no connections and no config entries
                return [{"id": "dev-atv", "connections": [], "config_entries": []}]

        result, unmapped = asyncio.run(
            build_presence_context(self._devices(), _FakeNAX(), _FakeWS())
        )
        assert "unknown" in result
        assert "absent" not in result
        assert "dev-atv" in unmapped


# ---------------------------------------------------------------------------
# _macs_adjacent helper
# ---------------------------------------------------------------------------


class TestMacsAdjacent:
    """_macs_adjacent returns True iff same OUI and host bytes differ by 1 or 2."""

    def test_differ_by_one(self):
        from utils.ha.network_identity import _macs_adjacent

        assert _macs_adjacent("50ba02a59cba", "50ba02a59cb9") is True

    def test_differ_by_two(self):
        from utils.ha.network_identity import _macs_adjacent

        assert _macs_adjacent("50ba02a59cba", "50ba02a59cb8") is True

    def test_differ_by_three(self):
        from utils.ha.network_identity import _macs_adjacent

        assert _macs_adjacent("50ba02a59cba", "50ba02a59cb7") is False

    def test_identical(self):
        from utils.ha.network_identity import _macs_adjacent

        assert _macs_adjacent("50ba02a59cba", "50ba02a59cba") is False

    def test_different_oui(self):
        from utils.ha.network_identity import _macs_adjacent

        # Same host bytes, different OUI → False
        assert _macs_adjacent("50ba02a59cba", "50ba03a59cba") is False

    def test_invalid_length(self):
        from utils.ha.network_identity import _macs_adjacent

        assert _macs_adjacent("aabbcc", "aabbccdd") is False


# ---------------------------------------------------------------------------
# find_device_twins
# ---------------------------------------------------------------------------


class TestFindDeviceTwins:
    """find_device_twins matches on serial_number and MAC↔serial cross-match."""

    def _reg_entry(
        self,
        device_id: str,
        name: str,
        serial: str = "",
        connections: list | None = None,
        entries: list | None = None,
    ) -> dict:
        return {
            "id": device_id,
            "name": name,
            "serial_number": serial,
            "connections": connections or [],
            "config_entries": entries or [],
        }

    def _entries(self, entry_id: str, domain: str) -> list[dict]:
        return [{"entry_id": entry_id, "domain": domain}]

    def test_serial_match(self):
        from utils.ha.network_identity import find_device_twins

        source = self._reg_entry(
            "dev-lifx", "Candle 1", serial="D073D584E405", entries=["entry-lifx"]
        )
        other = self._reg_entry(
            "dev-matter", "Candle 1", serial="d073d584e405", entries=["entry-matter"]
        )
        twins = find_device_twins(source, [source, other])
        assert len(twins) == 1
        assert twins[0].device_id == "dev-matter"

    def test_mac_to_serial_cross_match(self):
        """LIFX MAC d0:73:d5:84:e4:05 matches Matter serial D073D584E405."""
        from utils.ha.network_identity import find_device_twins

        source = self._reg_entry(
            "dev-lifx",
            "Candle 1",
            connections=[["mac", "d0:73:d5:84:e4:05"]],
            entries=["entry-lifx"],
        )
        other = self._reg_entry(
            "dev-matter", "Candle 1", serial="D073D584E405", entries=["entry-matter"]
        )
        twins = find_device_twins(source, [source, other])
        assert len(twins) == 1
        assert twins[0].device_id == "dev-matter"

    def test_serial_to_mac_cross_match(self):
        """Reversed: source has serial, other has MAC."""
        from utils.ha.network_identity import find_device_twins

        source = self._reg_entry(
            "dev-matter", "Candle 1", serial="D073D584E405", entries=["entry-matter"]
        )
        other = self._reg_entry(
            "dev-lifx",
            "Candle 1",
            connections=[["mac", "d0:73:d5:84:e4:05"]],
            entries=["entry-lifx"],
        )
        twins = find_device_twins(source, [source, other])
        assert len(twins) == 1
        assert twins[0].device_id == "dev-lifx"

    def test_no_match_on_name_alone(self):
        from utils.ha.network_identity import find_device_twins

        source = self._reg_entry("dev-a", "Candle 1", entries=["entry-a"])
        other = self._reg_entry("dev-b", "Candle 1", entries=["entry-b"])
        twins = find_device_twins(source, [source, other])
        assert twins == []

    def test_sibling_same_entry_excluded(self):
        """Devices sharing a config entry are siblings, not twins."""
        from utils.ha.network_identity import find_device_twins

        source = self._reg_entry(
            "dev-a", "Bulb A", serial="SERIAL01", entries=["shared-entry"]
        )
        other = self._reg_entry(
            "dev-b", "Bulb B", serial="SERIAL01", entries=["shared-entry"]
        )
        twins = find_device_twins(source, [source, other])
        assert twins == []

    def test_integration_populated_from_config_entries(self):
        from utils.ha.network_identity import find_device_twins

        source = self._reg_entry(
            "dev-lifx", "Candle", serial="AAA", entries=["entry-lifx"]
        )
        other = self._reg_entry(
            "dev-matter", "Candle", serial="AAA", entries=["entry-matter"]
        )
        config_entries = [
            {"entry_id": "entry-lifx", "domain": "lifx"},
            {"entry_id": "entry-matter", "domain": "matter"},
        ]
        twins = find_device_twins(
            source, [source, other], config_entries=config_entries
        )
        assert len(twins) == 1
        assert twins[0].integration == "matter"
        assert twins[0].config_entry_id == "entry-matter"

    def test_match_reason_serial(self):
        from utils.ha.network_identity import find_device_twins

        source = self._reg_entry("dev-a", "Bulb", serial="SER123", entries=["e-a"])
        other = self._reg_entry("dev-b", "Bulb", serial="ser123", entries=["e-b"])
        twins = find_device_twins(source, [source, other])
        assert twins[0].match_reason == "serial"

    def test_match_reason_mac_cross(self):
        from utils.ha.network_identity import find_device_twins

        source = self._reg_entry(
            "dev-lifx",
            "Candle 1",
            connections=[["mac", "d0:73:d5:84:e4:05"]],
            entries=["entry-lifx"],
        )
        other = self._reg_entry(
            "dev-matter", "Candle 1", serial="D073D584E405", entries=["entry-matter"]
        )
        twins = find_device_twins(source, [source, other])
        assert twins[0].match_reason == "mac_cross"


# ---------------------------------------------------------------------------
# TestFindDeviceTwinsNewRules — adjacent MAC, name+model, same IP
# ---------------------------------------------------------------------------


class TestFindDeviceTwinsNewRules:
    """New twin match rules: adjacent MAC, same name+model, same IP."""

    def _dev(
        self,
        device_id: str,
        name: str = "",
        macs: list[str] | None = None,
        entries: list[str] | None = None,
        manufacturer: str = "",
        model: str = "",
        serial: str = "",
    ) -> dict:
        connections = [["mac", m] for m in (macs or [])]
        return {
            "id": device_id,
            "name": name,
            "serial_number": serial,
            "manufacturer": manufacturer,
            "model": model,
            "connections": connections,
            "config_entries": entries or [],
        }

    # -- GoogVision fixture --

    def _googvision_registry(self):
        """Three GoogVision registrations: dlna, androidtv_remote, cast (no MAC)."""
        dlna = self._dev(
            "dev-dlna",
            name="GoogVision",
            macs=["50:ba:02:a5:9c:ba"],
            entries=["e-dlna"],
            manufacturer="Hisense",
            model="SmartTV 4K FFM",
        )
        atv = self._dev(
            "dev-atv",
            name="GoogVision",
            macs=["50:ba:02:a5:9c:b9"],
            entries=["e-atv"],
            manufacturer="Hisense",
            model="SmartTV 4K FFM",
        )
        cast = self._dev(
            "dev-cast",
            name="GoogVision",
            entries=["e-cast"],
            manufacturer="Hisense",
            model="SmartTV 4K FFM",
        )
        return dlna, atv, cast

    def test_googvision_dlna_twin_is_atv(self):
        """dlna (…:ba) and androidtv_remote (…:b9) are adjacent-MAC twins."""
        from utils.ha.network_identity import find_device_twins

        dlna, atv, cast = self._googvision_registry()
        twins = find_device_twins(dlna, [dlna, atv, cast])
        twin_ids = {t.device_id for t in twins}
        assert "dev-atv" in twin_ids
        assert "dev-cast" not in twin_ids  # cast: no MAC + 3-way name+model guard

    def test_googvision_atv_twin_is_dlna(self):
        from utils.ha.network_identity import find_device_twins

        dlna, atv, cast = self._googvision_registry()
        twins = find_device_twins(atv, [dlna, atv, cast])
        twin_ids = {t.device_id for t in twins}
        assert "dev-dlna" in twin_ids
        assert "dev-cast" not in twin_ids

    def test_googvision_adjacent_mac_match_reason(self):
        from utils.ha.network_identity import find_device_twins

        dlna, atv, cast = self._googvision_registry()
        twins = find_device_twins(dlna, [dlna, atv, cast])
        atv_twin = next(t for t in twins if t.device_id == "dev-atv")
        assert atv_twin.match_reason == "adjacent_mac"

    def test_name_model_guard_blocks_three_device_match(self):
        """When 3 devices share name+model, rule (b) never fires."""
        from utils.ha.network_identity import find_device_twins

        _, _, cast = self._googvision_registry()
        dlna, atv, _ = self._googvision_registry()
        # Remove MACs from both so only rule (b) could fire
        dlna_no_mac = dict(dlna, connections=[])
        atv_no_mac = dict(atv, connections=[])
        twins = find_device_twins(dlna_no_mac, [dlna_no_mac, atv_no_mac, cast])
        assert twins == []

    # -- rule (b): name+model unique pair --

    def test_name_model_unique_pair_matches(self):
        """Exactly 2 devices with same name+manufacturer+model → rule (b) fires."""
        from utils.ha.network_identity import find_device_twins

        a = self._dev(
            "dev-a",
            name="Projector",
            entries=["e-a"],
            manufacturer="Epson",
            model="EB-2250U",
        )
        b = self._dev(
            "dev-b",
            name="Projector",
            entries=["e-b"],
            manufacturer="Epson",
            model="EB-2250U",
        )
        twins = find_device_twins(a, [a, b])
        assert len(twins) == 1
        assert twins[0].device_id == "dev-b"
        assert twins[0].match_reason == "name_model"

    def test_name_model_requires_non_empty_name(self):
        """An empty name must not trigger rule (b) even if model matches."""
        from utils.ha.network_identity import find_device_twins

        a = self._dev("dev-a", name="", entries=["e-a"], model="EB-2250U")
        b = self._dev("dev-b", name="", entries=["e-b"], model="EB-2250U")
        twins = find_device_twins(a, [a, b])
        assert twins == []

    # -- rule (a) negatives --

    def test_adjacent_mac_distant_diff_no_match(self):
        """MACs with same OUI but diff > 2 → no adjacent_mac match."""
        from utils.ha.network_identity import find_device_twins

        a = self._dev("dev-a", name="TV", macs=["50:ba:02:a5:9c:ba"], entries=["e-a"])
        b = self._dev(
            "dev-b", name="TV", macs=["50:ba:02:a5:9c:b0"], entries=["e-b"]
        )  # diff = 10
        twins = find_device_twins(a, [a, b])
        assert twins == []

    def test_adjacent_mac_different_oui_no_match(self):
        """MACs with adjacent host bytes but different OUIs → no match."""
        from utils.ha.network_identity import find_device_twins

        a = self._dev("dev-a", name="TV", macs=["50:ba:02:a5:9c:ba"], entries=["e-a"])
        b = self._dev(
            "dev-b", name="TV", macs=["50:ba:03:a5:9c:b9"], entries=["e-b"]
        )  # OUI differs at byte 3
        twins = find_device_twins(a, [a, b])
        assert twins == []

    def test_adjacent_mac_different_name_no_match(self):
        """Adjacent MACs but different names → no adjacent_mac match."""
        from utils.ha.network_identity import find_device_twins

        a = self._dev(
            "dev-a", name="TV One", macs=["50:ba:02:a5:9c:ba"], entries=["e-a"]
        )
        b = self._dev(
            "dev-b", name="TV Two", macs=["50:ba:02:a5:9c:b9"], entries=["e-b"]
        )
        twins = find_device_twins(a, [a, b])
        assert twins == []

    # -- rule (c): same IP --

    def test_same_ip_matches(self):
        """Two devices mapping to the same IP via ip_by_device are twins."""
        from utils.ha.network_identity import find_device_twins

        a = self._dev("dev-a", entries=["e-a"])
        b = self._dev("dev-b", entries=["e-b"])
        ip_map = {"dev-a": "192.168.1.50", "dev-b": "192.168.1.50"}
        twins = find_device_twins(a, [a, b], ip_by_device=ip_map)
        assert len(twins) == 1
        assert twins[0].device_id == "dev-b"
        assert twins[0].match_reason == "same_ip"

    def test_different_ips_no_match(self):
        from utils.ha.network_identity import find_device_twins

        a = self._dev("dev-a", entries=["e-a"])
        b = self._dev("dev-b", entries=["e-b"])
        ip_map = {"dev-a": "192.168.1.50", "dev-b": "192.168.1.51"}
        twins = find_device_twins(a, [a, b], ip_by_device=ip_map)
        assert twins == []

    def test_no_ip_map_no_same_ip_match(self):
        from utils.ha.network_identity import find_device_twins

        a = self._dev("dev-a", entries=["e-a"])
        b = self._dev("dev-b", entries=["e-b"])
        twins = find_device_twins(a, [a, b])
        assert twins == []


# ---------------------------------------------------------------------------
# build_twin_context
# ---------------------------------------------------------------------------


class TestBuildTwinContext:
    """build_twin_context builds the initial-context block for twin devices."""

    def _make_ws(
        self,
        dev_reg: list[dict],
        all_entries: list[dict],
        states: list[dict],
        entity_reg: list[dict] | None = None,
    ):
        class _FakeWS:
            async def get_device_registry(self_):  # noqa: N805
                return list(dev_reg)

            async def get_all_config_entries(self_):  # noqa: N805
                return list(all_entries)

            async def get_states(self_):  # noqa: N805
                return list(states)

            async def get_entity_registry(self_):  # noqa: N805
                return list(entity_reg or [])

        return _FakeWS()

    def test_twin_block_rendered(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_twin_context

        dev_reg = [
            {
                "id": "dev-lifx",
                "name": "Candle 1",
                "serial_number": "D073D584E405",
                "connections": [],
                "config_entries": ["entry-lifx"],
            },
            {
                "id": "dev-matter",
                "name": "Candle 1",
                "serial_number": "d073d584e405",
                "connections": [],
                "config_entries": ["entry-matter"],
            },
        ]
        all_entries = [
            {"entry_id": "entry-lifx", "domain": "lifx"},
            {"entry_id": "entry-matter", "domain": "matter"},
        ]
        states = [
            {
                "entity_id": "light.candle",
                "state": "on",
                "last_changed": "2026-11-25T10:00:00+00:00",
            }
        ]
        entity_reg = [{"entity_id": "light.candle", "device_id": "dev-matter"}]
        ws = self._make_ws(dev_reg, all_entries, states, entity_reg)
        devices = [{"device_id": "dev-lifx", "name": "Candle 1", "entity_ids": []}]
        result = asyncio.run(build_twin_context(devices, ws))
        assert "Same device via other integrations" in result
        assert "matter" in result
        assert "light.candle" in result
        assert "on" in result

    def test_no_twins_returns_empty(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_twin_context

        dev_reg = [
            {
                "id": "dev-lifx",
                "name": "Clip-on",
                "serial_number": "",
                "connections": [["mac", "aa:bb:cc:dd:ee:ff"]],
                "config_entries": ["entry-lifx"],
            }
        ]
        ws = self._make_ws(dev_reg, [], [])
        devices = [{"device_id": "dev-lifx", "name": "Clip-on", "entity_ids": []}]
        result = asyncio.run(build_twin_context(devices, ws))
        assert result == ""

    def test_none_ws_returns_empty(self):
        import asyncio
        from utils.ha.device_availability_investigation import build_twin_context

        result = asyncio.run(build_twin_context([], None))
        assert result == ""

    def test_adjacent_mac_twin_found_via_build_twin_context(self):
        """build_twin_context surfaces adjacent-MAC twins (GoogVision pattern)."""
        import asyncio
        from utils.ha.device_availability_investigation import build_twin_context

        dlna = {
            "id": "dev-dlna",
            "name": "GoogVision",
            "serial_number": "",
            "manufacturer": "Hisense",
            "model": "SmartTV 4K FFM",
            "connections": [["mac", "50:ba:02:a5:9c:ba"]],
            "config_entries": ["e-dlna"],
        }
        atv = {
            "id": "dev-atv",
            "name": "GoogVision",
            "serial_number": "",
            "manufacturer": "Hisense",
            "model": "SmartTV 4K FFM",
            "connections": [["mac", "50:ba:02:a5:9c:b9"]],
            "config_entries": ["e-atv"],
        }
        states = [
            {
                "entity_id": "media_player.googvision",
                "state": "off",
                "last_changed": "2026-11-30T04:29:27Z",
            }
        ]
        entity_reg = [{"entity_id": "media_player.googvision", "device_id": "dev-atv"}]
        all_entries = [
            {"entry_id": "e-dlna", "domain": "dlna_dmr"},
            {"entry_id": "e-atv", "domain": "androidtv_remote"},
        ]
        ws = self._make_ws([dlna, atv], all_entries, states, entity_reg)
        devices = [{"device_id": "dev-dlna", "name": "GoogVision", "entity_ids": []}]
        result = asyncio.run(build_twin_context(devices, ws))
        assert "Same device via other integrations" in result
        assert "androidtv_remote" in result
        assert "off" in result
