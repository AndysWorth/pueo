"""Structural Lovelace dashboard edit helpers.

Each function walks the Lovelace config JSON tree and replaces (or removes)
entity ID strings by value, not by string substitution.  Only exact string
values in ``entity``, ``entity_id``, and ``entities[]`` positions are touched.

Returns ``(new_cfg, n_changes)`` so callers can abort if ``n_changes == 0``.
"""

from __future__ import annotations

import copy
from typing import Any


# Keys whose string value is a single entity_id.
_ENTITY_KEYS = frozenset({"entity", "entity_id"})

# Keys whose list items are entity_id strings or {"entity": ...} dicts.
_ENTITIES_LIST_KEYS = frozenset({"entities", "data"})


def _replace_in_node(node: Any, old: str, new: str | None) -> tuple[Any, int]:
    """Recursively walk *node*, replacing ``old`` with ``new`` (or removing when None).

    Returns ``(updated_node, change_count)``.
    """
    if isinstance(node, str):
        if node == old:
            return new, 1
        return node, 0

    if isinstance(node, list):
        result: list[Any] = []
        total = 0
        for item in node:
            updated, n = _replace_in_node(item, old, new)
            total += n
            if updated is None and new is None and item == old:
                # Removal: skip the item entirely.
                continue
            result.append(updated)
        return result, total

    if isinstance(node, dict):
        result_dict: dict[str, Any] = {}
        total = 0
        for key, val in node.items():
            if key in _ENTITY_KEYS and val == old:
                total += 1
                if new is not None:
                    result_dict[key] = new
                # else: omit the key (removal)
            elif key in _ENTITIES_LIST_KEYS and isinstance(val, list):
                new_list: list[Any] = []
                for item in val:
                    if isinstance(item, str) and item == old:
                        total += 1
                        if new is not None:
                            new_list.append(new)
                        # else: skip (removal)
                    elif isinstance(item, dict) and item.get("entity") == old:
                        total += 1
                        if new is not None:
                            updated_item = dict(item)
                            updated_item["entity"] = new
                            new_list.append(updated_item)
                        # else: skip (removal)
                    else:
                        updated, n = _replace_in_node(item, old, new)
                        total += n
                        if not (n > 0 and new is None):
                            new_list.append(updated)
                result_dict[key] = new_list
            else:
                updated, n = _replace_in_node(val, old, new)
                total += n
                result_dict[key] = updated
        return result_dict, total

    return node, 0


def replace_entity_refs(cfg: dict, old: str, new: str) -> tuple[dict, int]:
    """Return a copy of *cfg* with every reference to *old* replaced by *new*.

    Returns ``(new_cfg, n_changes)``.  ``n_changes == 0`` means no edit was
    necessary; the caller should abort rather than saving an identical config.
    """
    result, n = _replace_in_node(copy.deepcopy(cfg), old, new)
    return result, n  # type: ignore[return-value]


def remove_entity_refs(cfg: dict, old: str) -> tuple[dict, int]:
    """Return a copy of *cfg* with every reference to *old* removed.

    For list positions the item is dropped entirely; for single-value keys the
    key is removed.  Returns ``(new_cfg, n_changes)``.
    """
    result, n = _replace_in_node(copy.deepcopy(cfg), old, None)
    return result, n  # type: ignore[return-value]
