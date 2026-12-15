# ADR 061 — Add-on update notes and add-on Pueo-impact

## Status
Accepted (2026-12-15; #1420, #1422, #1424, #1426, #1428)

## Context
The card "Update available: netalertx_full_access 26.10.28 → 26.11.1" went out
UNVERIFIED with no release notes. There were four causes:

1. Since HA 2026.12.0 the WS `update/release_notes` result is
   `{"release_notes": str}`, not a bare string. The dict reached `_is_stub_notes`
   and raised, and a bare `except: pass` in `fetch_release_notes_cached` hid it.
   Every add-on update without a `release_url` had been unverified since
   2026-12-04.
2. The fallback URL `home-assistant/addons/master/<entity>/CHANGELOG.md` was wrong
   for every add-on. Official add-ons moved to per-app `app-*` repos that ship
   GitHub releases, and third-party add-ons live in their own repos.
3. Wrapper add-ons (for example alexbelgium `netalertx_fa`) say only "Update to
   latest version from <owner>/<repo>". The skipped upstream v26.11.0 had a
   Breaking section (old API phased out) that no session saw.
4. Nothing asked whether an add-on update touches what Pueo itself calls on that
   add-on, and nothing checked the link after an approved update.

ADR 056 covers the Core path (release report, screening, Pueo-impact). This ADR
covers the add-on path, which had grown its own chain.

## Decision

### Release-notes chain for add-ons
`ToolExecutor._get_update_release_notes` → `fetch_release_notes_cached`
(`agents/ha_update_manager.py`) for any non-`YYYY.M.P` version:

1. **WS `update/release_notes`.** `extract_release_notes()` in
   `utils/ha/ha_ws_client.py` accepts both shapes (str and
   `{"release_notes": str}`); anything else is `None`. A WS failure is logged as
   `release_notes_ws_failed` and never swallowed, so the next shape change shows up
   in the log.
2. **`release_url`.** A GitHub HTML release URL is rewritten to the API form.
3. **Derived changelog URL.** `addon_changelog_url(url, slug, version)` derives it
   from the add-on's Supervisor `url` (`ha apps info <slug> --raw-json`):
   `tree/<branch>/<path>` → that folder's CHANGELOG.md; `<o>/app-<name>` → the
   release tag; a multi-add-on repo → `<folder>/CHANGELOG.md`. No URL is guessed
   when the metadata does not give one.

Then, in `_get_update_release_notes`:

- **Range slice.** `slice_changelog_to_range(text, installed, target)` keeps only
  the sections in (installed, target] and adds a line that names the kept versions,
  so skipped intermediate releases are visible and the cap is not spent on history.
  Text without parseable version headers is returned unchanged.
- **Upstream follow.** `_append_upstream_release_notes` →
  `fetch_upstream_release_notes` follows GitHub release links in the sliced notes
  (at most 3 repos and 5 tags per repo, bodies capped at 6 k chars; the add-on's
  own repo is skipped) and appends `# Upstream <repo> <tag>` sections. A bare
  version tag that 404s is retried with a `v` prefix. Notes count as complete only
  when every in-range upstream release was fetched; otherwise completeness becomes
  `incomplete` and a warning marks any "no breaking changes" finding as
  UNVERIFIED. Only complete results are cached (`<entity>_<target>.upstream.json`).
  WAN use follows `ALLOW_DIAGNOSTIC_WAN`. When the add-on's own notes were
  unavailable, its own release link is followed the same way.
- `ha apps info` output drops `long_description` (README prose of about 4–6 KB with
  no signal).

### Add-on Pueo dependencies
- `PUEO_ADDON_DEPENDENCIES` in `utils/ha/pueo_dependencies.py` lists each add-on
  Pueo calls (`slug_match`, `feature`, and a `manifest` in the same section shape as
  `PUEO_HA_DEPENDENCIES`). NetAlertX is the first: the REST paths on :20212,
  `app.conf`, the `app.db` token, and `ha apps logs`. A test fails when
  `NetAlertXAPIClient` calls a path that is not listed.
- `_run_addon_pueo_impact` runs before the main add-on analysis when
  `addon_dependency_for(slug)` matches. It fetches the notes through the chain
  above, runs `find_pueo_dependency_hits` against the add-on manifest, and runs one
  `finish_pueo_impact` session per term with hits through
  `_run_pueo_impact_sessions`, the loop that Core also uses. The signature is
  `update:addon_pueo:<term>` and the seed is `seed_update_addon_pueo_impact.md`
  (an old API phased out while Pueo uses only the new one is `no_impact`).
  `breaks_pueo` sets `safe_to_update=False` in `finish_update_analysis`, and the
  verdicts show in the card's Pueo group, as for Core.
- **Post-update link check.** After a successful NetAlertX update,
  `execute_addon_update` runs `netalertx/link_check.py`. It re-reads the token from
  `app.db`, then calls `/health` (with retries while the add-on restarts) and
  `/devices`. The result goes on the post-update card and the timeline; a failure
  names the failing step (`token` / `health` / `devices`). It is read-only.

## Consequences
- Every add-on update gets range-scoped notes, plus upstream notes for wrappers,
  and an incomplete fetch is marked as such rather than shown as clean.
- A new add-on that Pueo calls needs a `PUEO_ADDON_DEPENDENCIES` entry. The
  impact pass and the card group then work with no other change. A post-update link
  check is still per add-on code.
- Upstream fetches add GitHub API calls (cached only when complete). With
  `ALLOW_DIAGNOSTIC_WAN=false` the upstream part is incomplete by design.
