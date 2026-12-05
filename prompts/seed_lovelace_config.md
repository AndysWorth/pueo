---
signature: lovelace:*:*
---

# Runbook: Lovelace unregistered entity investigation

## Trigger
An entity appears in a Lovelace dashboard but is absent from the HA entity registry
(not returned by config/entity_registry/list). It may or may not have live state.

## Investigation steps (in order for each entity)
1. `check_entity_status(entity_id)` — returns `in_registry`, `has_state`, `state_value`,
   `config_entries_with_domain`, `sub_platform_match`.
2. `get_ha_components()` — returns all loaded HA components; check for `<integration>.<domain>`.
3. `get_config_entries_all()` — list all config entries including not-loaded ones; check the
   `state` field of any relevant entry.
4. `read_logs` / `search_log` — check for errors related to the entity's domain.

Investigate ALL entities before calling the terminal tool.

## Root causes and investigation steps

### 1. Sub-platform entity (most common benign case)
Some integrations create entities in a *different* domain via HA's sub-platform mechanism.
Example: the `sun` integration creates `binary_sensor.sun_rising` via the `sun.binary_sensor`
sub-platform. The entity has live state but never appears in the registry under its integration
domain.

**Detection**: Call `get_ha_components()` and check whether `<integration>.<entity_domain>`
appears in the components list. Also call `check_entity_status(entity_id)` — if
`sub_platform_match` is true, this is the cause.

**Action**: Benign. Do NOT create a card. Log as resolved silently.

### 2. Legacy built-in platform entity (benign_direct_legacy)
Some HA-managed entities predate the entity registry: the entity's domain exactly matches a
loaded integration's config entry domain (e.g. `sun.sun` where `sun` has a config entry with
`source="import"`). These are served via `hass.states` and will **never** enter the registry.

**Detection**: `check_entity_status` returns `has_state=True`, `in_registry=False`.
`get_config_entries_all()` shows a loaded config entry whose domain matches the entity's
domain prefix. `sub_platform_match=False` (no sub-platform involved).

**Action**: Benign. Do NOT create a card. Suppress permanently.

### 3. YAML entity without unique_id
Entities defined in YAML (e.g., `sensor:`, `binary_sensor:`, `input_boolean:`) without a
`unique_id` field are valid and functional — they just never enter the entity registry.
They appear in `hass.states` but not the entity registry.

**Detection**: `check_entity_status` returns `has_state=True` and `in_registry=False`.
No sub-platform match. No config entry for the domain.

**Action**: Create a `ha_config_issue` card advising the user to add `unique_id` to the
YAML definition. Propose a unique_id value based on the entity_id (replace `.` with `_`).
This is a low-priority advisory — the entity works fine without it, but the unique_id
enables renaming, disabling, and area assignment from the UI.

### 4. Not-loaded config entry
The config entry exists (visible in `get_config_entries_all()`) but its `state` is not
`"loaded"` — it may be `"not_loaded"`, `"failed_unload"`, or `"setup_error"`.

**Detection**: `check_entity_status` shows `config_entries_with_domain` with a non-loaded
entry. Cross-check with `get_config_entries_all()` filtering by domain.

**Action**: Create a `ha_config_issue` card noting the integration is not loaded and advising
the user to check the integration settings in HA UI → Settings → Integrations.

### 5. Stale reference with known replacement
The entity_id is fully missing (no state, not in registry), but the initial context shows
a pre-fetched replacement candidate marked **[exact]** (exact name match).

**Detection**: Entity appears in the "Pre-fetched replacement candidates" section in your
context with `[exact]` confidence. Confirm the replacement makes sense (same function,
different entity_id).

**Action**: Create a finding with `replacement_entity_id` set to the exact candidate.
Pueo will queue a dashboard_entity Approve card instead of an advisory. Set the title to
"Dashboard entity: replace `<old_id>`" and explain the replacement in the description
(e.g. "Old entity was a switch_as_x helper; replaced by the new Matter switch"). Never
fall back to an advisory-only ha_config_issue card when an [exact] replacement is known.

### 6. Misconfigured or removed entity (no replacement found)
The entity_id does not match any live state, no config entry covers its domain, no
sub-platform explanation exists, and no [exact] replacement is in the pre-fetched context.

**Detection**: `check_entity_status` returns `has_state=False`, `in_registry=False`,
no sub-platform match, no relevant config entries, and no [exact] candidate in context.

**Action**: Create a `ha_config_issue` card noting the entity appears to be missing and
advising the user to update the dashboard card to reference a valid entity_id.

## Grouping strategy
Group entities that share the same root cause and the same config entry (if applicable)
into a single finding. This reduces notification noise.

## Card key format
`ha_config_issue:<sorted entity_ids joined by ":">` — enables stable reconciliation across
polling cycles.
