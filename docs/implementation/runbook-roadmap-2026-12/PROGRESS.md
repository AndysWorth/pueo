# Implementation progress — runbook-roadmap-2026-12

Approved plan: `docs/implementation/runbook-roadmap-2026-12/plan.md`. Task ledger: `docs/implementation/runbook-roadmap-2026-12/ledger.json`.

<!-- orcher:status:start -->
## Orchestration status

_Maintained by orcher — do not edit this block by hand._

- **Run:** `runbook-roadmap-2026-12` — status **running**
- **Plan:** `docs/implementation/runbook-roadmap-2026-12/plan.md` on branch `plan/runbook-roadmap-2026-12`
- **Progress:** 0/25 tasks done; current: T1: A1: Incident-level verification dedup [todo, stage pending]
- **Sessions:** 0; no-progress streak 0; false completions 0
- **Updated:** 2026-12-17T23:04:22+00:00

| Task | Title | Status | Issue | PR | Merge |
| --- | --- | --- | --- | --- | --- |
| T1 | A1: Incident-level verification dedup | todo |  |  |  |
| T2 | A2: Rule-quality lint in `_gate_item` | todo |  |  |  |
| T3 | A3a: Entry IDs in injected learned chunk | todo |  |  |  |
| T4 | A3b: `entries_applied` on `finish_*` tools; precise failure blame | todo |  |  |  |
| T5 | A4: Entry `ha_version` + 90-day decay | todo |  |  |  |
| T6 | A5: Export `registered_tools.json` from Pueo CI | todo |  |  |  |
| T7 | B1: Import 34 signatured local seeds into pueo-kb | todo |  |  |  |
| T8 | B2: pueo-kb CI structural lint | todo |  |  |  |
| T9 | B3: Ingester signature metadata + bundled snapshot fallback | todo |  |  |  |
| T10 | C1: pueo-kb atomic entry format + evidence v2 + Wilson-LB promotion | todo |  |  |  |
| T11 | C2a: Contributor rewrite — new atomic format + `KB_CONTRIBUTE` config | todo |  |  |  |
| T12 | C2b: Security review gate + entity-ID anonymization verification + preview screen | todo |  |  |  |
| T13 | C3: Ingest community entries into `runbook_entries` | todo |  |  |  |
| T14 | C4: Gap federation → ranked pueo-kb issues | todo |  |  |  |
| T15 | D1: Replay regression evals from verified episodes | todo |  |  |  |
| T16 | D2: Contradiction detector + `contested` state | todo |  |  |  |
| T17 | D3: pueo-kb flag → issue automation with anonymized corrections | todo |  |  |  |
| T18 | D4: `/runbooks` entry-level health UI | todo |  |  |  |
| T19 | E1: Integration-profile runbooks (`integration:<domain>`, `traits:` front matter) | todo |  |  |  |
| T20 | E2: Transient log patterns → `seed_log_analysis.md` front matter | todo |  |  |  |
| T21 | E3: Notification classification → seed front matter | todo |  |  |  |
| T22 | E4-ADR: Write 'Runbook front matter: traits, evidence plans, decisions' ADR | todo |  |  |  |
| T23 | E4-impl: Deterministic collector dispatch from `evidence:` front matter | todo |  |  |  |
| T24 | F1: Structured `decisions:` tables in top-10 seeds + eval matrix | todo |  |  |  |
| T25 | F2: Gap → seed authoring workflow in pueo-kb CONTRIBUTING | todo |  |  |  |
<!-- orcher:status:end -->

## Session handoffs

_Each implementation session appends a dated entry below._
