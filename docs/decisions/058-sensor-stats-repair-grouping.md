# ADR 058 — Sensor statistics repair grouping

**Status:** Accepted (2026-11-21)

## Context

HA raises separate repair issues for each sensor whose long-term statistics are
broken (e.g. `state_class_removed`, `units_changed`).  When a device re-registers
its entities (e.g. iOS Companion App update), all pedometer sensors lose their
state_class / unit simultaneously, producing 5–10 issues that share one root cause.

Before this ADR, `poll_for_repairs` launched a separate `AgentLoop` for each issue.
This triggered 610 repeat investigations on 5 iPhone sensors (Nov 17–21), generating
1,283 distillation LLM jobs and a circular learned rule.  The core problem was that
each per-issue session concluded `requires_hitl=false` (no card) and S1 (#1270)
stopped the loop by recording the no-card conclusion — but the grouping needed in S2
was still missing.

## Decision

Group sensor statistics repair issues by HA device before dispatching to AgentLoop:

1. **Translation-key filter.** Issues with `domain == "sensor"` and
   `translation_key in _STATISTICS_TRANSLATION_KEYS` are diverted in
   `poll_for_repairs` before the per-issue investigation path.
2. **Group key.** `sensor/stats:<device_id>` (from WS entity registry), falling back
   to `sensor/stats:<statistic_id>` when no device is linked.  This key is stored in
   `ha_repair_history` and subjected to the same hitl_sent_at / concluded_fp checks
   as individual issues (S1, ADR from #1270).
3. **One session per group.** `_run_sensor_stats_investigation` builds a deterministic
   evidence block via `utils/ha/sensor_stats_evidence.py` and pre-injects it as
   `initial_context`.  Terminal tool is `finish_sensor_stats`.
4. **Card.** `CARD_TYPE_SENSOR_STATS` shows all affected entities and an
   "Ignore all in HA" action (WS `repairs/ignore_issue` for each member).
5. **Seed.** `seed_repair_sensor_statistics.md` supplies verdict rules:
   - Re-creation date + missing unit/state_class → source integration / app cause.
   - No device_class → never suggest a unit override.
   - Statistics stopped → never conclude benign.
   - Earlier sessions are background, not evidence.

## Alternatives considered

- **One card per issue:** rejected — the root cause is the same and multiple cards
  cause alert fatigue.
- **Generic repair investigation for each issue:** this was the pre-S2 state and caused
  the loop post-mortem scenario.

## Consequences

- 5–10 sensor statistics issues on the same device produce exactly 1 investigation and
  1 card per distinct group fingerprint.
- The "Ignore all in HA" action gives the user a one-click way to suppress all issues
  when the root cause cannot be fixed immediately (e.g. waiting for an app update).
- Group key stored in `ha_repair_history` via `record_repair_seen`; group resolution
  calls `mark_repair_resolved(group_key)` and each member key.

## Amendment (2026-12-15): stale metadata, re-investigation, flap guard

Post-mortem of `units_changed_sensor.iphony_average_active_pace`. The sensor
was fixed at the source, but the recorder kept `statistics_unit_of_measurement:
None` (`unitless`). Pueo stayed silent for three weeks. Each night HA deleted the
issue while the phone was `unavailable`, and the reconcile counted that as a fix.

1. **Evidence (#1433).** The evidence block reads `statistics_unit_of_measurement`,
   `unit_class` and `mean_type` (it used to read a key HA does not return), adds
   the live `recorder/validate_statistics` result, and derives a deterministic
   `diagnosis hint`: `source_broken`, `metadata_stale`, `not_current` or
   `unknown` (`stats_diagnosis_hint`).
2. **Re-investigation on change (#1435).** Statistics issues skip the per-issue
   `hitl_sent_at` dedup. `finish_sensor_stats` stores the group fingerprint in
   `user_prefs` (`sensor_stats:group_fp:<group_key>`), which survives
   `mark_repair_resolved`. A group is re-investigated only when its fingerprint
   differs, so an issue HA deletes and recreates unchanged stays quiet.
3. **Stale-metadata fix (#1437).** The seed has a `metadata_stale` verdict
   (update the stored unit; historic values are not converted). Only
   `state_class_removed` is described as self-resolving. `finish_sensor_stats`
   accepts `metadata_fixes: [{statistic_id, unit}]`, validated in code
   (`validate_metadata_fixes`): `units_changed` only, hint `metadata_stale`,
   `unit == state_unit`. `unit_class` always comes from the issue's
   `state_unit_class`, never from the model. The card shows one
   "Update stored unit to <unit>" button per fix
   (`POST /sensor-stats/{nid}/fix-unit`, MEDIUM, `PueoWorkQueue`):
   preflight `validate_statistics` (`stats_fix_still_needed`) → HA backup +
   `record_backup_slug` (ADR 002, no exception) → WS
   `recorder/update_statistics_metadata` → re-validate. The re-validation is the
   system verifier (ADR 046). The old unit and unit_class stay on the card for a
   manual revert. The generic Approve button on the card runs all pending
   stored-unit fixes in order; it is hidden when there are none (#1443).
4. **Flap guard (#1439).** Before the reconcile resolves a statistics key
   (`sensor/<tkey>_<statistic_id>` or `sensor/stats:<…>`),
   `stats_reconcile_hold_reason` holds it (`repair_reconcile_held_stats`, no
   resolution, timeline row or verification) when the entity is
   `unavailable`/`unknown` (for a device group: every member sensor), when
   validation still lists any member, or when those lookups fail. They are
   fetched at most once per cycle.
