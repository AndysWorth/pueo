# ADR 059 — Dashboard edits: WS save, structural edit, local snapshot

## Status
Accepted

## Context
Pueo needs to edit Lovelace dashboards on behalf of the user (e.g. replace a stale entity reference after a device is re-added under a new entity_id). Until 2026-12-04 the executor used `GET/POST /api/lovelace/config`, which returns 404 for storage-mode dashboards (verified live). Lovelace config in storage mode is WS-only. The old executor was dead code.

The existing backup-before-write rule (ADR 002) was designed for `configuration.yaml` changes that can break the HA instance if bad YAML is applied. A Lovelace config write cannot brick HA — it only affects the UI. A full backup just to change a card entity_id is disproportionate and blocks the action behind backup rate limits.

## Decision

### WS transport
All dashboard reads and writes use the HA WebSocket API:
- **Read**: `lovelace/config` (with optional `url_path` for named dashboards)
- **Write**: `lovelace/config/save` (with optional `url_path`)

`HAWebSocketClient.save_lovelace_config(config, url_path)` is the write primitive. `HAWebSocketClientProtocol` declares it so tests can inject a fake.

### Structural edit
`utils/ha/lovelace_edit.py` contains `replace_entity_refs(cfg, old, new)` and `remove_entity_refs(cfg, old)`, which walk the config JSON structurally and replace only exact string values in `entity`, `entity_id`, and `entities[]` positions. String substitution on the raw JSON is rejected: it matches entity ids inside comments or inside other strings. Each function returns `(new_cfg, n_changes)`. The executor aborts if `n_changes == 0`.

### Snapshot / restore instead of backup
Before every write, the executor:
1. Writes a JSON snapshot of the **current** config to `state_dir/lovelace_snapshots/<url_path>_<timestamp>.json`.
2. Records `snapshot_path` on the card JSON.

A `/restore/{nid}` route saves the snapshot back to HA and marks the card restored. The recovery path is local — no HA backup slug required.

### Narrow ADR 002 exception
Lovelace config is UI-only: a bad write cannot prevent HA from starting, corrupt entity state, or cause data loss. The snapshot + restore mechanism satisfies the same safety goal as the backup chain: there is always a recovery path before any write completes. This is a narrowly scoped exception; it does not apply to `configuration.yaml`, automations, scripts, or any other HA config files.

### Verification
After saving, the executor re-reads the config via WS and confirms the old entity_id is absent. If it is still present the executor raises an error. `_verify_card_execution` is called on success (ADR 046 system verifier).

## Consequences
- Dashboard edits are fast and do not consume a backup slot or trigger backup rate-limit guards.
- The snapshot directory grows unbounded; a periodic prune can be added later.
- The Restore action requires the snapshot file to still exist on the Pueo host.
- File-mode dashboards (not in storage) will raise `LovelaceConfigNotFound`; the executor surfaces this as an error on the card.

## Related decisions
- [ADR 002 — Safety invariant](002-safety-invariant.md): general backup-before-write rule; this ADR defines the Lovelace exception.
- [ADR 040 — Gated HA CLI commands](040-gated-ha-cli-commands.md): all state-changing operations route through the autonomy gate; dashboard edits use `CARD_TYPE_DASHBOARD_ENTITY` with risk LOW.
