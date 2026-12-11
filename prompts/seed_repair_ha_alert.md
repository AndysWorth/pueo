---
signature: repair:homeassistant_alerts:*
---
# homeassistant_alerts — HA security or advisory alert

**What it means:** Home Assistant has posted a platform-level alert, typically announcing
a security vulnerability that is fixed in a newer release, or a critical advisory.

**Urgency:** High when the alert names a minimum version — the system is running vulnerable
software until updated.

## Investigation

- Read `translation_placeholders` for a required version ("update to X or later").
- `run_ha_command("ha core info")` — compare `version` vs `version_latest`.
  If `version_latest` lags the required version, the Supervisor's cache is stale;
  Pueo has already run `ha refresh-updates` on first detection.
- Do **not** treat `version_latest` as the definitive source of truth if stale:
  explain the stale-cache problem in `human_explanation`.
- Do **not** call `ha core restart` — restarting does not update the software.

## Action (version-required alerts)

- `requires_hitl=true, action="update"`
- `human_explanation`: explain the alert and that an update card will appear once
  the Supervisor cache is refreshed.
- `recommended_action`: "Approve the HA Core update card when Pueo presents it.
  If no card appears within a few minutes, reboot the HA host from Settings → System."

## Action (non-version alerts)

- `requires_hitl=true, action="dismiss"` with an explanation of the alert content.
