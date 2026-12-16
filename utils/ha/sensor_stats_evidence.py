"""Build a deterministic evidence block for sensor statistics repair groups.

Called by ``_run_sensor_stats_investigation`` to pre-inject structured facts
so the model does not need extra tool calls to discover them.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from interfaces import HARestClientProtocol, HAWebSocketClientProtocol
    from utils.ha.ha_rest_client import HARepairIssue

# Statistics-domain translation_keys that this module handles.
STATISTICS_TRANSLATION_KEYS: frozenset[str] = frozenset(
    {
        "state_class_removed",
        "units_changed",
        "mean_type_changed",
        "entity_no_longer_recorded",
        "entity_not_recorded",
        "unsupported_state_class",
    }
)


def sensor_stats_group_fp(member_fps: list[str]) -> str:
    """Stable sha256 over sorted member fingerprints (first 16 chars)."""
    raw = json.dumps(sorted(member_fps)).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


async def build_sensor_stats_evidence(
    group_key: str,
    issues: "list[HARepairIssue]",
    ws_client: "HAWebSocketClientProtocol",
    rest_client: Optional["HARestClientProtocol"] = None,
    hints_out: Optional[dict[str, dict]] = None,
) -> str:
    """Build a human-readable evidence block for a sensor stats issue group.

    Fetches current entity attributes, statistics metadata, device registry
    info, and the last statistics row date.  Returns a plain-text string
    suitable for pre-injection as ``initial_context``.

    When ``hints_out`` is given it is filled with statistic_id →
    ``{"hint", "metadata_unit", "metadata_unit_class"}`` so ``finish_sensor_stats``
    can check a proposed metadata fix against the same evidence (#1437).
    """
    statistic_ids = [
        issue.data.get("translation_placeholders", {}).get("statistic_id", "")
        for issue in issues
    ]
    statistic_ids = [s for s in statistic_ids if s]

    # Fetch entity registry and device registry in parallel (best-effort).
    try:
        entity_reg = await ws_client.get_entity_registry()
    except Exception:
        entity_reg = []

    try:
        device_reg = await ws_client.get_device_registry()
    except Exception:
        device_reg = []

    # Build lookup maps.
    entity_by_id = {e.get("entity_id", ""): e for e in entity_reg}
    device_by_id = {d.get("id", ""): d for d in device_reg}

    # Fetch statistics metadata for the statistic_ids.
    stats_meta: dict[str, dict] = {}
    if statistic_ids:
        try:
            stats_meta = await ws_client.get_statistics_metadata(statistic_ids)
        except Exception:
            stats_meta = {}

    # recorder/validate_statistics: the ground truth for whether a problem is live.
    # None means the call failed (validation state unknown).
    validation: Optional[dict[str, list[dict]]] = None
    if statistic_ids:
        try:
            validation = await ws_client.validate_statistics()
        except Exception:
            validation = None

    # Fetch last stats row: one day bucket, last 90 days.
    last_stats_dates: dict[str, str] = {}
    if statistic_ids:
        try:
            now = datetime.now(timezone.utc)
            start = now.replace(
                year=now.year - 1 if now.month == 1 else now.year,
                month=12 if now.month == 1 else now.month - 1,
                day=1,
            )
            # 90 days back is simpler
            import datetime as _dt

            start_dt = datetime.now(timezone.utc) - _dt.timedelta(days=90)
            start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
            stat_data = await ws_client.get_statistics(
                statistic_ids, start_iso, None, "day", ["sum", "mean"]
            )
            for sid, buckets in stat_data.items():
                if buckets:
                    last_bucket = buckets[-1]
                    ts_ms = last_bucket.get("start", 0)
                    if ts_ms:
                        last_stats_dates[sid] = datetime.fromtimestamp(
                            ts_ms / 1000, tz=timezone.utc
                        ).strftime("%Y-%m-%d")
        except Exception:  # nosec B110
            pass

    # Fetch current states from REST.
    states: dict[str, dict] = {}
    if rest_client and statistic_ids:
        for sid in statistic_ids:
            try:
                state = await rest_client.get_state(sid)
                states[sid] = state
            except Exception:  # nosec B110
                pass

    lines = [f"Sensor statistics repair group: {group_key}"]
    lines.append(f"Issue count: {len(issues)}")
    lines.append("")

    for issue in issues:
        placeholders = issue.data.get("translation_placeholders", {})
        sid = placeholders.get("statistic_id", issue.issue_id)
        tkey = issue.translation_key or "(unknown)"

        lines.append(f"Issue: {tkey} — {issue.issue_key}")
        lines.append(f"  statistic_id: {sid}")

        # Current entity state.
        state = states.get(sid, {})
        attrs = state.get("attributes", {})
        cur_unit = attrs.get("unit_of_measurement", "(none)")
        cur_state_class = attrs.get("state_class", "(none)")
        cur_device_class = attrs.get("device_class", "(none)")
        cur_value = state.get("state") if state else None
        lines.append(
            f"  current state: {cur_value if cur_value is not None else '(not fetched)'}"
        )
        lines.append(f"  current unit_of_measurement: {cur_unit}")
        lines.append(f"  current state_class: {cur_state_class}")
        lines.append(f"  current device_class: {cur_device_class}")

        # Statistics metadata (recorder/list_statistic_ids shape: the stored unit is
        # ``statistics_unit_of_measurement``; ``mean_type`` replaces ``has_mean``).
        meta = stats_meta.get(sid, {})
        meta_unit: Optional[str] = None
        if meta:
            meta_unit = meta.get("statistics_unit_of_measurement")
            unit_class = meta.get("unit_class")
            lines.append(
                f"  statistics metadata unit: {meta_unit if meta_unit is not None else 'None'}"
                f" (unit_class: {unit_class if unit_class is not None else 'None'})"
            )
            lines.append(
                f"  statistics has_sum: {meta.get('has_sum', False)},"
                f" mean_type: {meta.get('mean_type', '(not reported)')}"
            )
        else:
            lines.append("  statistics metadata: not found")

        # Live validation result.
        problems: Optional[list[dict]] = None
        if validation is None:
            lines.append("  recorder validation: unavailable (call failed)")
        else:
            problems = validation.get(sid, [])
            if problems:
                kinds = ", ".join(str(p.get("type", "?")) for p in problems)
                lines.append(f"  recorder validation: {kinds}")
            else:
                lines.append("  recorder validation: no current problem")

        hint = stats_diagnosis_hint(
            translation_key=tkey,
            placeholders=placeholders,
            state=state or None,
            metadata=meta or None,
            problems=problems,
        )
        lines.append(f"  diagnosis hint: {hint}")
        if hints_out is not None:
            hints_out[sid] = {
                "hint": hint,
                "metadata_unit": meta.get("statistics_unit_of_measurement"),
                "metadata_unit_class": meta.get("unit_class"),
            }

        # Last stats row.
        last_date = last_stats_dates.get(sid)
        if last_date:
            lines.append(f"  last statistics row: {last_date}")
        else:
            lines.append("  last statistics row: none in last 90 days")

        # Entity registry info.
        ent = entity_by_id.get(sid, {})
        if ent:
            platform = ent.get("platform", "(unknown)")
            created_at = ent.get("created_at", "(unknown)")
            lines.append(f"  platform: {platform}")
            lines.append(f"  entity created_at: {created_at}")

            # Device info.
            device_id = ent.get("device_id")
            if device_id:
                dev = device_by_id.get(device_id, {})
                if dev:
                    dev_name = dev.get("name_by_user") or dev.get("name", "(unknown)")
                    dev_model = dev.get("model", "(unknown)")
                    dev_sw = dev.get("sw_version", "(unknown)")
                    dev_created = dev.get("created_at", "(unknown)")
                    lines.append(f"  device: {dev_name} (model: {dev_model})")
                    lines.append(f"  device sw_version: {dev_sw}")
                    lines.append(f"  device created_at: {dev_created}")

        # Issue-level placeholders.
        for k, v in placeholders.items():
            if k != "statistic_id":
                lines.append(f"  placeholder {k}: {v}")

        # Issue created date.
        issue_created = issue.data.get("created", "")
        if issue_created:
            lines.append(f"  issue created: {issue_created}")

        lines.append("")

    return "\n".join(lines)


_UNAVAILABLE_STATES: frozenset[str] = frozenset({"unavailable", "unknown"})

# Values ``stats_diagnosis_hint`` can return.
HINT_SOURCE_BROKEN = "source_broken"
HINT_METADATA_STALE = "metadata_stale"
HINT_NOT_CURRENT = "not_current"
HINT_UNKNOWN = "unknown"


def stats_diagnosis_hint(
    translation_key: str,
    placeholders: dict,
    state: Optional[dict],
    metadata: Optional[dict],
    problems: Optional[list[dict]],
) -> str:
    """Deterministic diagnosis of a sensor statistics issue.

    - ``metadata_stale``: the entity now reports a valid unit and state_class that
      match what HA says the state unit is, but the stored statistics unit differs.
      The source is fine; only the recorder metadata needs updating.
    - ``source_broken``: the entity lacks a state_class or unit that the stored
      statistics expect (the integration/app re-registered it without them).
    - ``not_current``: the entity is available and recorder validation reports no
      problem for it, so the repair is no longer live.
    - ``unknown``: anything else, including an unavailable entity or missing data.
    """
    if not state:
        return HINT_UNKNOWN
    if str(state.get("state", "")) in _UNAVAILABLE_STATES:
        return HINT_UNKNOWN
    if problems is not None and not problems:
        return HINT_NOT_CURRENT

    attrs = state.get("attributes", {}) or {}
    cur_unit = attrs.get("unit_of_measurement")
    cur_state_class = attrs.get("state_class")

    if translation_key == "state_class_removed" or not cur_state_class:
        return HINT_SOURCE_BROKEN if not cur_state_class else HINT_UNKNOWN

    if translation_key == "units_changed":
        if not metadata:
            return HINT_UNKNOWN
        meta_unit = metadata.get("statistics_unit_of_measurement")
        expected_unit = placeholders.get("state_unit")
        if cur_unit is None and meta_unit is not None:
            return HINT_SOURCE_BROKEN
        if cur_unit is not None and cur_unit == expected_unit and cur_unit != meta_unit:
            return HINT_METADATA_STALE
    return HINT_UNKNOWN


def validate_metadata_fixes(
    fixes: list,
    issues: "list[HARepairIssue]",
    hints: dict[str, dict],
) -> tuple[list[dict], Optional[str]]:
    """Check ``finish_sensor_stats.metadata_fixes`` against the issue and evidence.

    A fix is accepted only for a ``units_changed`` issue in this group whose
    evidence hint is ``metadata_stale`` and whose proposed unit equals the issue's
    ``state_unit``.  ``unit_class`` always comes from the issue's
    ``state_unit_class`` placeholder, never from the model.

    Returns ``(normalized, None)`` or ``([], error)``.  Each normalized fix has
    ``statistic_id``, ``unit``, ``unit_class``, ``old_unit``, ``old_unit_class``,
    ``issue_id``, ``issue_key``.
    """
    by_sid = {
        iss.data.get("translation_placeholders", {}).get("statistic_id", ""): iss
        for iss in issues
    }
    out: list[dict] = []
    seen: set[str] = set()
    for fix in fixes:
        if not isinstance(fix, dict):
            return [], "each metadata_fixes item must be an object"
        sid = str(fix.get("statistic_id", ""))
        unit = fix.get("unit")
        iss = by_sid.get(sid) if sid else None
        if iss is None:
            return [], f"{sid!r} is not a statistic_id in this issue group"
        if sid in seen:
            return [], f"{sid!r} is listed twice"
        seen.add(sid)
        if iss.translation_key != "units_changed":
            return [], (
                f"{sid}: metadata_fixes applies only to units_changed issues,"
                f" not {iss.translation_key}"
            )
        hint = (hints.get(sid) or {}).get("hint", HINT_UNKNOWN)
        if hint != HINT_METADATA_STALE:
            return [], (
                f"{sid}: diagnosis hint is {hint}, not {HINT_METADATA_STALE};"
                " omit metadata_fixes for this sensor"
            )
        placeholders = iss.data.get("translation_placeholders", {})
        state_unit = placeholders.get("state_unit")
        if "state_unit_class" not in placeholders or not state_unit:
            return [], f"{sid}: the HA issue does not state the new unit class"
        if unit != state_unit:
            return [], f"{sid}: unit must be the issue's state_unit {state_unit!r}"
        out.append(
            {
                "statistic_id": sid,
                "unit": state_unit,
                "unit_class": placeholders.get("state_unit_class"),
                "old_unit": (hints.get(sid) or {}).get("metadata_unit"),
                "old_unit_class": (hints.get(sid) or {}).get("metadata_unit_class"),
                "issue_id": iss.issue_id,
                "issue_key": iss.issue_key,
            }
        )
    return out, None


def stats_fix_still_needed(
    fix: dict, validation: dict[str, list[dict]]
) -> Optional[str]:
    """Preflight for the card's metadata fix.  Returns None if the fix still applies.

    The live ``recorder/validate_statistics`` result must still list
    ``units_changed`` for the statistic with the same ``state_unit`` and
    ``state_unit_class`` the card was built from.
    """
    sid = fix.get("statistic_id", "")
    problems = validation.get(sid, [])
    match = next((p for p in problems if p.get("type") == "units_changed"), None)
    if match is None:
        return f"{sid}: HA no longer reports units_changed for this sensor"
    data = match.get("data", {}) or {}
    if data.get("state_unit") != fix.get("unit"):
        return (
            f"{sid}: the sensor's unit is now {data.get('state_unit')!r},"
            f" not {fix.get('unit')!r}"
        )
    if data.get("state_unit_class") != fix.get("unit_class"):
        return (
            f"{sid}: the unit class is now {data.get('state_unit_class')!r},"
            f" not {fix.get('unit_class')!r}"
        )
    return None


STATS_GROUP_PREFIX = "sensor/stats:"

# Reasons ``stats_reconcile_hold_reason`` returns.
HOLD_FETCH_FAILED = "fetch_failed"
HOLD_STILL_INVALID = "still_invalid"
HOLD_ENTITY_UNAVAILABLE = "entity_unavailable"


def stats_members_for_key(
    issue_key: str,
    translation_key: Optional[str],
    entity_registry: Optional[list[dict]],
) -> Optional[list[str]]:
    """Statistic ids behind a sensor statistics repair key, or None if not one.

    - ``sensor/<tkey>_<statistic_id>`` (one HA issue) → ``[statistic_id]``
    - ``sensor/stats:<statistic_id>`` (group without a device) → ``[statistic_id]``
    - ``sensor/stats:<device_id>`` → that device's ``sensor.*`` entities.  With no
      registry (``None``) the members are unknown and this returns ``[]``.
    """
    if issue_key.startswith(STATS_GROUP_PREFIX):
        suffix = issue_key[len(STATS_GROUP_PREFIX) :]
        if "." in suffix:
            return [suffix]
        if entity_registry is None:
            return []
        return [
            e.get("entity_id", "")
            for e in entity_registry
            if e.get("device_id") == suffix
            and str(e.get("entity_id", "")).startswith("sensor.")
        ]
    if not issue_key.startswith("sensor/"):
        return None
    issue_id = issue_key[len("sensor/") :]
    tkeys = (
        [translation_key]
        if translation_key in STATISTICS_TRANSLATION_KEYS
        else sorted(STATISTICS_TRANSLATION_KEYS, key=len, reverse=True)
    )
    for tkey in tkeys:
        if tkey and issue_id.startswith(f"{tkey}_"):
            return [issue_id[len(tkey) + 1 :]]
    return None


def stats_reconcile_hold_reason(
    issue_key: str,
    translation_key: Optional[str],
    validation: Optional[dict[str, list[dict]]],
    states_by_id: Optional[dict[str, dict]],
    entity_registry: Optional[list[dict]],
) -> Optional[str]:
    """Why a vanished sensor statistics issue must not count as resolved (#1439).

    HA deletes these issues while the entity is unavailable (e.g. a phone that
    goes offline every night) and recreates them later, so absence alone is not a
    fix.  Returns None when the key is not a statistics key, or the problem is
    really gone: every member reports a state, the device is not offline, and
    ``recorder/validate_statistics`` lists nothing for any member.

    ``None`` inputs mean the fetch failed; the result is then ``fetch_failed``
    (fail closed).  A device group whose registry lookup failed also holds.
    """
    if issue_key.startswith(STATS_GROUP_PREFIX) and entity_registry is None:
        suffix = issue_key[len(STATS_GROUP_PREFIX) :]
        if "." not in suffix:
            return HOLD_FETCH_FAILED
    members = stats_members_for_key(issue_key, translation_key, entity_registry)
    if members is None:
        return None
    if validation is None or states_by_id is None:
        return HOLD_FETCH_FAILED
    if any(validation.get(sid) for sid in members):
        return HOLD_STILL_INVALID
    # A member missing from the states list was deleted; it cannot come back
    # with the same problem, so only members HA still has count.
    present = [states_by_id[sid] for sid in members if sid in states_by_id]
    unavailable = [
        st for st in present if str(st.get("state", "")) in _UNAVAILABLE_STATES
    ]
    if not present:
        return None
    if issue_key.startswith(STATS_GROUP_PREFIX):
        # Device offline = every member sensor unavailable.
        return HOLD_ENTITY_UNAVAILABLE if len(unavailable) == len(present) else None
    return HOLD_ENTITY_UNAVAILABLE if unavailable else None


def device_id_for_issue(
    issue: "HARepairIssue",
    entity_registry: list[dict],
) -> Optional[str]:
    """Return the device_id for the entity linked to this issue, or None."""
    placeholders = issue.data.get("translation_placeholders", {})
    sid = placeholders.get("statistic_id", "")
    if not sid:
        return None
    for ent in entity_registry:
        if ent.get("entity_id") == sid:
            return ent.get("device_id") or None
    return None
