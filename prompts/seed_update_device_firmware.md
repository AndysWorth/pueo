---
signature: update:device:*
---

# Device firmware update analysis

**Context:** Device firmware updates (Zigbee, Z-Wave, Matter/Thread) almost never publish
human-readable changelogs through Home Assistant. A missing or stub release body is normal
and is **not** a knowledge gap — do not distill it as one.

## Verdict rules

- **No release notes (expected)**: `safe_to_update=true`, `create_hitl_card=true`, recommend
  manual review. The firmware is delivered by the radio integration (ZHA, Z-Wave JS, Matter),
  not HA Core; breaking changes are rare and integration-specific.
- **Release notes available**: read for breaking changes; apply the standard verdict rules.
- **Device is battery-powered**: add a note that delivery may take hours (see OTA delivery
  section below); this does not change the verdict.

## Investigation steps

1. `get_update_release_notes(entity_id=<entity>)` — fetch notes.
   - Short body or error: record as unavailable, proceed with safe verdict.
   - Look for integration-specific migration notes (e.g. ZHA device handler changes,
     Z-Wave JS config param renames).

2. No further config checks are needed for firmware-only updates. Skip
   `check_config_against_breaking_change` unless the notes explicitly mention a config
   key change in the HA integration (not the device itself).

## Matter-over-Thread OTA delivery (battery-powered devices)

A battery-powered Thread device (e.g. Aqara Smart Lock U300) may show **"Preparing"** in
HA's Updates page for hours after the update is initiated. This is a known delivery mechanic
issue, not a repair or error:

**Root causes:**
- **OTA Provider Announcement Timeout**: Python Matter Server must establish a local IPv6
  OTA file-transfer session with the device. This can fail silently with log errors
  `"Target node did not process the update file"` or `"Error while announcing OTA Provider"`.
  HA retries automatically but may not succeed until the device wakes.
- **Sleepy Thread device timing**: Battery Thread devices sleep aggressively between check-ins
  (seconds to minutes depending on polling interval). The device must be awake and within
  range of the Thread Border Router when the OTA window opens.
- **Multi-controller interference**: If the device is also bound to Apple Home, Google Home,
  or another Matter controller, that controller may intercept the OTA announcement or cause
  the device to defer the update.

**Expected log errors during a stuck OTA (not actionable):**
- `Target node did not process the update file`
- `Error while announcing OTA Provider`
- `OTA provider busy`

**Recovery advice to include in the card:**
1. Physically use the device (unlock/lock the lock, press a button) to force a Thread
   check-in — this often unsticks the OTA handshake within 1–2 minutes.
2. Move the Thread Border Router closer to the device if the update consistently fails.
3. Wait up to 24 hours; battery devices on a slow polling interval can take this long.
4. Skip and retry: cancel the in-flight update from the HA Updates page and re-initiate
   later. The firmware version remains available.

## Output guidance

- `risk_score`: "low" for all device firmware updates unless notes flag a breaking schema
  change in the HA integration.
- `create_hitl_card`: always true for device firmware — the user should confirm the device
  is accessible and in a good state before initiating a firmware flash.
- `prerequisites`: note if the device is battery-powered (OTA may be slow); note if
  multiple Matter controllers are bound (potential interference).
