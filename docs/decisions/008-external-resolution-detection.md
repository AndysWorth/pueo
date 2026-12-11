# ADR 008 — Two-poll confirmation for externally resolved conditions

## Status
Accepted

## Context
HA can resolve pending conditions without going through Pueo's approval flow. The most common case is HA auto-applying an update (e.g., `matter_server` 9.1.1 → 9.2.0 applied silently before Pueo's poll cycle). When this happens, the approval card for that update sits pending forever — the update poll loop has a guard that correctly refuses to resolve unapproved pending cards on a single poll (transient HA boot gaps look identical to genuine external resolution), but there was no second path to confirm the update was truly applied.

The same gap exists for HA repair issues that clear on their own (e.g., a reboot-required repair after the user reboots HA directly) and disk alerts that recover without user action (e.g., HA's background cleanup frees space).

Nothing appeared in the Event Timeline to explain what happened outside Pueo, leaving the user with stale approval cards and no audit trail.

## Decision

### Two-poll confirmation

Before retiring any pending card due to a condition going absent, Pueo requires the condition to be absent for a minimum continuous window before resolution is confirmed:

- **Update entities** (`poll_for_updates`): absence recorded in an in-memory dict (`_update_gone`); entity must stay absent for `UPDATE_GONE_MIN_SECONDS` (15 min) across at least two poll cycles.
- **Repair issues** (`poll_for_repairs`): first absence persisted in `user_prefs` as `repair_gone:<issue_key>`; issue must stay absent for `REPAIR_GONE_MIN_SECONDS` (30 min) **and** outside the HA-start settle window (`ha:last_start_ts`). 30 min is long enough that a brief restart flap (seconds) never triggers a false resolution.

On first detection of absence a timestamp is stored. On subsequent polls, once the minimum window and HA-start guard are satisfied, the card is retired and a timeline event is written.

**Why a time window instead of a fixed poll count?**
Poll intervals vary (minutes for repairs, hours for updates). A time-based window provides consistent guarantees regardless of polling frequency. A daemon restart resets the in-memory update timer; at most one extra poll cycle of delay is acceptable.

**Why persist repair timers to SQLite instead of memory?**
Repair-poll intervals are short (minutes). An in-memory timer reset on Pueo restart could allow a restart flap to slide past the guard. Persisting to `user_prefs` survives restarts.

### homeassistant_alerts resolution requires version check

For repair issues under the `homeassistant_alerts/` domain, the two-poll and settle-window guards are necessary but not sufficient. Resolution is also gated on `installed_version ≥ required_version`, derived from `security_alert:core_update` in `user_prefs`. This prevents a brief disappearance of the alert during a Core restart flap from being treated as genuine resolution before the fix is actually installed. See ADR 060 for context.

### Timeline event on external resolution

When a condition resolves externally, Pueo writes an INFO timeline event with source `update_check`, `ha_repairs`, or `resource` explaining what happened. The approval card is retired by setting `resolved_at` in `hitl_suppression`. For file-notifier deployments, an `.approved` sidecar is written to hide the card from the approval queue.

No approval card is created for the external resolution — only a timeline entry. The user can review it in the dashboard's Event Timeline tab.

### Reconcile sweep for absent entities

The update poll loop now includes a reconcile sweep after the per-entity loop. This handles entities that vanish entirely from the HA REST response (the most common case with HA auto-update) rather than staying present with `update_available=False`. The same two-poll confirmation applies.

### Resource and repair clearance

Disk critical and disk warn alert clearance sites in `utils/resource.py` now write a timeline event when the alert resolves. Repair reconcile in `ha_log_monitor.poll_for_repairs()` writes a timeline event when a previously-queued issue no longer appears in HA's repair list.

## Consequences

- A pending update card that HA resolves without Pueo's involvement will be retired after the next two poll cycles (typically two hours for update checks). The Event Timeline will show an INFO entry explaining the external resolution.
- Restart within the two-poll window delays confirmation by one extra poll cycle only.
- The `_update_gone` dict is local to `poll_for_updates()` — no cross-coroutine state.
- `_resolve_externally_applied_update()` degrades gracefully when the watch-dir card file is absent (non-FileNotifier deployments): the timeline event still fires with "unknown" version strings.

## Related decisions
- [ADR 002 — Backup-before-write safety invariant](002-safety-invariant.md): External resolution detection is purely observational — no backup or write action is taken, so the safety invariant is not involved.
- [ADR 001 — Config centralization](001-config-centralization.md): `NOTIFY_WATCH_DIR` and `DB_PATH` are the single source of file paths; both are imported from `config.py`.
