---
id: seed_device_offline
type: runbook
state: seed
signature: device:offline:*
version: "1"
tags: ["device", "offline", "unavailable"]
integrations: ["all"]
ha_version_min: null
contributed_at: "2026-12-19"
---

# Device offline investigation

## Triggers
A device (or group of devices sharing a config entry) has been unavailable for longer than
the grace period. The initial context lists each device with its entity_ids, its
offline-since time, and any recurrence facts or previous investigations for it. Only use
the entity_ids listed there, and never guess one.

## Before anything else: was HA just restarted?
While HA is running, an entity keeps its last known state. A device that the user switched
off can keep looking fine for hours, until a restart or integration reload shows it as
`unavailable`. If the offline-since time is within a few minutes of an HA restart, Core
update or host reboot in the context, the device was most likely **already off** before
the restart.
- Set `outcome="monitoring"`, and tell the user to answer **"I turned these off"** on the
  card if they did. Pueo then stops alerting on the device until it is next seen online.
- Don't reload the integration, and don't diagnose a cloud or network fault from that one
  sighting.

## What the evidence can tell you

**The integration's connection dropped** (cloud-push or local push):
- The log for this domain shows a disconnect, `MQTT disconnect`, `WebSocket error`,
  `TimeoutError` or `Uncaught thread exception` near the offline-since time.
- Use `reload_integration` with **the config entry id from the initial context**, not
  the domain name. Many integrations (such as LIFX) have one entry per device — using
  the domain reloads the wrong entry. The initial context always lists the entry id.

**The device itself is off or unreachable**:
- Siblings on the same config entry are still online, or NetAlertX shows the device
  absent from the LAN.
- No reload will help. Set `outcome="needs_action"` and recommend checking power and
  Wi-Fi, unless the device is one the user switches off (TVs, media players, seasonal
  lights), in which case use `outcome="monitoring"`.

## Network presence (NetAlertX)
When the initial context includes a `NetAlertX network presence:` block, check it before
reading logs:
- **`present on LAN`**: the device is reachable, so the fault is in the integration or the
  vendor cloud. Continue with the log and diagnostics steps.
- **`absent from LAN`**: power, Wi-Fi or physical presence. No reload will fix it.
