---
name: project-runbook-roadmap-2026-12-plan
description: "Runbook roadmap (2026-12-17) — Phases A–F, 21 slices across pueo + pueo-kb; NOT STARTED; one slice per cleared session; full plan + findings inside"
metadata:
  node_type: memory
  type: project
  originSessionId: 324892fa-c88f-4bd1-ae3f-fde5491fde0e
  modified: 2026-12-17T21:28:53.140Z
---

**Status: NOT STARTED (adversarial review done 2026-12-17). No issues filed yet. The user will say which step comes first. See "Adversarial review" section below before starting A1.**

Goal: make runbooks (Pueo's most important feature) honest, federated through pueo-kb, and usable by small LLMs. See [[project-pueo-kb-state]] and [[project-pueo-state]].

## Session protocol (each slice runs in a fresh, short session)
1. Read only this file plus the code files named in the slice. Don't re-explore pueo-kb or the DB; the findings are below.
2. Follow CLAUDE.md: GitHub issue → branch `feat/<N>-<slug>` → tests → full CI gate → PR. Slices in pueo-kb use the pueo-kb repo (`/Users/andy/dl/2026-07-09_Pueo/pueo-kb`; tests: `pytest scripts/`).
3. When done: mark the slice in the tracker below (`Done (date, PR #)`), and update [[project-pueo-state]] and the MEMORY.md line for this plan.
4. Keep a slice to one PR. If it grows, split it here first (A3 and E4 are the likeliest to split).

## Decisions made
- C2 contribution default: **opt-in, `KB_CONTRIBUTE` default `off`**. setup.sh asks. `review` mode shows the exact anonymized payload, then opens the PR through `gh`. (The `auto` mode was dropped.)
- The first step after approval is not chosen yet. Ask the user before filing issues or starting work.
- **A1 migration (decided 2026-12-17):** Add `incident_key VARCHAR` column to `runbook_usage` via migration in both `ha_agent_advanced.py` and `ha_agent_sandbox_engine.py`. Dedup by `(signature, subject_key, DATE(created_at))`. Updates both schema-version tests.
- **E2 built-in floor (from review):** Must enumerate hard-coded floor patterns before E2 starts (safety invariant).
- **A5 added (from review):** New slice exporting `registered_tools.json` from Pueo CI — required before B2 can run tool-name lint.

## Slice tracker
| Slice | Repo | Summary | Status |
|---|---|---|---|
| A1 | pueo | Incident-level verification dedup (sig × subject_key × 24 h) in auto-validate + build_evidence; re-evaluate `repair:sensor:*` validated | TODO |
| A2 | pueo | `_gate_item` rule-quality lint (circular / absence-of-evidence / no observable) + one-shot re-lint | TODO |
| A3a | pueo | Entry IDs in injected learned chunk (no schema change, low risk) | TODO |
| A3b | pueo | `entries_applied` on finish_* tools; failure blame to applied entries (token ceiling! — check all registries) | TODO |
| A4 | pueo | Entry `ha_version` + 90-day decay triggered at rag-refresh step 9; MIGRATION both files + schema-version tests in test_core_agent.py + test_netalertx.py | TODO |
| A5 | pueo | Export `registered_tools.json` from Pueo CI (required before B2) | TODO |
| B1 | pueo-kb | Import 34 signatured local seeds with front matter; fix seed_ai_agent_ha front matter; resolve seed_security_notification; manifest carries signature+version | TODO |
| B2 | pueo-kb | CI structural lint: signature grammar, registered_tools.json, ha_command allowlist, front matter schema | TODO |
| B3 | pueo | Ingester writes signature metadata; `_fetch_signature_chunks` considers KB seeds (newer version wins); bundled snapshot fallback | TODO |
| C1 | pueo-kb | `entries/<family>/<sig>.yaml` + evidence v2 (per-entry distinct incidents) + Wilson-LB per-entry promotion | TODO |
| C2a | pueo | Contributor rewrite: new format + `KB_CONTRIBUTE` config triple + drop DEVELOPMENT_MODE gate | TODO |
| C2b | pueo | /security-review gate (must pass before PR) + preview screen (entity-ID anonymization verified) | TODO |
| C3 | pueo | Ingest community entries into runbook_entries (`source='community'`, lower authority), local verification reinforces/fails | TODO |
| C4 | both | Gap federation → pueo-kb ranked gap issues | TODO |
| D1 | pueo | Replay regression evals from verified episodes (`tests/integration/runbook_replay/`) | TODO |
| D2 | pueo | Contradiction detector + `contested` state | TODO |
| D3 | pueo-kb | Flag → issue automation with anonymized corrections | TODO |
| D4 | pueo | /runbooks entry-level health UI | TODO |
| E1 | pueo | Integration-profile runbooks (`integration:<domain>`, `traits:`) read by device_availability.py | TODO |
| E2 | pueo | `_TRANSIENT_LOG_PATTERNS` → seed_log_analysis front matter, unioned with a built-in floor | TODO |
| E3 | pueo | `_CLASSIFICATION_MAP` / iOS downgrade → notification seed front matter | TODO |
| E4-ADR | pueo | Write + merge "Runbook front matter: traits, evidence plans, decisions" ADR (required before E4-impl) | TODO |
| E4-impl | pueo | Deterministic collector dispatch from `evidence:` front matter; device-offline + sensor-stats first | TODO |
| F1 | pueo | Structured `decisions:` tables in the top-10 seeds + eval matrix by model size | TODO |
| F2 | pueo-kb | Gap → seed authoring workflow in CONTRIBUTING | TODO |

Recommended order (post-review): A1 → A2 → A3a → A3b → A4 → A5 → B1 → B2 → B3 → C1 → C2a → C2b → C3 → C4 → D1 → D2 → D3 → D4 → E1 → E2 → E3 → E4-ADR → E4-impl → F1 → F2.

A1 comes first because everything downstream needs honest counts. A5 must land before B2. E2 requires the built-in floor to be defined first (see Decisions). E4-ADR must merge before E4-impl.

---

# Full plan (copied from the plan file, 2026-12-17)


## Context
Runbooks are Pueo's main way of improving over time. They should let small local LLMs handle complex HA problems correctly, and pueo-kb should collect community contributions and feedback that make them better. This plan records:
- where runbooks stand on 2026-12-17
- how they are created, used, verified and shared
- what is broken or missing
- which hard-coded behaviour should become runbook knowledge
- a staged roadmap of issue-sized slices across `pueo` and `pueo-kb`

---

## 1. Current state (measured, not assumed)

**Pueo (local, live DB, last 30 days):**
- 1,036 non-chat sessions logged in `session_outcomes`. 929 were verified success (916 by a system verifier, 13 by the user), 5 failure, 54 unverified, 42 superseded.
- **872 of the 1,036 sessions have one signature (`repair:sensor:state_class_removed`).** They cover only **5 subjects** and ran over 5 days (Nov 17–22, the repair-loop bug). All 872 were marked success by the system, and that alone auto-validated `repair:sensor:*`. **The verification signal is inflated.**
- `runbook_entries`:
  - 106 `procedure` entries
  - 7 `decision_rule` entries; 2 are already retired, and 2 of the live ones are low quality:
    - circular: "when query_knowledge returns past successes, conclude…"
    - absence-of-evidence: "when read_logs returns nothing, conclude not caused by…"
  - 2 `pitfall` entries
  - 12 entries retired in total
- `agent_strategies`: 43 seeds, 1 validated, 18 candidates, 5 open gaps.
- 109 `agent_memory` instance facts.
- **0 contributions ever.** `kb_pr_url` is NULL everywhere.
- 34 local `seed_*.md` files carry a `signature:`. 14 `task_*.md` prompts plus `agent_core.md` hold the method, and `TestPromptNoVerdictRules` guards that they contain no verdict rules.

**pueo-kb (AndysWorth/pueo-kb, main c7ad80b):**
- 11 runbook files, all seeds. `MANIFEST.json` lists only 10 of them, with `signature: null`.
- `seed_ai_agent_ha.md` has no front matter, so it is missing from the manifest.
- 9 of the 10 overlapping seeds differ from Pueo's local copies.
- `seed_security_notification.md` exists only in the KB.
- 0 evidence files, 0 gaps, 0 community PRs.
- CI: validate PR, rebuild manifest.
- Promotion rule: ≥3 successes and ≥2 instances → validated; **any failure → flagged**.

## 2. How runbooks work today

**Creation**
- **Seeds:** human-written `prompts/seed_*.md`, one per symptom, keyed by a signature such as `repair:*:restart_required`. `strategy_seeder.py` loads them into `agent_strategies` and Chroma at startup and at RAG refresh. Registry tests catch dead seeds and command-allowlist violations.
- **Learned entries:** every non-chat session writes a `session_outcomes` row with its distillation payload stashed. Two lanes then run:
  - **Procedural lane** (no LLM): tool-misuse lessons go to `procedure` entries after any conclusive session.
  - **Verdict lane** (LLM): runs only after explicit verification. It returns a `DistilledDelta` of decision rules, pitfalls and instance facts. Each item is gated for:
    - grounding in the trace
    - ≥60% overlap with the seed
    - version strings under a wildcard seed
    - names of unregistered tools

  Surviving items become atomic entries. Near-duplicates are reinforced rather than rewritten. Entries that mention no subject token are promoted to the family pattern (`update:addon:*`).

**Use**
- The session signature drives `_fetch_signature_chunks`. It injects the most specific matching seed as `[RUNBOOK FOR THIS EXACT SYMPTOM]`, plus the learned entries for the exact signature and its family pattern (1,200 tokens each), plus a `[PROCEDURE NOTES]` chunk and `[INSTANCE FACT]` items.
- The agent can call `query_knowledge` for more. It uses hybrid ranking weighted by authority, and drops strategies from other signature families.

**Verification → evolution**
- System verifiers:
  - repair reconcile
  - update result
  - card executors
  - prediction checks (`judge_prediction`)
- User verification: the "Pueo was right" / "got this wrong" buttons and the daily digest card.
- A failure with a correction increments `failure_count` on the entries the session was shown, and retires an entry once failures ≥ successes + 1.
- A candidate becomes validated after `RUNBOOK_VALIDATE_MIN_SUCCESSES` verified successes.

**Federation (designed, never exercised)**
- **Contribute:** `/runbooks/contribute`, only when `DEVELOPMENT_MODE` is on, using `gh`. It renders each candidate or validated runbook's *approach text* into `runbooks/rb_<sha(sig)>.md`, anonymizes it, and adds `evidence/<instance>.json` from `runbook_usage` plus a gap YAML. All of this goes in one PR.
- **Ingest:** at RAG refresh, `run_kb_sync` fetches `MANIFEST.json` and embeds the relevant entries into Chroma. Validated and seed entries get authority 0.70, candidates 0.45, and flagged entries are skipped.

## 3. Gaps and defects found

| # | Problem | Effect |
|---|---|---|
| G1 | Verification counts sessions, not incidents (872 for 5 sensors) | Inflated success counts auto-validate runbooks and would also flood federated evidence |
| G2 | The gate has no rule-quality check: circular rules (cites `query_knowledge`) and absence-of-evidence verdicts get through | Bad rules reach small models labelled as authoritative |
| G3 | A failure is blamed on every entry *shown*, not the ones *applied* | Correct rules get retired and the wrong one survives |
| G4 | Contribution needs dev mode + `gh` and sends rendered prose keyed by sha(sig), so a second instance's PR overwrites the first | Federation cannot work across instances, and nothing has ever been contributed |
| G5 | The evidence file uses `kb_id = sha(signature)`, while KB seeds use slug ids | Usage of a seed can never be counted toward the KB copy |
| G6 | Ingested KB runbooks carry no `signature` metadata and are never written to `runbook_entries` | They only arrive through semantic search, never as exact-symptom runbooks, and local verification can't reinforce or retire them |
| G7 | KB seeds are stale or divergent (9 of 10), 25+ local seeds are missing from the KB, and one KB file has no front matter | The KB is not the source of truth |
| G8 | KB promotion: one failure → flagged, and the rule works on whole runbooks | A single noisy instance blocks a good runbook, and one bad entry poisons the rest |
| G9 | No regression test of a seed against real past episodes | A seed edit or a model change can silently make verdicts worse |
| G10 | No staleness or HA-version decay on learned entries | Advice that was right for an old HA version lingers |
| G11 | Gaps stay local, nobody aggregates them, and nothing ranks which seed to write next | Coverage grows only when the maintainer notices |

## 4. Hard-coded behaviour that should become runbook knowledge

**Rule:** runbooks hold *domain knowledge and judgment*. Code holds *safety, parsing and HA protocol facts*. Community content may **tighten** safety but must never loosen it.

**Convert (knowledge that varies by integration or HA version, and that the community can improve):**

| Now in code | Location | Convert to |
|---|---|---|
| Transient log patterns (DNS, timeouts, 502–504) that skip triage | `agents/ha_log_monitor.py` `_TRANSIENT_LOG_PATTERNS` | A machine-readable `transient_patterns:` block in `seed_log_analysis.md` front matter, unioned with a built-in floor. The recurrence escalation stays as the safety net |
| Notification category and severity map, plus the iOS companion downgrade | `agents/ha_notification_manager.py` `_CLASSIFICATION_MAP`, `_is_ios_ha_companion` | Front matter on `seed_notification_*` (`classification:`) |
| Device behaviour traits: TVs and media players sleep when off; push-only devices; LIFX has one config entry per device; twin power-off states; routine-escalation thresholds | `utils/ha/device_availability.py` (`_TWIN_POWER_OFF_STATES`, `_routine_escalation_threshold`) and seed prose | **Integration-profile runbooks** (`integration:<domain>`) with a `traits:` front matter block that both code and prompt read. This is the most valuable community knowledge, because no single install sees every integration |
| Per-integration quirks scattered in prose seeds (LIFX, NOAA, ai_agent_ha) and code (`_SSH_TRANSPORT_SLUGS`) | various | The same integration-profile runbooks |
| Evidence-gathering recipes written in Python per session type | `sensor_stats_evidence.build_*`, `build_presence_context`, `build_bc_evidence` | **Evidence plans**: a runbook front matter `evidence:` list naming registered read-only collectors and argument templates. Pueo runs them deterministically before the first LLM call, so a small model only has to judge. The Python collectors remain; the runbook only picks and orders them |
| Hint → action mapping (`metadata_stale` → update stored unit) | split between `stats_diagnosis_hint` and the seed | Leave the hint computation in code. The action table goes in a structured seed `decisions:` block |

**Keep in code (never runbook-controlled):**
- `service_policy`, `_HA_COMMAND_RISK`/allowlist, `AutonomyGate`, the backup-before-write chain, `ReadOnlySSHClient` patterns
- signature functions, `CRITICAL_LOG_PATTERN` (volume pre-filter), host-health thresholds (config), the lovelace benign structural rules (HA protocol facts)
- `pueo_dependencies` (tested against Pueo's own code), release-note parsers, update ordering enforcement (the seed explains it, code enforces it)

## 5. Recognising and fixing errors in runbooks
1. **Honest signal:** count *distinct incidents* (subject_key × outcome window), not sessions. Weight user verification and prediction checks above reconcile-style system verification.
2. **Quality lint at write time** (`_gate_item`), rejecting:
   - rules whose evidence step is `query_knowledge` or `remember` (circular)
   - "no X → conclude not Y" verdicts that lack a positive observation (absence of evidence)
   - conclusions that never mention an observable

   Re-lint the existing entries once.
3. **Precise blame:** `finish_*` tools take an optional `entries_applied: [id]`. Failure counts go only to the applied entries, falling back to the shown ones. Track `rules_applied` vs `rules_shown` per entry.
4. **Contradiction detection:** when a new entry reaches the opposite conclusion from a live entry on the same evidence tokens, hold both as `contested` and raise a review item; don't retire either automatically.
5. **Decay and version scope:** entries carry the `ha_version` they were learned on. Rank drops for entries not reinforced in 90 days. Entries are auto-flagged when they mention APIs in the deprecated table (`ha_best_practices`).
6. **Replay regression evals:** each verified episode becomes a fixture (`debug_episodes` → `tests/integration/runbook_replay/`). On a seed change or model change, re-run the final judgment step with mocked tool outputs and compare the verdict.
7. **Community statistics:** pueo-kb uses the Wilson lower bound on per-entry success rate, with distinct-instance and distinct-incident minimums. Failures past a ratio flag the entry and open a review issue carrying the anonymized corrections.
8. **Human loop:** `/runbooks` shows entry health (why an entry was retired, contested entries, review-before-contribute). The pueo-kb maintainer resolves flags through issues.

## 6. Generating, generalising and evolving runbooks
- **Unit of knowledge = the atomic entry**, everywhere including federation. Each entry gets a stable id: sha256 of the normalized text plus the signature pattern. Then contributions from many instances *merge by id*, with reinforcing counts, instead of overwriting prose.
- **Generalisation ladder:** subject (`update:addon:tailscale`) → family (`update:addon:*`, ADR 052) → integration profile (`integration:<domain>`) → method prompt. Promote across instances: the same entry, or a near-duplicate, appearing for ≥2 subjects on ≥2 instances becomes a family entry in pueo-kb.
- **Seeds as the curated top layer:**
  - Community-validated entries that stay stable for a release are proposed for merge into the seed by a maintainer PR, which may be drafted by an LLM and is always reviewed by a human.
  - The seed's version bumps.
  - The absorbed entries retire under `promoted_to=seed`.
- **Gap-driven authoring:**
  - Aggregated gaps across instances, ranked by frequency × severity, become pueo-kb issues ("write a seed for X").
  - A dev-mode Claude pass drafts the seed from the verified traces.
  - The replay eval must pass before merge.
- **Small-model readiness:** seeds move from prose to a structured skeleton made of:
  - `evidence:` (deterministic pre-fetch)
  - `decisions:` (an observable → outcome table)
  - prose for nuance

  An eval matrix runs per model size (e.g. 4B/8B/14B) to show which runbooks a small model can follow.

---

## 7. Roadmap (each slice = one GitHub issue + PR, per CLAUDE.md procedure)

**Phase A: Fix the learning signal (pueo). Do this first: everything downstream depends on honest counts.**
- **A1** Incident-level verification:
  - dedup `runbook_usage` and session counts by (signature, subject_key, 24 h) in `_auto_validate_if_eligible` and `build_evidence`
  - re-evaluate the validated `repair:sensor:*` runbook

  Files: `utils/knowledge/runbook_distiller.py`, `kb_contributor.py`, `kb_meta_analyzer.py`.
- **A2** Rule-quality lint in `_gate_item` (circular, absence-of-evidence, no observable), plus a one-shot re-lint of the existing entries. `runbook_distiller.py`.
- **A3** Entry-level attribution:
  - optional `entries_applied` on `finish_*` tools; failure blame goes to applied entries
  - entry ids shown in the injected learned chunk

  Watch the schema token ceiling (`test_registry_schema_token_budget`). Files: `tool_registry.py`, `tool_executor.py`, `agent_loop.py`, `runbook_distiller.py`.
- **A4** Entry `ha_version` + 90-day decay in the ranking. **Migration V-next** (both migration files, schema-version tests).

**Phase B: Make pueo-kb the source of truth for seeds.**
- **B1** (pueo-kb)
  - Import all 34 signatured local seeds with front matter (`signature`, `version`, `tags`, `integrations`).
  - Fix the `seed_ai_agent_ha.md` front matter.
  - Merge or retire `seed_security_notification.md`.
  - The manifest carries `signature` and `version`.
- **B2** (pueo-kb CI) Structural lint:
  - signature grammar
  - tool names checked against `registered_tools.json`, which Pueo exports in CI
  - the `run_ha_command` allowlist (port `TestPromptCommandAllowlist`)
  - front matter schema
- **B3** (pueo) Ingester:
  - writes signature metadata
  - `_fetch_signature_chunks` considers KB seeds; a newer KB `version` beats the bundled copy
  - Pueo ships a bundled seed snapshot as the offline fallback

  Fixes G5–G7. Files: `kb_ingester.py`, `strategy_seeder.py`, `agent_loop.py`.

**Phase C: Federate atomic entries.**
- **C1** (pueo-kb)
  - `entries/<family>/<signature>.yaml` schema (stable entry id, kind, text, tool, ha_version)
  - `evidence/<instance>.json` v2: per-entry distinct-incident successes and failures
  - `build_manifest.py` aggregates and promotes per entry: Wilson LB, ≥2 instances, ≥3 incidents. Replaces "any failure → flagged"
- **C2** (pueo) Contributor rewrite:
  - exports entries plus evidence v2; never instance facts or chat
  - new config key `KB_CONTRIBUTE: off|review` (config.py + config.yaml.default + setup.sh). **Decided: opt-in, default `off`.** setup.sh asks. In `review` mode the user sees the exact anonymized payload before clicking to open the PR through `gh`
  - drop the `DEVELOPMENT_MODE` gate
  - a review screen shows the exact anonymized payload
- **C3** (pueo) Ingest community entries into `runbook_entries` with `source='community'`. Authority sits below local validated. Local verification reinforces or fails them, and local failure feeds back through evidence.
- **C4** Gap federation: anonymized gap summaries feed `gaps/`. pueo-kb CI ranks them and opens or updates issues.
- **Security review required for C2–C4:** credential handling via `gh`, external HTTP, anonymization of outbound content.

**Phase D: Error-detection loop.**
- **D1** Replay regression evals from verified episodes (`tests/integration/runbook_replay/`). Run them locally on seed changes, and add a pueo-kb workflow hook for the structural part.
- **D2** Contradiction detector, `contested` state, review items on `/runbooks`.
- **D3** pueo-kb flag → issue automation with the anonymized corrections, and a maintainer resolve flow.
- **D4** `/runbooks` entry-level health UI (attribution, retirement reason, contested, contribution preview).

**Phase E: Convert hard-coded knowledge (section 4).**
- **E1** Integration-profile runbooks (`integration:<domain>`, `traits:` front matter), read by `device_availability.py`. Seeds for LIFX, Cast, DLNA, androidtv, Sonos and WiZ come first, using the live recurrence data.
- **E2** Transient log patterns → `seed_log_analysis.md` front matter, unioned with a built-in floor.
- **E3** Notification classification → seed front matter.
- **E4** Runbook evidence plans (`evidence:` front matter → deterministic collector dispatch before the first LLM call). Start with device-offline and sensor-stats. ADR required.

**Phase F: Small-model enablement and authoring.**
- **F1** Structured `decisions:` tables in the top 10 seeds by session volume. An eval matrix across model sizes (`run-evals`) runs per runbook.
- **F2** Gap → seed authoring workflow (dev-mode Claude draft + replay eval gate + human merge), documented in pueo-kb CONTRIBUTING.

**ADRs:**
- new ADR "Federated atomic entries" (supersedes parts of ADR 039)
- new ADR "Runbook front matter: traits, evidence plans, decisions"
- amend ADR 051 (attribution, lint, decay)

`docs/runbook-lifecycle.md` gets updated per slice.

**Next step after approval:** the user will choose it (filing issues, starting A1, or something else). Nothing is implemented until then.

## 8. Verification (updated post-review)
- **A1:** `SELECT COUNT(*) FROM runbook_usage WHERE sig LIKE 'repair:sensor:%' AND verification='success'` >> `SELECT COUNT(DISTINCT subject_key || '|' || DATE(created_at)) ...` by ≥10×. `repair:sensor:*` strategy `runbook_state = 'candidate'` after restart. Unit tests on the dedup helper. (Note: DB now has 7 distinct subject_keys, not 5; use query not hardcoded number.)
- **A2:** `pytest tests/test_runbook_distiller.py::TestGateItem` with fixtures: absence-of-evidence text (`a85faa6e` text) → rejected; circular text ("query_knowledge returns past...") → rejected. Re-lint logs exactly those two entries as rejected.
- **A3a:** Debug episode's injected `[LEARNED RUNBOOK]` chunk contains `entry_id:` lines.
- **A3b:** `test_registry_schema_token_budget` passes after adding `entries_applied` to finish_repair. Failure blame test: mock entries_applied=[id1], verify only id1 failure_count increments.
- **A4:** `PRAGMA table_info(runbook_entries)` returns `ha_version`. Schema version assertions in `test_core_agent.py` TestAdvancedDB + TestSandboxDB and `test_netalertx.py` updated and passing.
- **A5:** `.github/workflows/test.yml` exports `registered_tools.json` as artifact. File contains all tool names from `build_ha_tool_registry()`.
- **B/C:** `pytest scripts/` in pueo-kb. E2E dry run: contribute with `KB_CONTRIBUTE=review` to a fork, `run_kb_sync` against fork, inspect debug episode injected knowledge block for exact-signature chunk.
- **D1:** Replay verified `device:offline:lifx` episode; verdict matches. Seed edit removing reload rule → test fails.
- **E1:** LIFX offline episode logs `traits_read_from_runbook: integration:lifx`. Existing device-availability tests unchanged.
- Every PR: full CI gate (black, flake8, mypy, bandit, pytest --cov ≥90).

---

## Adversarial review (2026-12-17)

**Blockers** (must resolve before the named slice starts):

| ID | Slice | Finding |
|---|---|---|
| F01 | A1 | Dedup logic may require a schema change to `runbook_usage` (new `incident_key` column). Decide before filing the issue: column vs. in-query GROUP BY. |
| F03 | A2 | `_gate_item` does **not** call `_is_self_referential_rule` or catch "returns no records" absence-of-evidence. The bad entry `a85faa6e` exists in the live DB today and would not be caught. A2 must add both checks to `_gate_item` explicitly. |
| F06 | B2 | `registered_tools.json` does not exist. B2's tool-name lint is a no-op until A5 (new slice) exports it from Pueo CI. |
| F10 | E2 | Built-in hard-coded floor patterns not defined. Must be enumerated before E2 starts. A bad community contribution could suppress real HA errors up to LOG_RECURRENCE_THRESHOLD times. |

**High** (address in the slice's issue before implementation):

| ID | Slice | Finding |
|---|---|---|
| F04 | A3 | Scope too large: touches 4 files + 15+ finish_* tools. Split into A3a (entry IDs in chunk) and A3b (entries_applied on tools). |
| F07 | B3 | Bundled seed snapshot needs: location (`prompts/kb_snapshot/`), staleness strategy, path in `paths.py`. |
| F08 | C1 | No backward-compat plan for older Pueo instances ingesting new pueo-kb manifest format. Add `manifest_version` field + ingester version check. |
| F09 | C1 | Entry ID normalization algorithm must be frozen and tested (sha256 of normalized text). Any normalization change loses all reinforcement data. |
| F11 | E3 | "SECURITY" category and its trigger patterns must remain hard-coded regardless of seed (same approach as E2 floor). |
| F12 | D1 | Ollama inference is non-deterministic across model reloads. Use existing `evals/run_evals.py` harness with threshold or mark tests `@pytest.mark.flaky`. |
| F14 | C2 | Entity IDs (e.g. `sensor.living_room_temperature`) may not be anonymized in `runbook_entries.text`. Verify anonymizer coverage before C2 goes to review mode. Add to security review scope. |
| F15 | A4 | File list must include `ha_agent_advanced.py`, `ha_agent_sandbox_engine.py`, `tests/test_core_agent.py`, `tests/test_netalertx.py` (schema-version assertions). |
| F16 | A4 | Decay trigger not specified. Use `run_rag_refresh` step 9 (synchronous DB update). Document in `docs/runbook-lifecycle.md`. |
| F18 | C2 | `/security-review` must be a **gate before the PR is opened**, not an afterthought. Split into C2a (implementation) and C2b (security review + preview screen). |

**Medium / Low:**

- F02 (A1): Acceptance criterion "5 distinct subjects" is stale (DB now has 7). Use a ratio query.
- F05 (A3): Decide whether `entries_applied` persists to `session_outcomes` (migration) or is in-flight only.
- F13 (A1): Filter chat sessions from dedup: `JOIN session_outcomes WHERE session_type != 'chat'`.
- F17 (plan-wide): `key-patterns.md` at 37,979/38,000 chars. E4's new patterns will breach the cap. Plan a trim or cap-raise before E4.
- F19 (B1): Decide what to do with `seed_security_notification.md` (KB-only) before touching files.
- F20 (A1): Add ops step: restart Pueo after merge, verify `/runbooks` shows `repair:sensor:*` as candidate.

**Revised slice order:** A1 → A2 → A3a → A3b → A4 → A5 → B1 → B2 → B3 → C1 → C2a → C2b → C3 → C4 → D1 → D2 → D3 → D4 → E1 → E2 → E3 → E4-ADR → E4-impl → F1 → F2

**Top 5 pre-A1 actions:**
1. Decide A1 migration question (F01) in the issue.
2. Confirm A2 will add `_is_self_referential_rule` to `_gate_item` and broaden `_NEGATIVE_SEARCH_RE` (F03).
3. Add A5 to slice tracker (done above) and ensure it lands before B2 (F06).
4. Write down the E2 built-in floor patterns in the E2 issue before starting (F10).
5. Update A1 acceptance criterion to use a ratio query, not "= 5" (F02).
