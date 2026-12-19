---
id: seed_host_health
type: runbook
state: seed
signature: host:health:*
version: "1"
tags: ["host", "health", "memory", "disk", "reboot"]
integrations: ["all"]
ha_version_min: null
contributed_at: "2026-12-19"
---

# Host health investigation — method

## Triggers
Pueo detected a host-level issue: memory pressure, low memory, unexpected reboot,
supervisor unhealthy/unsupported, or a resolution issue.

## Phase 1 — Establish the kind of issue

- `memory_pressure` / `memory_low`: the host is under RAM pressure. Check swap, PSI.
- `unexpected_reboot`: the host rebooted without a planned update or restart.
- `supervisor_unhealthy` / `supervisor_unsupported`: the Supervisor is in a degraded state.
- `resolution_*`: a resolution issue in the HA Supervisor requires action.

## Phase 2 — Gather evidence

1. `read_logs(log_source="ha_core", lines=50)` — look for OOM kill, stack overflow, kernel panic.
2. `read_logs(log_source="ha_host_prev_boot", lines=50)` — look for reboot cause.
3. `run_ha_command("ha host info")` — OS version, board, uptime.
4. For memory: `run_ha_command("ha resolution healthcheck")` — checks for known issues.

## Phase 3 — Act

For memory pressure: recommend reducing recorder retention, disabling unused integrations.
For unexpected reboot: check for OOM kill or watchdog timer trigger.
For supervisor issues: `run_ha_command("ha supervisor repair")` after backup.

## Verdict rules

- OOM kill in logs → `memory_pressure` confirmed; recommend recorder purge.
- Kernel panic in prev-boot logs → hardware fault; escalate.
- Clean reboot (no errors) → likely power cycle; set `outcome="monitoring"`.
