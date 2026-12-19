---
id: seed_repair_restart_required
type: runbook
state: seed
signature: repair:*:restart_required
version: "1"
tags: ["repair", "restart_required", "hacs", "update"]
integrations: ["all"]
ha_version_min: null
contributed_at: "2026-12-19"
---

# restart_required — Component update applied, restart needed

**What it means:** A Home Assistant component (Core, HACS integration, or custom integration)
was updated and requires a HA Core restart to activate the new version.

**Do NOT assume this is always a HA Core update.** HACS integrations and custom components
also produce `restart_required` issues after Pueo or the user applies an update.

## Step 1 — Identify what was updated

- Check `issue_id` in the initial_context: it often contains the HACS repo id
  (e.g. `hacs/restart_required_605635573_tags/v5.11.1`).
- If it starts with `hacs/`, this is a HACS integration restart, not a Core one.
- Run `run_ha_command("ha core info")` to see the current Core version.

## Step 2 — Restart HA Core

Call `run_ha_command("ha core restart")`. This is a MEDIUM-risk command that requires
user approval unless running at FULL_AUTONOMOUS level.

After restart, verify the repair issue is resolved by running
`run_ha_command("ha repairs list")` and confirming the issue is gone.

## Verdict rules

- If `issue_id` contains `hacs/`: conclude the HACS integration required a restart after
  update; outcome `success` after verified restart.
- If `issue_id` does not contain `hacs/`: investigate which Core component triggered it
  before restarting.
