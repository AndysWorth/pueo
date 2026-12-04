"""Tests for utils.ha.lovelace_utils pure-logic functions."""

from __future__ import annotations

import pytest


class TestExtractEntityRefs:
    """_extract_entity_refs walks Lovelace config and collects entity references."""

    def _extract(self, cfg):
        from utils.ha.lovelace_utils import _extract_entity_refs

        return {ref.entity_id for ref in _extract_entity_refs(cfg)}

    def test_plain_entity_key_in_card(self):
        cfg = {
            "views": [
                {
                    "title": "Home",
                    "cards": [{"type": "entity", "entity": "light.living_room"}],
                }
            ]
        }
        assert "light.living_room" in self._extract(cfg)

    def test_entities_list_in_card(self):
        cfg = {
            "views": [
                {
                    "title": "Home",
                    "cards": [
                        {
                            "type": "entities",
                            "entities": [
                                "sensor.temp",
                                {"entity": "switch.fan"},
                            ],
                        }
                    ],
                }
            ]
        }
        refs = self._extract(cfg)
        assert "sensor.temp" in refs
        assert "switch.fan" in refs

    def test_nested_cards(self):
        cfg = {
            "views": [
                {
                    "title": "Grid",
                    "cards": [
                        {
                            "type": "vertical-stack",
                            "cards": [
                                {"type": "entity", "entity": "binary_sensor.door"}
                            ],
                        }
                    ],
                }
            ]
        }
        assert "binary_sensor.door" in self._extract(cfg)

    def test_sections_layout(self):
        cfg = {
            "views": [
                {
                    "title": "Sections",
                    "sections": [
                        {"cards": [{"type": "entity", "entity": "cover.garage"}]}
                    ],
                }
            ]
        }
        assert "cover.garage" in self._extract(cfg)

    def test_deduplication(self):
        cfg = {
            "views": [
                {
                    "title": "Home",
                    "cards": [
                        {"type": "entity", "entity": "light.lamp"},
                        {"type": "entities", "entities": ["light.lamp"]},
                    ],
                }
            ]
        }
        refs = list(
            ref
            for ref in __import__(
                "utils.ha.lovelace_utils", fromlist=["_extract_entity_refs"]
            )._extract_entity_refs(cfg)
            if ref.entity_id == "light.lamp"
        )
        assert len(refs) == 1

    def test_empty_config_returns_empty(self):
        assert self._extract({}) == set()

    def test_badges(self):
        cfg = {
            "views": [
                {
                    "title": "Home",
                    "badges": ["person.alice"],
                    "cards": [],
                }
            ]
        }
        assert "person.alice" in self._extract(cfg)

    def test_card_title_captured(self):
        from utils.ha.lovelace_utils import _extract_entity_refs

        cfg = {
            "views": [
                {
                    "title": "Home",
                    "cards": [
                        {
                            "type": "entities",
                            "title": "Gloucester Harbor (tomorrow)",
                            "entities": ["sensor.high_tide"],
                        }
                    ],
                }
            ]
        }
        refs = _extract_entity_refs(cfg)
        assert len(refs) == 1
        assert refs[0].card_title == "Gloucester Harbor (tomorrow)"

    def test_dashboard_metadata_threaded(self):
        from utils.ha.lovelace_utils import _extract_entity_refs

        cfg = {
            "views": [
                {
                    "title": "Main",
                    "cards": [{"type": "entity", "entity": "light.ceiling"}],
                }
            ]
        }
        refs = _extract_entity_refs(
            cfg, dashboard_url_path="dashboard-custom", dashboard_title="Custom Dash"
        )
        assert refs[0].dashboard_url_path == "dashboard-custom"
        assert refs[0].dashboard_title == "Custom Dash"

    def test_card_without_title_defaults_empty(self):
        from utils.ha.lovelace_utils import _extract_entity_refs

        cfg = {
            "views": [
                {
                    "title": "Home",
                    "cards": [{"type": "entity", "entity": "switch.fan"}],
                }
            ]
        }
        refs = _extract_entity_refs(cfg)
        assert refs[0].card_title == ""


class TestFuzzyCandidates:
    """_fuzzy_candidates returns same-domain entities ranked by edit distance."""

    def _candidates(self, entity_id, registry_ids, max_results=5):
        from utils.ha.lovelace_utils import _fuzzy_candidates

        return _fuzzy_candidates(entity_id, set(registry_ids), max_results)

    def test_exact_match_returned_first(self):
        result = self._candidates(
            "light.living_room",
            ["light.living_room", "light.bedroom", "switch.fan"],
        )
        assert result[0] == "light.living_room"

    def test_only_same_domain_returned(self):
        result = self._candidates(
            "sensor.temp",
            ["sensor.temperature", "light.bulb", "binary_sensor.motion"],
        )
        assert all(r.startswith("sensor.") for r in result)

    def test_empty_registry_returns_empty(self):
        assert self._candidates("light.x", []) == []

    def test_max_results_honored(self):
        registry = [f"light.lamp_{i}" for i in range(20)]
        result = self._candidates("light.lamp_0", registry, max_results=3)
        assert len(result) <= 3


class TestReplaceEntityRefs:
    """replace_entity_refs walks the config tree and replaces exact string values."""

    def _replace(self, cfg, old, new):
        from utils.ha.lovelace_edit import replace_entity_refs

        return replace_entity_refs(cfg, old, new)

    def test_entity_key_replaced(self):
        cfg = {"views": [{"cards": [{"type": "entity", "entity": "fan.old"}]}]}
        result, n = self._replace(cfg, "fan.old", "switch.new")
        assert result["views"][0]["cards"][0]["entity"] == "switch.new"
        assert n == 1

    def test_entities_list_string_replaced(self):
        cfg = {
            "views": [
                {"cards": [{"type": "entities", "entities": ["fan.old", "light.x"]}]}
            ]
        }
        result, n = self._replace(cfg, "fan.old", "switch.new")
        assert result["views"][0]["cards"][0]["entities"] == ["switch.new", "light.x"]
        assert n == 1

    def test_entities_list_dict_replaced(self):
        cfg = {
            "views": [
                {
                    "cards": [
                        {
                            "type": "entities",
                            "entities": [{"entity": "fan.old", "name": "Vornado"}],
                        }
                    ]
                }
            ]
        }
        result, n = self._replace(cfg, "fan.old", "switch.new")
        assert result["views"][0]["cards"][0]["entities"][0]["entity"] == "switch.new"
        assert n == 1

    def test_unrelated_string_unchanged(self):
        cfg = {"views": [{"cards": [{"type": "entity", "entity": "light.other"}]}]}
        result, n = self._replace(cfg, "fan.old", "switch.new")
        assert result["views"][0]["cards"][0]["entity"] == "light.other"
        assert n == 0

    def test_nested_cards_replaced(self):
        cfg = {
            "views": [
                {
                    "cards": [
                        {
                            "type": "vertical-stack",
                            "cards": [{"type": "entity", "entity": "fan.old"}],
                        }
                    ]
                }
            ]
        }
        result, n = self._replace(cfg, "fan.old", "switch.new")
        assert result["views"][0]["cards"][0]["cards"][0]["entity"] == "switch.new"
        assert n == 1

    def test_sections_view_replaced(self):
        cfg = {
            "views": [
                {"sections": [{"cards": [{"type": "entity", "entity": "fan.old"}]}]}
            ]
        }
        result, n = self._replace(cfg, "fan.old", "switch.new")
        assert result["views"][0]["sections"][0]["cards"][0]["entity"] == "switch.new"
        assert n == 1

    def test_original_cfg_not_mutated(self):
        cfg = {"views": [{"cards": [{"entity": "fan.old"}]}]}
        self._replace(cfg, "fan.old", "switch.new")
        assert cfg["views"][0]["cards"][0]["entity"] == "fan.old"

    def test_multiple_occurrences_all_replaced(self):
        cfg = {
            "views": [
                {
                    "cards": [
                        {"entity": "fan.old"},
                        {"entities": ["fan.old", "fan.old"]},
                    ]
                }
            ]
        }
        result, n = self._replace(cfg, "fan.old", "switch.new")
        assert n == 3


class TestRemoveEntityRefs:
    """remove_entity_refs removes entity references from the config tree."""

    def _remove(self, cfg, old):
        from utils.ha.lovelace_edit import remove_entity_refs

        return remove_entity_refs(cfg, old)

    def test_entity_key_removed(self):
        cfg = {"views": [{"cards": [{"type": "entity", "entity": "fan.old"}]}]}
        result, n = self._remove(cfg, "fan.old")
        assert "entity" not in result["views"][0]["cards"][0]
        assert n == 1

    def test_entities_list_item_removed(self):
        cfg = {"views": [{"cards": [{"entities": ["fan.old", "light.x"]}]}]}
        result, n = self._remove(cfg, "fan.old")
        assert result["views"][0]["cards"][0]["entities"] == ["light.x"]
        assert n == 1

    def test_unrelated_entity_unchanged(self):
        cfg = {"views": [{"cards": [{"entity": "light.other"}]}]}
        result, n = self._remove(cfg, "fan.old")
        assert result["views"][0]["cards"][0]["entity"] == "light.other"
        assert n == 0

    def test_dict_entity_in_list_removed(self):
        cfg = {
            "views": [
                {
                    "cards": [
                        {
                            "entities": [
                                {"entity": "fan.old"},
                                {"entity": "light.x"},
                            ]
                        }
                    ]
                }
            ]
        }
        result, n = self._remove(cfg, "fan.old")
        entities = result["views"][0]["cards"][0]["entities"]
        assert len(entities) == 1
        assert entities[0]["entity"] == "light.x"
        assert n == 1
