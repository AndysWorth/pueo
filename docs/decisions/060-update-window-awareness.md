# ADR 060 — Update-window awareness and security alert hand-off

## Status
Accepted

## Context
The Core 2026.12.1 image pull dropped HA disk from 4.3 GB to 1.7 GB (0.7 GB above the
Supervisor's 1 GB hard floor). Three stale repair/disk sessions queued behind the update
ran after disk had recovered, deleted two offloaded backups, and misattributed the dip to
user-caused storage growth. No session connected the dip to the Core update.

Separately, a `homeassistant_alerts` repair for `orjson` said "update to 2026.12.2 or
later". Pueo's session saw `ha core info` report latest=2026.12.1 (stale Supervisor
version cache) and chose `action="restart"`. The restart caused a brief repairs-list
flap, which was wrongly treated as resolution (see ADR 008 amendment for the fix). The
root issue — stale version cache — was never addressed.

## Decision

### Version-info refresh (`ha refresh-updates`)

`ha refresh-updates` ("Reload stores and version information") is **non-gated**: it
reads state just like `ha core info`, never writes config, and costs only a Supervisor
HTTP call. It is added to both `_is_ha_command_allowed` and
`ReadOnlySSHClient._READ_ONLY_COMMAND_PATTERNS`.

`update_check` runs `ha refresh-updates` once per day before polling. It also runs it
immediately whenever a `homeassistant_alerts` issue's placeholder text names a version
newer than HA's current known latest (detected by `parse_required_version()` in
`utils/ha/alert_version.py`).

### Security alert → update card hand-off

A `homeassistant_alerts` repair that names a required version does **not** go to an
AgentLoop for diagnosis. Instead `poll_for_repairs` takes a deterministic code path:

1. Run `ha refresh-updates` to clear the Supervisor's version cache.
2. Persist `security_alert:core_update` (title, link, required version) in `user_prefs`.
3. Wake `update_check` via the supervisor.
4. Write a timeline row describing the alert and the refresh.
5. Mark the issue as handled so no separate actionable card is created.

`update_check` picks up the persisted alert and injects it into the update-analysis
executor via `executor.set_security_alert()`. `_finish_update_analysis` adds a 🔒
Security badge and the alert title/link to the HITL card payload.

`finish_repair_issue` gains an `"update"` action value (advise-only, never executes a
restart) and a new `seed_repair_ha_alert.md` (signature `repair:homeassistant_alerts:*`)
holds the rule: an alert that asks for a version → `action=update`, never `action=restart`.

### Update-window awareness for disk/host/repair monitors

`set_update_in_flight(component, version, disk_before_gb)` persists `update:in_flight`
in `user_prefs` around `execute_core_update`/`execute_os_update`. Each `ResourcePoller`
tick calls `update_min_disk_in_flight(current_free)` to track the minimum free disk seen
during the window. `mark_update_in_flight_complete()` records `completed_at` and starts a
settle period (`_UPDATE_IN_FLIGHT_SETTLE_SECONDS`, 10 min). A 2 h safety timeout
(`_UPDATE_IN_FLIGHT_MAX_TTL_SECONDS`) handles hung updates.

While `is_update_in_flight()` returns True:

- `ResourcePoller._check_and_alert` writes a timeline row ("expected dip during update")
  instead of starting disk recovery, raising a card, or running force-critical retention.
  An exception applies when free disk drops below `SUPERVISOR_DISK_FLOOR_GB + 0.3 GB`;
  that alerts immediately regardless of the in-flight flag.
- Queued `disk_recovery`/host-health/`issue_system_free_space` WorkItems re-poll free
  disk at the start of their coroutines and skip themselves if the condition has cleared.
- The disk-critical coroutine no longer blocks the poll loop on `_result_future`.

After `mark_update_in_flight_complete()`, `format_update_in_flight_context()` returns a
"Recent updates (24 h)" line injected into initial_context for free-space and host-health
investigations, and the update result card includes a "Disk dipped to X GB during the
update (floor 1.0 GB)" line derived from `min_disk_gb`.

Disk card text attributes recovery only to bytes actually freed: "recovered by itself
(+2.1 GB) — Core update finished" rather than implying Pueo's retention sweep was
responsible.

### Execution-time disk preflight

Before the backup step in `execute_core_update`/`execute_os_update`, Pueo runs
`run_execution_disk_preflight()`:

1. Re-poll free disk.
2. Compute `required_update_headroom_gb()` — the single function used by card-time
   warning, the legacy `run_update_preflight`, and execution-time checks (unified
   threshold: `SUPERVISOR_DISK_FLOOR_GB(1.0) + max(observed_dip, default_dip) +
   EXECUTION_DISK_MARGIN_GB(0.5)`; `max_observed_update_dip_gb()` reads historical dip
   from persisted `update:in_flight` rows, default 3.0 GB).
3. If free disk ≥ required headroom, proceed (return `ExecutionDiskPreflight(ok=True)`).
4. If short, run safe cleanup first: `enforce_ha_retention()` removes HA-side backups
   already offloaded (newest kept), then run `ha supervisor repair` (MEDIUM risk —
   pre-approved because the user already approved the update card; logged as part of that
   approval at `AUTONOMY_FULL_AUTONOMOUS` equivalent risk). Re-poll disk.
5. If still short after cleanup, abort before the backup step and send an explanatory
   HITL card; the pending update card remains open.

The legacy `_PREFLIGHT_DISK_BUFFER_GB` constant is removed; all three check sites use
`required_update_headroom_gb()`.

## Consequences

- `ha refresh-updates` runs at most once per `update_check` cycle (daily) plus on
  security-alert detections. It is a lightweight Supervisor call with no config side effects.
- Security alerts route deterministically to the update card within one `update_check`
  cycle, eliminating the class of LLM misdiagnosis that chose `action=restart`.
- Disk WARN/CRITICAL events during a Core/OS image pull produce a timeline row only —
  no spurious investigations or backup deletions.
- The execution-time preflight adds ~5 s to the update execution path when cleanup is
  not needed, and may delay or abort an update that would have failed with a
  Supervisor-level disk error.

## Related decisions
- [ADR 002 — Safety invariant](002-safety-invariant.md): Backup still required before
  any config write; execution-time preflight runs before the backup step.
- [ADR 008 — External resolution detection](008-external-resolution-detection.md):
  `homeassistant_alerts` resolution requires installed version ≥ required version
  (implemented alongside the two-poll rule amendment in S2).
- [ADR 040 — Gated HA CLI commands](040-gated-ha-cli-commands.md): `ha refresh-updates`
  is non-gated (allowlisted), not MEDIUM-risk.
- [ADR 043 — Read-only investigation SSH](043-read-only-investigation-ssh.md):
  `ha refresh-updates` added to `_READ_ONLY_COMMAND_PATTERNS`.
- [ADR 056 — Core release report + screening](056-core-release-report-screening.md):
  `required_update_headroom_gb()` unifies card-time and execution-time disk threshold.
