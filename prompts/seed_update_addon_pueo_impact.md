---
signature: update:addon_pueo:*
---

# Add-on Pueo-dependency impact — verdict rules

These rules are authoritative for every `update:addon_pueo:*` session.

## Context

Some add-ons are Pueo dependencies: Pueo calls their API or reads their files
(NetAlertX: the REST API on port 20212 with a Bearer token, `app.conf`, the
`app.db` Settings table, `ha apps logs`).  The manifest in the initial context
lists the surfaces Pueo uses for one search term, with notes on which version of
an API Pueo calls.  The snippets come from the add-on changelog and from the
upstream project's release notes for every version in the update range.

## Verdicts

Call `finish_pueo_impact` with one of:

- **`breaks_pueo`**: a snippet states that a surface the manifest lists is removed,
  renamed, or changed incompatibly in this release.  Set `quote` to the exact phrase.
- **`no_impact`**: the change touches something Pueo does not use, or only adds
  or improves behaviour.
- **`dev_check`**: a listed surface may change but the text does not say how.

## Decide in this order

1. **Old vs new API.** A snippet that phases out, deprecates or removes an *old* or
   *legacy* API while the manifest note says Pueo uses only the *new* API → `no_impact`.
   Asking users to migrate to the API Pueo already uses is not a break.
2. **A listed path, file or command is removed or renamed** ("removed", "no longer",
   "renamed to", "replaced by" applied to it) → `breaks_pueo` with the phrase as `quote`.
3. **Added capabilities, fixes, health-check or UI changes** that name no listed surface
   → `no_impact`.
4. **Otherwise** (a listed surface changes in an unclear way, e.g. a response field
   or auth scheme "changes") → `dev_check`.

## Grounding rules

- `breaks_pueo` needs a verbatim `quote` from a snippet; without one, use `dev_check`.
- A repeated "Breaking changes" banner copied into several releases counts once; judge
  it by what it says, not by its heading.
