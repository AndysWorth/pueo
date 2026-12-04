"""Lovelace dashboard utilities shared between ha_lovelace_monitor and chat tools."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from interfaces import HARestClientProtocol


@dataclass
class EntityRef:
    entity_id: str
    view_title: str
    card_index: int
    path: str
    view_path: str = ""
    dashboard_url_path: Optional[str] = None
    dashboard_title: str = ""
    card_title: str = ""


def _extract_entity_refs(
    lovelace_cfg: dict,
    *,
    dashboard_url_path: Optional[str] = None,
    dashboard_title: str = "",
) -> list[EntityRef]:
    """Walk the Lovelace card tree and return all entity_id references."""
    refs: dict[str, EntityRef] = {}  # deduplicate by entity_id

    def _add(
        entity_id: str,
        view_title: str,
        card_index: int,
        path: str,
        view_path: str,
        card_title: str = "",
    ) -> None:
        if not entity_id or not isinstance(entity_id, str):
            return
        if entity_id not in refs:
            refs[entity_id] = EntityRef(
                entity_id=entity_id,
                view_title=view_title,
                card_index=card_index,
                path=path,
                view_path=view_path,
                dashboard_url_path=dashboard_url_path,
                dashboard_title=dashboard_title,
                card_title=card_title,
            )

    def _walk_entity(
        val: object,
        view_title: str,
        card_index: int,
        path: str,
        view_path: str,
        card_title: str = "",
    ) -> None:
        if isinstance(val, str):
            _add(val, view_title, card_index, path, view_path, card_title)
        elif isinstance(val, dict):
            _add(
                val.get("entity") or val.get("entity_id") or "",
                view_title,
                card_index,
                path,
                view_path,
                card_title,
            )

    def _walk_card(
        card: dict, view_title: str, card_index: int, view_path: str, depth: int = 0
    ) -> None:
        if not isinstance(card, dict):
            return
        card_title: str = card.get("title", "") or ""
        prefix = f"card[{card_index}]"
        if depth > 0:
            prefix += f".nested[{depth}]"

        entity = card.get("entity") or card.get("entity_id") or ""
        if entity:
            _add(
                entity,
                view_title,
                card_index,
                prefix + ".entity",
                view_path,
                card_title,
            )

        entities = card.get("entities", [])
        if isinstance(entities, list):
            for ent in entities:
                _walk_entity(
                    ent,
                    view_title,
                    card_index,
                    prefix + ".entities",
                    view_path,
                    card_title,
                )

        for nested in card.get("cards", []):
            _walk_card(nested, view_title, card_index, view_path, depth + 1)

    for view in lovelace_cfg.get("views", []):
        if not isinstance(view, dict):
            continue
        view_title: str = str(view.get("title") or view.get("path") or "unnamed")
        view_path_val: str = str(view.get("path") or "")

        for badge in view.get("badges", []):
            _walk_entity(badge, view_title, -1, "badges", view_path_val)

        for idx, card in enumerate(view.get("cards", [])):
            _walk_card(card, view_title, idx, view_path_val)

        for section in view.get("sections", []):
            if not isinstance(section, dict):
                continue
            for card_idx, card in enumerate(section.get("cards", [])):
                _walk_card(card, view_title, card_idx, view_path_val)

    return list(refs.values())


def _fuzzy_candidates(
    entity_id: str, registry_ids: set[str], max_results: int = 5
) -> list[str]:
    """Return registry entity IDs closest to the missing one by simple edit distance."""
    domain = entity_id.split(".")[0] if "." in entity_id else ""
    suffix = entity_id.split(".", 1)[1] if "." in entity_id else entity_id

    same_domain = [r for r in registry_ids if r.startswith(f"{domain}.")]

    def _dist(a: str, b: str) -> int:
        la, lb = len(a), len(b)
        if abs(la - lb) > 20:
            return 999
        prev = list(range(lb + 1))
        for i, ca in enumerate(a):
            curr = [i + 1]
            for j, cb in enumerate(b):
                curr.append(
                    min(prev[j + 1] + 1, curr[j] + 1, prev[j] + (0 if ca == cb else 1))
                )
            prev = curr
        return prev[lb]

    ranked = sorted(same_domain, key=lambda r: _dist(suffix, r.split(".", 1)[-1]))
    return ranked[:max_results]


@dataclass
class EntityReplacement:
    entity_id: str
    reason: str
    confidence: str  # "exact_name" | "fuzzy"
    was_switch_as_x: bool = False


_CONTROLLABLE_DOMAIN_RANK: dict[str, int] = {
    "switch": 0,
    "light": 1,
    "fan": 2,
    "climate": 3,
    "cover": 4,
    "lock": 5,
    "siren": 6,
    "valve": 7,
    "button": 8,
    "scene": 9,
    "script": 10,
    "automation": 11,
}
_SWITCH_AS_X_SOURCE_DOMAINS: frozenset[str] = frozenset(
    ("fan", "light", "cover", "lock", "siren", "valve")
)


def _normalize_name(name: str) -> str:
    return " ".join(name.lower().split())


async def find_entity_replacements(
    stale_id: str,
    rest: "HARestClientProtocol",
    entities: list[dict],
    devices: list[dict],
) -> list[EntityReplacement]:
    """Find cross-domain replacement candidates for a stale Lovelace entity.

    Returns candidates with *exact_name* confidence when exactly one match is
    found after per-device primary-entity selection; *fuzzy* when several remain.
    Returns [] when no recorder history is available (caller uses _fuzzy_candidates).
    """
    stale_domain = stale_id.split(".")[0] if "." in stale_id else ""

    # 1. Get the stale entity's last friendly_name from recorder (30-day window).
    stale_name: str | None = None
    try:
        stale_name = await rest.get_last_friendly_name(stale_id, days=30)
    except Exception:  # nosec B110 — recorder lookup is best-effort
        pass

    if not stale_name:
        return []

    norm_stale = _normalize_name(stale_name)

    # 2. Build device lookup and find devices whose name matches.
    device_by_id: dict[str, dict] = {d.get("id", ""): d for d in devices}
    matching_device_ids: set[str] = {
        d.get("id", "")
        for d in devices
        if _normalize_name(d.get("name_by_user") or d.get("name") or "") == norm_stale
        and d.get("id")
    }

    # 3. Find matching entities (by their own name or their device's name).
    candidate_list: list[tuple[str, str, str]] = []  # (entity_id, reason, device_id)
    seen: set[str] = set()
    for ent in entities:
        eid = ent.get("entity_id", "")
        if not eid or eid == stale_id or eid in seen:
            continue
        if ent.get("disabled_by"):
            continue
        seen.add(eid)

        dev_id = ent.get("device_id") or ""
        ent_name = (
            ent.get("name_by_user") or ent.get("name") or ent.get("original_name") or ""
        )

        if _normalize_name(ent_name) == norm_stale:
            reason = (
                f"entity name '{ent_name}' matches" f" old friendly_name '{stale_name}'"
            )
            candidate_list.append((eid, reason, dev_id))
        elif dev_id and dev_id in matching_device_ids:
            dev = device_by_id[dev_id]
            dev_name = dev.get("name_by_user") or dev.get("name") or ""
            reason = f"device '{dev_name}' matches old friendly_name '{stale_name}'"
            candidate_list.append((eid, reason, dev_id))

    if not candidate_list:
        return []

    # 4. Per device: pick the primary controllable entity.
    by_device: dict[str, list[tuple[str, str]]] = {}
    no_device: list[tuple[str, str]] = []
    for eid, reason, dev_id in candidate_list:
        if dev_id:
            by_device.setdefault(dev_id, []).append((eid, reason))
        else:
            no_device.append((eid, reason))

    def _rank(c: tuple[str, str]) -> int:
        dom = c[0].split(".")[0] if "." in c[0] else ""
        return _CONTROLLABLE_DOMAIN_RANK.get(dom, 999)

    picked: list[tuple[str, str]] = []
    for _dev_candidates in by_device.values():
        picked.append(sorted(_dev_candidates, key=_rank)[0])
    picked.extend(no_device)

    # 5. Confidence: exact_name only when exactly one candidate remains.
    confidence = "exact_name" if len(picked) == 1 else "fuzzy"

    results: list[EntityReplacement] = []
    for eid, reason in picked:
        domain = eid.split(".")[0] if "." in eid else ""
        was_sx = stale_domain in _SWITCH_AS_X_SOURCE_DOMAINS and domain == "switch"
        results.append(
            EntityReplacement(
                entity_id=eid,
                reason=reason,
                confidence=confidence,
                was_switch_as_x=was_sx,
            )
        )
    return results
