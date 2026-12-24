# <img src="web/static/nav_32.png" alt="pueo" height="32" valign="middle"> pueo

[![CI](https://github.com/AndysWorth/pueo/actions/workflows/test.yml/badge.svg)](https://github.com/AndysWorth/pueo/actions/workflows/test.yml)
[![codecov](https://codecov.io/gh/AndysWorth/pueo/graph/badge.svg)](https://codecov.io/gh/AndysWorth/pueo)

A vigilant, self-healing agentic AI system designed to monitor, maintain, and repair Home Assistant instances. 

`pueo` runs primarily on-device. By default, all LLM inference is local via Ollama with zero cloud API calls. Cloud providers (Anthropic Claude) are supported as an opt-in mode (`LLM_PROVIDER=cloud` or `=both`) for escalation or as the primary backend.

---

## Goals

Pueo is built around four design principles:

- **Safety first** — no write touches your live HA configuration without a confirmed backup snapshot. Every repair is sandbox-tested before it goes to production.
- **Privacy by default** — all inference runs locally via Ollama. Zero cloud API calls during active monitoring or repair cycles unless you explicitly opt in to cloud escalation.
- **Autonomous healing** — Pueo monitors, diagnoses, and repairs HA incidents without requiring your attention for routine issues.
- **Transparent operation** — you can always see what Pueo has done and what it is currently thinking. The event timeline is a complete audit log; the Chat tab shows Pueo's reasoning step-by-step — including a live trace of every tool call — so you can follow along, spot mistakes, and give additional guidance before Pueo acts. All diagnostic and repair sessions follow a structured 6-phase investigation cycle: retrieve context → form hypothesis → gather evidence → confirm root cause → act → report.

---

## 🚀 Core Features

*   **Vigilant Monitoring:** Streams live HA logs via `ha core logs --follow` over SSH and triages entries with a local AI model.
*   **Adaptive Diagnostics:** Fetches and analyses `configuration.yaml` using an iterative tool-calling agent loop — the model reads config sections, follows `!include` directives, runs `ha core check`, and queries the local knowledge base until it has enough evidence to form a confident diagnosis. All diagnostic modes (`diagnose`, `repair`, `netalertx-diagnose`, `netalertx-setup`, `update-check`) use the same adaptive loop.
*   **Self-Healing Actions:** Sandbox-tests proposed fixes before writing to production; always creates a native HA backup snapshot first.
*   **Active Dashboard:** Review and approve pending repair actions in-browser; real-time loop health, event timeline, resource gauges, and configuration editor served at `http://127.0.0.1:8080`. `setup.sh` can add it to the HA sidebar so it is one click away from any HA screen.
*   **Ask Pueo:** A Chat tab in the dashboard lets you talk directly to the agent — query live HA state, read Pueo's own logs, store persistent notes that survive restarts, and extend Pueo's capabilities by proposing new tools through a sandboxed code review flow.
*   **Personalized Update Analysis:** When HA Core, OS, or Apps updates are available, Pueo reads your actual `configuration.yaml` and integration list to identify which breaking changes affect *your* installation — not just what changed in general.
*   **Local RAG Knowledge Base:** HA release notes, HACS changelogs, integration docs, developer docs, concept pages, best-practice skills, runbooks (`strategies`), and past repair episodes (`repair_history`) are embedded locally in eight ChromaDB collections via `nomic-embed-text`. Every agent session begins by querying this knowledge base before forming a hypothesis — no internet access required.
*   **Privacy-First:** By default all inference runs on a local Ollama instance — zero cloud API calls during monitoring or repair cycles. Cloud (Anthropic Claude) is strictly opt-in via `LLM_PROVIDER`.

---

## 🛠️ Quick Start

### 1. Prerequisites
*   Home Assistant OS with the **Terminal & SSH** App installed (`Settings → Apps → Terminal & SSH`).
    Set `port: 22`, add your public key under `authorized_keys`, and start the App.
*   [Ollama](https://ollama.com) installed and running locally (macOS Apple Silicon recommended).
*   Python 3.14 available — either via [Homebrew](https://brew.sh) (`brew install python@3.14`) or [pyenv](https://github.com/pyenv/pyenv).

> **Passphrase-protected SSH keys:** Pueo uses `asyncssh` and cannot prompt for a passphrase interactively. Store your key's passphrase in the macOS keychain before running Pueo:
> ```bash
> ssh-add --apple-use-keychain ~/.ssh/id_ed25519
> ```
> macOS empties the agent on every reboot. `pueo start` reloads the key from the keychain for you. If you run `python main.py` directly or through launchd, run `ssh-add --apple-load-keychain` first; a running Pueo recovers on its next retry (within about 5 minutes).
>
> `setup.sh` will remind you if the agent is not active or the key is not loaded.

### 2. Installation & Configuration
Clone the repository and run the setup script:
```bash
git clone https://github.com/AndysWorth/pueo
cd pueo
./setup.sh
```

`setup.sh` is idempotent — safe to re-run at any time. It first asks how you want to run Pueo — macOS, Docker, or both — and configures everything accordingly: installs dependencies, detects your hardware and recommends an Ollama model, generates an SSH key if needed, writes `config.yaml`, and for Docker generates a configured `docker-compose.yml` with the correct SSH key mount. For a detailed walkthrough of every prompt — credentials to gather, LLM provider options, autonomy levels, notifier setup, and NetAlertX configuration — see **[docs/setup-guide.md](docs/setup-guide.md)**.

Run `./setup.sh --clean` to wipe all generated files and start from scratch, or `./setup.sh --reset` to do the same while preserving `config.yaml` so you don't need to re-answer setup questions. A reference template is in `config.yaml.default`.

### 3. Running the Agent

#### Starting Pueo
```bash
pueo
```

`setup.sh` installs a `pueo` command at `/usr/local/bin/pueo`. This is the recommended way
to start the supervisor — it resolves its own path (works from anywhere, no `cd` required),
checks for an already-running instance, and launches in the background so your terminal stays
free. Logs go to `~/Library/Logs/Pueo/pueo.log`.

```bash
tail -f ~/Library/Logs/Pueo/pueo.log   # follow the live log
```

If the symlink install failed (check `setup.sh` output), you can start manually:

```bash
cd /path/to/pueo
source .venv/bin/activate
python main.py  # equivalent to: pueo
```

#### What the supervisor starts

`pueo` (no flags) is the default supervisor mode. It starts all monitoring loops
(HA log tail, resource polling, update checks, notification polling, NetAlertX) and the
dashboard in a single supervised process. The dashboard is available at
`http://127.0.0.1:8080`. Crashed loops restart automatically with exponential backoff.

`setup.sh` can install Pueo as a macOS launchd service (auto-start at login, auto-restart
on crash) — choose the option when prompted, or run `pueo --mode install-service`
afterwards. Once installed, use `stop-service` / `start-service` / `restart-service` to
control the daemon without touching `launchctl` directly.

#### Individual modes
```bash
# Daemons (single-loop, no dashboard)
pueo --mode monitor             # live SSH log tail with AI triage
pueo --mode dashboard           # web dashboard only (passive — no loops)

# One-shot diagnostics
pueo --mode diagnose            # config fetch and analysis
pueo --mode advanced            # diagnose + SQLite memory + backup triggering
pueo --mode repair              # full sandbox-test-then-atomic-swap repair cycle
pueo --mode netalertx-diagnose  # NetAlertX health check and optional heal
pueo --mode update-check        # check for available HA Core/OS/add-on updates
pueo --mode notifications       # triage HA persistent notifications
pueo --mode backup-status       # print backup inventory table
pueo --mode audit               # self-diagnostics gap report (saved to audits/) [deprecated]

# Setup and maintenance
pueo --mode netalertx-setup     # install and configure NetAlertX on HA
pueo --mode netalertx-uninstall # remove NetAlertX from HA
pueo --mode netalertx-docker-setup      # install NetAlertX in Docker instead of HA
pueo --mode netalertx-docker-uninstall  # remove the Docker NetAlertX install
pueo --mode netalertx-switch    # switch NetAlertX between HA and Docker
pueo --mode netalertx           # monitor NetAlertX logs continuously (daemon)
pueo --mode rag-refresh         # refresh the local RAG knowledge base (see below)
pueo --mode install-service     # install as macOS launchd service
pueo --mode stop-service        # stop the launchd service (stays stopped until start-service)
pueo --mode start-service       # re-enable and start the launchd service
pueo --mode restart-service     # bounce the service; launchd KeepAlive restarts it immediately

# Development and debugging
pueo --mode replay-episode --episode-id <UUID>          # replay a recorded agent loop episode deterministically
pueo --mode replay-episode --episode-id <UUID> --fresh  # re-run with live LLM/tools (stores a new episode)
pueo --mode export-episodes                             # export all repair episodes as anonymized YAML
pueo --mode export-episodes --since 2026-09-01          # export episodes on or after a date
```

> **One-shot modes and the dashboard:** The one-shot diagnostic modes (`diagnose`, `repair`, `update-check`, `notifications`, `netalertx-diagnose`, `backup-status`) are designed to run while Pueo is already running normally. Any approval cards they generate are picked up and displayed by the already-running dashboard in real time. If Pueo is not running when you fire a one-shot mode, the cards are written to the watch directory but won't appear in the dashboard until Pueo starts. (`--mode audit` is deprecated — use the Overview, Resources, and Backups tabs instead.)
>
> **`replay-episode` and `export-episodes`** are developer/debugging tools, not operational one-shots — they don't generate dashboard cards. `replay-episode` requires `--episode-id`; see the **Episode Replay** section below.

---

### Autonomy levels

`agent.autonomy_level` in `config.yaml` controls how much Pueo acts without asking:

| Level | Name | What Pueo does automatically | What still needs your approval |
|---|---|---|---|
| 0 | report-only | Nothing — silent observation | Everything (no cards sent) |
| 1 | suggest | Nothing | Everything (approval card for every action) |
| 2 | guided | LOW-risk actions (read-only, name locks) | MEDIUM / HIGH / CRITICAL |
| 3 | autonomous | LOW / MEDIUM / HIGH risk actions | CRITICAL (Core + OS updates) |
| 4 | full-autonomous | All actions when LLM confidence ≥ threshold | CRITICAL if confidence < threshold |

**Risk tiers in practice:**
- **LOW** — read-only calls, device name locks
- **MEDIUM** — non-production config writes, NetAlertX app.conf
- **HIGH** — production HA config write, add-on restart, `ha core restart`
- **CRITICAL** — removing top-level config blocks, Core/OS updates, actions without a backup slug

At level 4, Pueo auto-applies Core and OS updates only when the LLM analysis returns `safe_to_update=True` **and** a confidence score ≥ `agent.auto_apply_confidence_threshold` (default `0.85`). If confidence is below the threshold, a normal approval card is sent.

> ⚠️ **Upgrading from a previous version?** If your `config.yaml` has `autonomy_level: 2`, it will now mean **guided** (auto-executes LOW-risk actions) instead of the old **suggest** (approve everything). Set `autonomy_level: 1` to restore the original behavior.

---

## 🗂️ Runtime Data & Paths

All mutable state lives outside the repo in macOS platform directories:

| Directory | Contents |
|---|---|
| `~/Library/Application Support/Pueo/` | DB, HITL cards, backups, archives, ChromaDB, registered tools |
| `~/Library/Caches/Pueo/` | HA release notes, HACS changelogs, ha_source, ha_concepts, ha_skills |
| `~/Library/Logs/Pueo/` | pueo.log, pueo-stderr.log |
| `~/.config/pueo/` | config.yaml |

Override any directory with environment variables: `PUEO_DATA_DIR`, `PUEO_STATE_DIR`, `PUEO_CACHE_DIR`, `PUEO_LOG_DIR`, `PUEO_CONFIG_DIR`.

---

Pass `--config /path/to/config.yaml` if your config file is not in the default location:
```bash
pueo --mode diagnose --config /path/to/config.yaml
pueo --config /path/to/config.yaml   # supervisor with custom config
```

---

## 📚 Local RAG Knowledge Base

Pueo maintains a local vector database (ChromaDB) seeded with context the repair agent can
query during active sessions — no internet access needed during monitoring or repair cycles.

**What gets embedded:**
- **HA Core release notes** — the breaking-changes section from each version's GitHub release,
  so the agent can flag when a config key was deprecated or a service call was renamed
- **HACS component changelogs** — fetched for each HACS integration installed on your HA instance
- **HA integration docs** — official documentation pages for your active integrations, scraped
  from the Home Assistant docs site
- **HA developer docs and concepts** — architecture, entity model, config flows, Supervisor,
  WebSocket and REST API pages from `developers.home-assistant.io` and the HA docs site
- **HA best-practice skills** — reference files from the [homeassistant-ai/skills](https://github.com/homeassistant-ai/skills) repo (deprecated API tables, YAML guidelines, dashboard patterns, template guidelines) embedded into an `ha_best_practices` collection — authority score 0.9, labelled `[BEST PRACTICE]` in agent context. Generative and repair agents use these to avoid deprecated service calls and config patterns automatically.
- **Runbooks** — human-curated seed runbooks plus candidate and gap runbooks saved by the agent
  (via the `save_runbook` tool) to a `strategies` collection, recalled automatically in future
  sessions so Pueo improves as it encounters more failure patterns
- **Past repairs** — completed repair episodes are embedded into a `repair_history` collection
  at each refresh, so similar earlier incidents appear as context before the first LLM call

Collections: `ha_release_notes`, `hacs_changelogs`, `ha_integration_docs`, `ha_concepts`,
`ha_developer_docs`, `ha_best_practices`, `strategies`, `repair_history`. Results are ranked by
hybrid BM25 + cosine retrieval weighted by source authority.

**How the agent uses it:**
`query_knowledge` is the first tool called in every repair, diagnostic, and chat session —
surfacing relevant breaking changes, integration notes, runbooks, and past repairs before the model
forms its first hypothesis. Context is retrieved on-demand rather than prepended wholesale,
so the token budget is spent on useful evidence rather than noise.

**Refreshing the knowledge base:**
`setup.sh` installs a weekly `launchd` job that runs `--mode rag-refresh` automatically.
To refresh on demand:

```bash
pueo --mode rag-refresh
```

Embedded data is stored in `~/Library/Application Support/Pueo/chromadb/`. The embeddings use
`nomic-embed-text` running locally via Ollama — zero WAN traffic after the initial scrape.

Investigation runbooks are pooled in the community [pueo-kb](https://github.com/AndysWorth/pueo-kb) library and ingested automatically at each RAG refresh.

### Optional HA companion integrations

Two HACS integrations give Pueo additional diagnostic signals when present. Both are **optional** — Pueo degrades gracefully when they are absent and never requires them for normal operation. Third-party output is treated as supporting evidence only and labelled accordingly in agent context.

**[Spook](https://spook.boo)** (by @frenck) — when installed, Pueo:
- Calls `get_spook_issues` (repair registry filtered to `domain="spook"`) to surface dead-entity references, missing lovelace resources, broken automation references, and similar issues during lovelace and update-analysis investigations.
- The `get_spook_issues` tool is read-only and included in the MCP server's tool list, so the HA Companion App and other MCP clients can query it directly.

Install via HACS: search "Spook". Pueo detects it automatically through the HA profile.

**[ha-upgrade-advisor](https://github.com/brianegge/ha-upgrade-advisor)** (by @brianegge) — when installed and a report is ready, Pueo reads `sensor.upgrade_advisor_status` and `sensor.upgrade_advisor_risk` during update-analysis sessions and incorporates the risk level and breaking-change count as a secondary input alongside its own analysis. If the advisor report is stale (for a different target version) or not yet ready, it is silently ignored.

Install via HACS: search "HA Upgrade Advisor". Pueo detects it automatically through the HA REST API.

---

## 🔁 Episode Replay

With `debug_level >= 1`, every agent session (repair, notification triage, update analysis, device availability, chat, …) records a debug episode — every LLM call, tool result and the session's conclusion — in `~/Library/Application Support/Pueo/debug_episodes/<trigger>_<episode_id>/episode_data.json`. Episodes are retained for 30 days (configurable via `debug_episode_retention_days` in `config.yaml`).

**Why replay matters:** when you upgrade to a new Ollama model, change a prompt, or refactor the agent loop, you can verify that Pueo would produce the same outcome on previously seen incidents rather than discovering regressions in production.

**Finding an episode ID:** the dashboard Episodes tab lists every episode (all outcomes) and opens each as one chronological page at `/episodes/<id>`; HITL cards and timeline events link there too. The ID is also the folder-name suffix under `~/Library/Application Support/Pueo/debug_episodes/`.

**Deterministic replay** — replays stored LLM responses and tool results exactly, then reports whether the outcome matches:

```bash
pueo --mode replay-episode --episode-id <UUID>
```

Output: `✓ PASS` / `✗ FAIL` with the divergence point (LLM call # or tool call # where behaviour changed).

**Fresh replay** — re-runs the episode from scratch using live LLM inference and real HA tools, starting from the same `initial_context`. Useful for checking whether a new model handles an old incident correctly:

```bash
pueo --mode replay-episode --episode-id <UUID> --fresh
```

---

## 💬 Ask Pueo

The **Chat** tab in the dashboard (`http://127.0.0.1:8080/chat`) lets you talk directly
to the agent between incidents. It uses the same `AgentLoop` that drives reactive repair
sessions — same tool registry, same safety gates — with a conversational system prompt and
a `finish_chat` termination signal instead of `finish_repair`.

**What you can do:**
- **Query live HA state** — "What's the disk usage on HA right now?" triggers
  `run_ha_command` and returns a plain-English answer
- **Read Pueo's own logs** — "Why did Pueo restart last night?" or "Show me recent errors"
  triggers `read_pueo_log` or `search_log` to scan Pueo's structured JSON log and
  summarise what happened — no more grepping the log file manually
- **Store persistent notes** — "Remember that the NAS is at 192.168.1.100" saves a memory
  entry that survives restarts and is recalled automatically in future sessions
- **Browse session history** — past conversations are listed in the left panel; click any to
  resume it

**Extending Pueo with new tools** (opt-in):
Set `CHAT_ALLOW_TOOL_REGISTRATION = true` in `config.yaml` to enable the code-sandbox flow.
With it enabled, you can ask Pueo to write a new tool, review the proposed code in an
approval card, and — once approved — have the tool registered and callable in the next
session. Tools are stored in `~/Library/Application Support/Pueo/tools/` and loaded automatically on startup.

---

## 🐳 Docker

**Prerequisites:** Docker with Compose. Ollama must be reachable from the container — on macOS with Docker Desktop use `http://host.docker.internal:11434`; on Linux with `network_mode: host` use `localhost:11434`. The container does not bundle Ollama.

**Steps:**
1. Run `./setup.sh` and choose **docker** (or **both**) at the deployment mode prompt.
2. setup.sh writes `config/config.yaml` and generates `docker-compose.yml` with your SSH key mount — no manual editing needed.
3. `docker compose up -d`
4. `docker compose logs -f pueo`

To configure manually instead: copy `config.yaml.default` → `config/config.yaml`, fill in HA credentials and Ollama endpoint, then copy `docker-compose.yml.example` → `docker-compose.yml` and set the SSH key volume mount (`<key-path>:/root/.ssh/id_ed25519:ro`). `docker-compose.yml` is gitignored because it contains your SSH key path; `docker-compose.yml.example` is the committed reference template.

**Volume model:** the container uses five volumes:

| Mount | Named volume | Contents |
|---|---|---|
| `/config` | bind `./config:ro` | config.yaml (read-only) |
| `/data` | `pueo-data` | backups, archives, ChromaDB |
| `/state` | `pueo-state` | SQLite DB, HITL cards, registered tools |
| `/cache` | `pueo-cache` | HA release notes, HACS changelogs, ha_source |
| `/logs` | `pueo-logs` | pueo.log, pueo-stderr.log |

Named volumes persist across container recreation. The `Dockerfile` sets `PUEO_CONFIG_DIR=/config` and equivalent `PUEO_*` env vars; `paths.py` picks these up automatically.

**Cloud escalation in Docker:** set `ANTHROPIC_API_KEY` in the `environment:` section of `docker-compose.yml` (the variable is already declared; just uncomment and set it), or supply it via a `.env` file alongside `docker-compose.yml`.

---

## Claude Code configuration

This repo includes a `.claude/settings.json` that configures Claude Code's permission system for Pueo development. It auto-approves a set of shell commands so Claude doesn't prompt for confirmation on routine diagnostic operations:

| Command pattern | Why |
|---|---|
| `ssh -i *` | SSH into HA over the configured key |
| `curl -s *` / `curl --silent *` | NetAlertX and HA REST API calls |
| `ping -c *` | Connectivity checks |
| `nc -z *` | Port reachability checks |
| `nmap *` | Network scanning during NetAlertX diagnostics |

**If you clone this repo and use Claude Code**, be aware that these commands will run without a confirmation prompt. `nmap` in particular is a network scanner — only appropriate on networks you own or have explicit permission to scan. Review `.claude/settings.json` and remove any entries you're not comfortable auto-approving before starting a Claude Code session.

---

## Testing

Tests are organized in three tiers. Run from the `pueo/` directory with the virtualenv active.

### Tier 1 — Unit tests (no external services)

```bash
pytest --cov=./ --cov-fail-under=90 --ignore=tests/integration
```

Uses `FakeSSHClient` and `FakeLLMClient` throughout — no SSH connection or Ollama required. This is the same command GitHub CI runs on every push and PR.

### Tier 2 — Seam tests (no external services)

```bash
pytest tests/integration/ -m "not live_ha and not ollama" -v
```

Verifies cross-module state flows (e.g. manager functions write SQLite → dashboard reads it). No external services needed.

### Tier 3 — Eval tests (requires local Ollama)

Each scenario in `evals/scenarios/` runs through real Ollama inference. Start Ollama first (`ollama serve`), then:

```bash
pytest tests/integration/ -m ollama -v
```

Tests are skipped automatically if Ollama is not reachable. Expect a full run to take several minutes.

For the scored report with baseline delta comparison, use the standalone harness:

```bash
python evals/run_evals.py
python evals/run_evals.py --scenario 01    # single scenario by name fragment
python evals/run_evals.py --save-baseline  # overwrite baseline.json
```

To run seam tests and evals together:

```bash
pytest tests/integration/ -m "not live_ha" -v
```

### Live HA smoke tests (requires a real HA instance)

```bash
HA_HOST=homeassistant.local pytest tests/integration/ -m live_ha -v
```

Skipped unless `HA_HOST` is set. Read-only SSH commands against a real HA instance.

### GitHub CI

| Workflow | Trigger | What runs |
|---|---|---|
| `test.yml` | Every push and PR to `main` | Tier 1 unit tests on Python 3.12, 3.13, 3.14; black, flake8, mypy, bandit, Codecov upload |
| `evals.yml` | Manual (`workflow_dispatch` only) | Tier 3 evals via `evals/run_evals.py`; never blocks merges |

Tier 2 and Tier 3 tests are never run automatically on GitHub — run them locally on demand.

---

## 🌺 Naming & Cultural Attribution

This project is named after the endemic Hawaiian short-eared owl — a traditional guardian spirit and namesake of the structural beams that hold a Hawaiian home together. See [NAMING.md](NAMING.md) for the full cultural attribution and non-commercialization commitment.

---

## 📄 License

Distributed under the **MIT License**. See [LICENSE](LICENSE) for the full text. The cultural attribution guidelines for the name "Pueo" are in [NAMING.md](NAMING.md).
