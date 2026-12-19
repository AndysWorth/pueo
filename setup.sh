#!/usr/bin/env bash
# setup.sh — Pueo environment setup and configuration
# Idempotent: safe to run multiple times. Fixes common problems automatically.
set -euo pipefail

# ── Output helpers ──────────────────────────────────────────────────────────────
GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'
RED='\033[0;31m'; BOLD='\033[1m'; NC='\033[0m'
ok()   { echo -e "${GREEN}✔${NC}  $*"; }
info() { echo -e "${BLUE}→${NC}  $*"; }
warn() { echo -e "${YELLOW}⚠${NC}  $*"; }
fail() { echo -e "${RED}✘${NC}  $*" >&2; }
hdr()  { echo -e "\n${BOLD}$*${NC}\n────────────────────────────────────────"; }
ask()  {
    # ask "Prompt" "default" varname
    local answer
    read -rp "  $1 [${2}]: " answer
    printf -v "$3" '%s' "${answer:-$2}"
}
ask_secret() {
    # ask_secret "Prompt" varname  — input is not echoed
    local answer
    read -rsp "  $1: " answer; echo
    printf -v "$2" '%s' "${answer}"
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
PUEO_DIR="$SCRIPT_DIR"

# ── --help / --clean / --reset flags ────────────────────────────────────────────
if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    echo -e "\nUsage: ./setup.sh [--clean | --reset]"
    echo
    echo "  (no flags)   Interactive setup: choose macOS/Docker/both mode,"
    echo "               install dependencies, configure Pueo, and set up"
    echo "               infrastructure. Safe to re-run at any time."
    echo
    echo "  --clean      Remove everything: .venv, config.yaml, all platform"
    echo "               state (DB, caches, logs), launchd plists, CLI symlink,"
    echo "               and Docker config dir. Start completely from scratch."
    echo
    echo "  --reset      Like --clean but preserves config.yaml so you don't"
    echo "               need to answer setup questions again. Use this to"
    echo "               reinstall Pueo after a Python or dependency upgrade."
    echo
    echo "  -h, --help   Show this help message."
    exit 0
fi

_RESET_MODE=false
_STASH_RECOVERED=false
_STASH_DIR="${HOME}/.pueo_reset_stash"

# If a prior --reset was interrupted and left a stash behind, don't silently ignore it.
if [[ -d "$_STASH_DIR" && "${1:-}" != "--reset" && "${1:-}" != "--clean" ]]; then
    echo -e "${YELLOW}⚠  Found leftover stash from an interrupted --reset: ${_STASH_DIR}${NC}"
    echo "   Run ./setup.sh --reset to recover your config,"
    echo "   or delete ${_STASH_DIR} to start completely fresh."
    exit 1
fi

_do_clean() {
    local preserve_config="$1"
    local _stash_dir="${HOME}/.pueo_reset_stash"
    # Stash configs before deleting platform dirs (which may contain config.yaml)
    if [[ "$preserve_config" == "true" ]]; then
        _STATE_GUESS="${PUEO_STATE_DIR:-${HOME}/Library/Application Support/Pueo}"
        mkdir -p "$_stash_dir"
        cp -f "${_STATE_GUESS}/config.yaml" "${_stash_dir}/config.yaml" 2>/dev/null || true
        cp -f "${PUEO_DIR}/config/config.yaml" "${_stash_dir}/config_docker.yaml" 2>/dev/null || true
        _STASHED_NATIVE=$([[ -f "${_stash_dir}/config.yaml" ]] && echo true || echo false)
        _STASHED_DOCKER=$([[ -f "${_stash_dir}/config_docker.yaml" ]] && echo true || echo false)
    fi

    rm -rf .venv
    if [[ "$preserve_config" != "true" ]]; then
        rm -f config.yaml
    fi
    # Legacy repo-root artifacts from pre-platform-dir layout
    rm -f ha_agent_state.db pueo.log
    rm -rf hitl/ .cache/ backups/ chromadb/ archives/
    # Platform dirs (derive defaults without venv)
    _STATE="${PUEO_STATE_DIR:-${HOME}/Library/Application Support/Pueo}"
    _DATA="${PUEO_DATA_DIR:-${HOME}/Library/Application Support/Pueo}"
    _CACHE="${PUEO_CACHE_DIR:-${HOME}/Library/Caches/Pueo}"
    _LOGS="${PUEO_LOG_DIR:-${HOME}/Library/Logs/Pueo}"
    rm -rf "$_STATE" "$_DATA" "$_CACHE" "$_LOGS"
    # Docker config dir
    rm -rf "${PUEO_DIR}/config"
    # launchd plists
    for _plist in com.pueo.agent io.pueo.rag-refresh; do
        launchctl unload "${HOME}/Library/LaunchAgents/${_plist}.plist" 2>/dev/null || true
        rm -f "${HOME}/Library/LaunchAgents/${_plist}.plist"
    done
    # CLI symlink — removed on --clean but kept on --reset so the command stays usable
    if [[ "$preserve_config" != "true" ]]; then
        if [[ -L /usr/local/bin/pueo || -f /usr/local/bin/pueo ]]; then
            if ! rm -f /usr/local/bin/pueo 2>/dev/null; then
                warn "Removing /usr/local/bin/pueo requires elevated permissions (it was installed with sudo)."
                sudo rm -f /usr/local/bin/pueo
            fi
        fi
    fi
    # Restore configs immediately to canonical locations — stash dir is ephemeral
    if [[ "$preserve_config" == "true" ]]; then
        if [[ "${_STASHED_NATIVE}" == "true" ]]; then
            mkdir -p "${_STATE_GUESS}"
            cp -f "${_stash_dir}/config.yaml" "${_STATE_GUESS}/config.yaml"
        fi
        if [[ "${_STASHED_DOCKER}" == "true" ]]; then
            mkdir -p "${PUEO_DIR}/config"
            cp -f "${_stash_dir}/config_docker.yaml" "${PUEO_DIR}/config/config.yaml"
        fi
    fi
    # Always clean up stash dir (--clean removes it too, clearing any interrupted --reset)
    rm -rf "$_stash_dir"
    _STASHED_NATIVE=false
    _STASHED_DOCKER=false
}

if [[ "${1:-}" == "--clean" ]]; then
    echo -e "\n${YELLOW}⚠  Clean mode — this will remove all Pueo state:${NC}"
    echo "  .venv, config.yaml, platform-directory state (DB, HITL cards, caches,"
    echo "  backups, ChromaDB, logs), launchd plists, and the pueo CLI symlink."
    echo
    read -rp "  Continue? [y/N]: " clean_confirm
    if [[ ! "${clean_confirm:-N}" =~ ^[Yy] ]]; then
        info "Clean cancelled."
        exit 0
    fi
    _do_clean false
    ok "Removed all Pueo state — run ./setup.sh to start fresh."
    exit 0
fi

if [[ "${1:-}" == "--reset" ]]; then
    echo -e "\n${YELLOW}⚠  Reset mode — this will remove all Pueo state except config.yaml:${NC}"
    echo "  .venv, platform-directory state (DB, HITL cards, caches, backups,"
    echo "  ChromaDB, logs), launchd plists, and Docker config dir."
    echo "  Your config.yaml will be preserved — no need to answer questions again."
    echo
    read -rp "  Continue? [y/N]: " reset_confirm
    if [[ ! "${reset_confirm:-N}" =~ ^[Yy] ]]; then
        info "Reset cancelled."
        exit 0
    fi
    _rstate_guess="${PUEO_STATE_DIR:-${HOME}/Library/Application Support/Pueo}"
    # Recover from an interrupted --reset (stash dir left behind from a prior run)
    if [[ -d "$_STASH_DIR" ]]; then
        info "Recovering from interrupted --reset (stash found at ${_STASH_DIR})..."
        _has_stash_nat=$([[ -f "${_STASH_DIR}/config.yaml" ]] && echo true || echo false)
        _has_stash_doc=$([[ -f "${_STASH_DIR}/config_docker.yaml" ]] && echo true || echo false)
        if [[ "$_has_stash_nat" == "true" && "$_has_stash_doc" == "true" ]]; then
            _RESET_DEPLOY_MODE="both"
        elif [[ "$_has_stash_doc" == "true" ]]; then
            _RESET_DEPLOY_MODE="docker"
        else
            _RESET_DEPLOY_MODE="macos"
        fi
        [[ "$_has_stash_nat" == "true" ]] && mkdir -p "$_rstate_guess" && \
            cp -f "${_STASH_DIR}/config.yaml" "${_rstate_guess}/config.yaml"
        [[ "$_has_stash_doc" == "true" ]] && mkdir -p "${PUEO_DIR}/config" && \
            cp -f "${_STASH_DIR}/config_docker.yaml" "${PUEO_DIR}/config/config.yaml"
        rm -rf "$_STASH_DIR"
        if [[ "$_has_stash_nat" == "true" || "$_has_stash_doc" == "true" ]]; then
            ok "Config recovered from stash."
        else
            warn "Stash directory found but contained no recognizable config files — starting without saved config."
            warn "If your config.yaml is missing, restore it manually before running setup again."
        fi
        _STASH_RECOVERED=true
    fi
    # Capture current state before cleaning so we can skip interactive questions below
    if [[ "$_STASH_RECOVERED" != "true" ]]; then
        _rnat="${_rstate_guess}/config.yaml"
        _rdoc="${PUEO_DIR}/config/config.yaml"
        _has_nat=false; _has_doc=false
        [[ -f "$_rnat" ]] && _has_nat=true
        [[ -f "$_rdoc" ]] && _has_doc=true
        if [[ "$_has_nat" == "true" && "$_has_doc" == "true" ]]; then
            _RESET_DEPLOY_MODE="both"
        elif [[ "$_has_doc" == "true" ]]; then
            _RESET_DEPLOY_MODE="docker"
        else
            _RESET_DEPLOY_MODE="macos"
        fi
    fi
    _conf_src="${_rstate_guess}/config.yaml"
    [[ ! -f "$_conf_src" ]] && _conf_src="${PUEO_DIR}/config/config.yaml"
    _RESET_LLM_PROVIDER="local"
    if [[ -f "$_conf_src" ]]; then
        _p=$(grep -E '^\s+provider:' "$_conf_src" 2>/dev/null | head -1 \
            | sed 's/.*provider:[[:space:]]*//' | tr -d '"' | tr -d "'" | tr -d '[:space:]')
        [[ -n "$_p" ]] && _RESET_LLM_PROVIDER="$_p"
    fi
    _RESET_SVC_INSTALLED=false
    _RESET_RAG_INSTALLED=false
    launchctl list "com.pueo.agent"      &>/dev/null 2>&1 && _RESET_SVC_INSTALLED=true
    _do_clean true
    ok "Reset: state cleared, config.yaml preserved. Continuing with setup..."
    _RESET_MODE=true
fi

echo -e "\n🦉  ${BOLD}Pueo Setup${NC}"
echo "════════════════════════════════════════"

# ── 0. Deployment Mode ──────────────────────────────────────────────────────────
hdr "0. Deployment Mode"

# Fallback defaults for variables captured in --reset mode
_RESET_DEPLOY_MODE="${_RESET_DEPLOY_MODE:-macos}"
_RESET_LLM_PROVIDER="${_RESET_LLM_PROVIDER:-local}"
_RESET_SVC_INSTALLED="${_RESET_SVC_INSTALLED:-false}"
_RESET_RAG_INSTALLED="${_RESET_RAG_INSTALLED:-false}"

if [[ "$_RESET_MODE" == "true" ]]; then
    DEPLOY_MODE="$_RESET_DEPLOY_MODE"
    case "$DEPLOY_MODE" in
        docker) _DEPLOY_MODE_LABEL="Docker" ;;
        both)   _DEPLOY_MODE_LABEL="macOS + Docker" ;;
        *)      _DEPLOY_MODE_LABEL="macOS" ;;
    esac
    ok "Reset mode: deployment mode unchanged: ${_DEPLOY_MODE_LABEL}"
else
    echo "  How will you run Pueo?"
    echo "    1) macOS   — launchd service, ~/Library/* directories"
    echo "    2) Docker  — Docker container (docker-compose)"
    echo "    3) Both    — macOS + Docker side-by-side"
    echo
    ask "Deployment mode [1/2/3]" "1" _DEPLOY_MODE_NUM
    case "${_DEPLOY_MODE_NUM}" in
        2) DEPLOY_MODE="docker" ;;
        3) DEPLOY_MODE="both" ;;
        *) DEPLOY_MODE="macos" ;;
    esac
    _DEPLOY_MODE_LABEL="macOS"
    [[ "$DEPLOY_MODE" == "docker" ]] && _DEPLOY_MODE_LABEL="Docker"
    [[ "$DEPLOY_MODE" == "both" ]]   && _DEPLOY_MODE_LABEL="macOS + Docker"
    ok "Deployment mode: ${_DEPLOY_MODE_LABEL}"
fi

# ── Prerequisites ────────────────────────────────────────────────────────────────
hdr "Prerequisites"

_prereq_fail=0

if [[ "$DEPLOY_MODE" == "docker" || "$DEPLOY_MODE" == "both" ]]; then
    if ! command -v docker &>/dev/null; then
        fail "[MISSING] docker — install Docker Desktop: https://www.docker.com/products/docker-desktop/"
        _prereq_fail=1
    else
        ok "docker $(docker --version 2>/dev/null | awk '{print $3}' | tr -d ',')"
        if ! docker compose version &>/dev/null 2>&1; then
            fail "[MISSING] docker compose — update Docker Desktop to include Compose v2"
            _prereq_fail=1
        else
            ok "docker compose $(docker compose version --short 2>/dev/null || echo 'v2')"
        fi
        if ! docker info &>/dev/null 2>&1; then
            warn "Docker daemon not running — start Docker Desktop before running 'docker compose up -d'"
        fi
    fi
fi

if [[ "$DEPLOY_MODE" == "macos" || "$DEPLOY_MODE" == "both" ]]; then
    if command -v brew &>/dev/null; then
        ok "Homebrew $(brew --version 2>/dev/null | head -1 | awk '{print $2}')"
    else
        warn "Homebrew not found — recommended for Python 3.14 install: https://brew.sh"
    fi
fi

if [[ $_prereq_fail -eq 1 ]]; then
    echo
    fail "Fix the missing prerequisites above, then re-run ./setup.sh"
    exit 1
fi

# ── 1. Python ───────────────────────────────────────────────────────────────────
hdr "1. Python"

REQUIRED_PYTHON="3.14"

# Docker-only: skip venv; derive Docker config destination
if [[ "$DEPLOY_MODE" == "docker" ]]; then
    info "Docker mode — skipping venv creation (not needed inside the container)."
    DOCKER_CONFIG_DIR="${PUEO_DIR}/config"
    NATIVE_CONFIG_DIR=""
    PUEO_CONFIG_DIR="$DOCKER_CONFIG_DIR"
    PUEO_STATE_DIR=""
    PUEO_DATA_DIR=""
    PUEO_CACHE_DIR=""
    PUEO_LOG_DIR=""
else
    # macOS or both: create venv and resolve platform dirs
    if command -v pyenv &>/dev/null; then
        ok "pyenv $(pyenv --version | awk '{print $2}')"
    else
        warn "pyenv not found — will use system Python if available"
    fi

    # Prefer a system python3.14 (e.g. Homebrew) before touching pyenv
    if command -v python3.14 &>/dev/null; then
        PYTHON_BIN="$(command -v python3.14)"
        INSTALLED_VERSION="$(python3.14 --version 2>&1 | awk '{print $2}')"
        ok "Python ${INSTALLED_VERSION} (system)"
    else
        # Fall back to pyenv — install if needed
        INSTALLED_VERSION=$(pyenv versions --bare | grep "^${REQUIRED_PYTHON}\." | sort -V | tail -1 || true)
        if [[ -z "$INSTALLED_VERSION" ]]; then
            info "Python ${REQUIRED_PYTHON} not found — installing via pyenv (this may take a few minutes)..."
            pyenv install "${REQUIRED_PYTHON}"
            INSTALLED_VERSION=$(pyenv versions --bare | grep "^${REQUIRED_PYTHON}\." | sort -V | tail -1)
        fi
        ok "Python ${INSTALLED_VERSION} (pyenv)"
        PYTHON_BIN="$(pyenv prefix "$INSTALLED_VERSION")/bin/python"
    fi

    # Create or verify .venv
    if [[ -d ".venv" ]]; then
        VENV_VER=$(.venv/bin/python --version 2>&1 | awk '{print $2}' | cut -d. -f1,2)
        if [[ "$VENV_VER" == "$REQUIRED_PYTHON" ]]; then
            ok ".venv (Python ${VENV_VER})"
        else
            warn ".venv is Python ${VENV_VER}, need ${REQUIRED_PYTHON} — recreating..."
            rm -rf .venv
            "$PYTHON_BIN" -m venv .venv
            ok ".venv recreated (Python ${REQUIRED_PYTHON})"
        fi
    else
        info "Creating .venv..."
        "$PYTHON_BIN" -m venv .venv
        ok ".venv created"
    fi

    # Install / sync dev dependencies
    info "Syncing requirements-dev.txt..."
    .venv/bin/pip install --quiet --upgrade pip
    .venv/bin/pip install --quiet -r requirements-dev.txt
    ok "Dependencies installed"

    # Resolve platform-appropriate directories now that platformdirs is installed
    PUEO_CONFIG_DIR=$(.venv/bin/python -c "import sys; sys.path.insert(0,'$SCRIPT_DIR'); import paths; d=paths.get_dirs(); print(d.config_dir)" 2>/dev/null || echo "${HOME}/.config/pueo")
    PUEO_STATE_DIR=$(.venv/bin/python -c "import sys; sys.path.insert(0,'$SCRIPT_DIR'); import paths; d=paths.get_dirs(); print(d.state_dir)" 2>/dev/null || echo "${HOME}/Library/Application Support/Pueo")
    PUEO_DATA_DIR=$(.venv/bin/python -c "import sys; sys.path.insert(0,'$SCRIPT_DIR'); import paths; d=paths.get_dirs(); print(d.data_dir)" 2>/dev/null || echo "${HOME}/Library/Application Support/Pueo")
    PUEO_CACHE_DIR=$(.venv/bin/python -c "import sys; sys.path.insert(0,'$SCRIPT_DIR'); import paths; d=paths.get_dirs(); print(d.cache_dir)" 2>/dev/null || echo "${HOME}/Library/Caches/Pueo")
    PUEO_LOG_DIR=$(.venv/bin/python -c "import sys; sys.path.insert(0,'$SCRIPT_DIR'); import paths; d=paths.get_dirs(); print(d.log_dir)" 2>/dev/null || echo "${HOME}/Library/Logs/Pueo")

    NATIVE_CONFIG_DIR="$PUEO_CONFIG_DIR"
    DOCKER_CONFIG_DIR="${PUEO_DIR}/config"

fi

# ── 2. Ollama ───────────────────────────────────────────────────────────────────
hdr "2. Ollama"

if [[ "$DEPLOY_MODE" == "docker" ]]; then
    info "Docker mode — Ollama must run on the host."
    info "The container reaches it at http://host.docker.internal:11434 (default)."
    OLLAMA_ENDPOINT_FOR_CONFIG="http://host.docker.internal:11434"
    CONFIGURED_MODEL="qwen2.5-coder:7b"
    DEFAULT_MODEL="$CONFIGURED_MODEL"
    RAG_EMBED_MODEL="nomic-embed-text"
else
    OLLAMA_ENDPOINT_FOR_CONFIG="http://localhost:11434"

    if ! command -v ollama &>/dev/null; then
        fail "[MISSING] ollama — install from https://ollama.com then re-run."
        exit 1
    fi
    ok "ollama found"

    # Check if Ollama is responding; try to start it if not
    if ! ollama list &>/dev/null 2>&1; then
        warn "Ollama is not running — attempting to start..."
        nohup ollama serve &>/tmp/ollama-serve.log &
        sleep 4
        if ! ollama list &>/dev/null 2>&1; then
            fail "Could not start Ollama. Start it manually ('ollama serve' or open Ollama.app) then re-run."
            exit 1
        fi
        ok "Ollama started"
    else
        ok "Ollama is running"
    fi

    # Detect hardware and recommend the best model for this machine
    RAM_BYTES=$(sysctl -n hw.memsize 2>/dev/null || \
        awk '/MemTotal/ {print $2 * 1024}' /proc/meminfo 2>/dev/null || echo "0")
    RAM_GB=$(echo "$RAM_BYTES" | awk '{printf "%d", $1/1073741824}')
    CHIP=$(system_profiler SPHardwareDataType 2>/dev/null | \
        awk -F'Chip: ' 'NF>1{print $2; exit}' | xargs 2>/dev/null || \
        awk -F': ' '/model name/{print $2; exit}' /proc/cpuinfo 2>/dev/null || echo "Unknown")
    info "Hardware: ${CHIP} — ${RAM_GB} GB RAM"

    # qwen3 family preferred: better tool-call compliance and thinking mode support.
    # model_auto: true in config.yaml overrides this with dynamic scoring at runtime.
    if   [ "${RAM_GB}" -ge 48 ]; then RECOMMENDED_MODEL="qwen3:32b"
    elif [ "${RAM_GB}" -ge 20 ]; then RECOMMENDED_MODEL="qwen3:14b"
    elif [ "${RAM_GB}" -ge 10 ]; then RECOMMENDED_MODEL="qwen3:8b"
    else                               RECOMMENDED_MODEL="qwen3:8b"
    fi
    info "Recommended model for your hardware: ${RECOMMENDED_MODEL}"

    # Read model from existing config if present, else use hardware recommendation
    DEFAULT_MODEL="${RECOMMENDED_MODEL}"
    # Extract model from the `ollama:` section only — avoid matching `cloud.model`
    _extract_ollama_model() {
        awk '/^ollama:/{in_ollama=1} in_ollama && /^[^ ]/{if(!/^ollama:/)in_ollama=0} in_ollama && /^ *model:/{gsub(/[" ]/,"",$2); print $2; exit}' "$1"
    }
    if [[ -f "${NATIVE_CONFIG_DIR}/config.yaml" ]]; then
        CONFIGURED_MODEL=$(_extract_ollama_model "${NATIVE_CONFIG_DIR}/config.yaml")
        [[ -z "$CONFIGURED_MODEL" ]] && CONFIGURED_MODEL="$DEFAULT_MODEL"
    elif [[ -f "config.yaml" ]]; then
        CONFIGURED_MODEL=$(_extract_ollama_model "config.yaml")
        [[ -z "$CONFIGURED_MODEL" ]] && CONFIGURED_MODEL="$DEFAULT_MODEL"
    else
        CONFIGURED_MODEL="$DEFAULT_MODEL"
    fi

    if ollama show "${CONFIGURED_MODEL}" &>/dev/null; then
        ok "Model ${CONFIGURED_MODEL} is available"
    else
        info "Pulling model ${CONFIGURED_MODEL} (this may take several minutes)..."
        ollama pull "$CONFIGURED_MODEL"
        ok "Model ${CONFIGURED_MODEL} ready"
    fi

    RAG_EMBED_MODEL="nomic-embed-text"
    if ollama show "${RAG_EMBED_MODEL}" &>/dev/null; then
        ok "Embedding model ${RAG_EMBED_MODEL} is available"
    else
        info "Pulling embedding model ${RAG_EMBED_MODEL} (required for RAG knowledge base)..."
        ollama pull "$RAG_EMBED_MODEL"
        ok "Embedding model ${RAG_EMBED_MODEL} ready"
    fi
fi

# ── 2.5. LLM Provider ───────────────────────────────────────────────────────────
hdr "2.5. LLM Provider"

CLOUD_MODEL_VAL="claude-sonnet-5"
if [[ "$_RESET_MODE" == "true" ]]; then
    LLM_PROVIDER="$_RESET_LLM_PROVIDER"
    ok "Reset mode: LLM provider unchanged: ${LLM_PROVIDER}"
else
    echo "  Choose how Pueo runs LLM inference:"
    echo "    local         — Ollama only (default, no WAN; privacy-first)"
    echo "    cloud         — Anthropic Claude API as primary (requires ANTHROPIC_API_KEY)"
    echo "    both          — Ollama for autonomous cycles + Claude available for approved escalation"
    echo "    openai_compat — Any OpenAI-compatible server (LM Studio, mlx-lm, vLLM, etc.)"
    echo
    ask "LLM provider (local/cloud/both/openai_compat)" "local" LLM_PROVIDER

    if [[ "$LLM_PROVIDER" == "cloud" || "$LLM_PROVIDER" == "both" ]]; then
        ask "Claude model" "claude-sonnet-5" CLOUD_MODEL_VAL
        echo
        if [[ -z "${ANTHROPIC_API_KEY:-}" ]]; then
            warn "ANTHROPIC_API_KEY is not set in the current environment."
            warn "Pueo will fail to start until it is exported. Add this line to ~/.zshenv:"
            warn "  export ANTHROPIC_API_KEY=<your-key>"
            if [[ "$DEPLOY_MODE" == "docker" || "$DEPLOY_MODE" == "both" ]]; then
                warn "For Docker: set it in the environment: section of docker-compose.yml"
                warn "  or supply a .env file alongside docker-compose.yml."
            fi
        else
            ok "ANTHROPIC_API_KEY is set"
        fi
        if [[ "$LLM_PROVIDER" == "cloud" && "$DEPLOY_MODE" != "docker" ]]; then
            info "Ollama inference model pull skipped (cloud mode — not needed for inference)."
            info "nomic-embed-text was already pulled above for RAG embeddings."
        fi
    elif [[ "$LLM_PROVIDER" == "openai_compat" ]]; then
        ask "OpenAI-compatible server base URL" "http://localhost:1234/v1" OPENAI_COMPAT_BASE_URL_VAL
        ask "Model name to send in requests" "qwen2.5-coder:7b" OPENAI_COMPAT_MODEL_VAL
        echo
        info "Set OPENAI_COMPAT_API_KEY in your environment if your server requires a key."
        info "Most local servers accept any non-empty string (e.g. 'not-needed')."
        if [[ "$DEPLOY_MODE" != "docker" ]]; then
            info "Ollama inference model pull skipped (openai_compat mode)."
            info "nomic-embed-text was already pulled above for RAG embeddings."
        fi
        ok "OpenAI-compatible provider configured: ${OPENAI_COMPAT_BASE_URL_VAL}"
    else
        ok "Using local Ollama inference (no cloud API required)"
    fi
fi

OLLAMA_MODEL_AUTO="false"

# ── 3. SSH Key ──────────────────────────────────────────────────────────────────
hdr "3. SSH Key"

DEFAULT_SSH_KEY="${HOME}/.ssh/id_ed25519"

if [[ -f "$DEFAULT_SSH_KEY" ]]; then
    ok "SSH key found: ${DEFAULT_SSH_KEY}"
else
    warn "No SSH key at ${DEFAULT_SSH_KEY}"
    read -rp "  Generate a new ed25519 key now? [Y/n]: " gen_key
    if [[ "${gen_key:-Y}" =~ ^[Yy] ]]; then
        mkdir -p "${HOME}/.ssh" && chmod 700 "${HOME}/.ssh"
        ssh-keygen -t ed25519 -f "$DEFAULT_SSH_KEY" -C "pueo-agent" -N ""
        ok "SSH key generated: ${DEFAULT_SSH_KEY}"
        echo
        echo "  ── Add this public key to Home Assistant ──────────────────────"
        cat "${DEFAULT_SSH_KEY}.pub"
        echo "  ───────────────────────────────────────────────────────────────"
        echo "  In HA: Settings → Apps → Terminal & SSH"
        echo "         → Configuration → authorized_keys"
        echo "         Paste the public key above, set port: 22, then Start."
        echo
        read -rp "  Press Enter once the key is added to HA to continue..."
    else
        warn "Skipping key generation — SSH features will not work without a key."
    fi
fi

if [[ "$DEPLOY_MODE" != "docker" ]]; then
    # ── SSH agent ────────────────────────────────────────────────────────────────
    echo
    info "Checking SSH agent..."
    if [[ -z "${SSH_AUTH_SOCK:-}" ]]; then
        warn "SSH_AUTH_SOCK is not set — the SSH agent may not be running."
        warn "Pueo uses asyncssh, which cannot prompt for a key passphrase."
        warn "If your key has a passphrase, add it to the macOS keychain:"
        warn "  ssh-add --apple-use-keychain ${DEFAULT_SSH_KEY}"
        warn "Then re-run this script, or run Pueo from a shell where the agent is active."
    else
        if ssh-add -l 2>/dev/null | grep -q "${DEFAULT_SSH_KEY}"; then
            ok "SSH agent running and key is loaded"
        else
            warn "SSH agent is running but ${DEFAULT_SSH_KEY} is not loaded."
            warn "If the key has a passphrase, add it with:"
            warn "  ssh-add --apple-use-keychain ${DEFAULT_SSH_KEY}"
        fi
    fi
fi

# ── 4. Configuration ────────────────────────────────────────────────────────────
hdr "4. Configuration"

# Determine config destinations
if [[ "$DEPLOY_MODE" == "macos" ]]; then
    CONFIG_DEST_NATIVE="${NATIVE_CONFIG_DIR}/config.yaml"
    CONFIG_DEST_DOCKER=""
elif [[ "$DEPLOY_MODE" == "docker" ]]; then
    CONFIG_DEST_NATIVE=""
    CONFIG_DEST_DOCKER="${DOCKER_CONFIG_DIR}/config.yaml"
else
    # both
    CONFIG_DEST_NATIVE="${NATIVE_CONFIG_DIR}/config.yaml"
    CONFIG_DEST_DOCKER="${DOCKER_CONFIG_DIR}/config.yaml"
fi

WRITE_CONFIG=false
PRIMARY_CONFIG="${CONFIG_DEST_NATIVE:-$CONFIG_DEST_DOCKER}"
if [[ -f "$PRIMARY_CONFIG" ]]; then
    ok "config.yaml already exists at ${PRIMARY_CONFIG}"
    if [[ "$_RESET_MODE" == "true" ]]; then
        info "Reset mode: keeping existing config.yaml"
    else
        read -rp "  Reconfigure? [y/N]: " reconf
        [[ "${reconf:-N}" =~ ^[Yy] ]] && WRITE_CONFIG=true
    fi
else
    WRITE_CONFIG=true
fi

# Defaults that may already be set in docker-only path (no Ollama section ran)
CONFIGURED_MODEL="${CONFIGURED_MODEL:-qwen2.5-coder:7b}"
OPENAI_COMPAT_BASE_URL_VAL="${OPENAI_COMPAT_BASE_URL_VAL:-http://localhost:1234/v1}"
OPENAI_COMPAT_MODEL_VAL="${OPENAI_COMPAT_MODEL_VAL:-qwen2.5-coder:7b}"

# Initialize unbound variables before the NAX prompts to avoid set -u failures
NAX_DOCKER_CONFIG_PATH=""
NAX_API_TOKEN=""
NAX_SIDEBAR=true
NAX_ADDON_SLUG=""
_NAX_ALREADY_INSTALLED=false
_SPOOK_STATE="absent"
_ADVISOR_STATE="absent"
HA_KNOWN_VERSION=""
MCP_ENABLED=false
MCP_PORT=8765
MCP_TOKEN=""

if $WRITE_CONFIG; then
    echo "  Press Enter to accept each default."
    echo

    ask "Home Assistant hostname or IP"  "homeassistant.local"  HA_HOST
    HA_USER="root"
    HA_SSH_KEY="${DEFAULT_SSH_KEY}"
    HA_CONFIG_PATH="/config/configuration.yaml"
    echo "  (Create at: HA Profile → Security → Long-Lived Access Tokens)"
    ask_secret "HA long-lived access token (hidden)" HA_API_TOKEN
    echo

    ask "Ollama model"  "$CONFIGURED_MODEL"  OLLAMA_MODEL
    if ! [[ "$OLLAMA_MODEL" =~ ^[a-zA-Z0-9./:_-]+$ ]]; then
        warn "Model name '${OLLAMA_MODEL}' looks invalid. Using default: ${CONFIGURED_MODEL}"
        OLLAMA_MODEL="$CONFIGURED_MODEL"
    fi
    if [[ "$DEPLOY_MODE" != "docker" && "$OLLAMA_MODEL" != "$CONFIGURED_MODEL" ]]; then
        if ! ollama show "${OLLAMA_MODEL}" &>/dev/null; then
            warn "Model ${OLLAMA_MODEL} is not installed locally."
            read -rp "  Pull it now? [Y/n]: " pull_new_model
            if [[ "${pull_new_model:-Y}" =~ ^[Yy] ]]; then
                info "Pulling ${OLLAMA_MODEL} (this may take several minutes)..."
                ollama pull "${OLLAMA_MODEL}"
                ok "Model ${OLLAMA_MODEL} ready"
            else
                warn "Skipped. Run 'ollama pull ${OLLAMA_MODEL}' before starting Pueo."
            fi
        fi
    fi

    # Derived defaults — not asked
    LOG_THRESHOLD="0.7"
    SELF_HEALING="true"
    DEVELOPMENT_MODE="false"
    KB_CONTRIBUTE="off"
    PREVENT_IDLE_SLEEP="false"
    DEBUG_LEVEL="0"
    DEBUG_MODE="false"
    DEBUG_VERBOSE="false"
    CHAT_ALLOW_TOOL_REGISTRATION="false"
    ALLOW_DIAGNOSTIC_WAN="true"
    HA_UPDATE_CHECK_INTERVAL_HOURS="6"
    if [[ -n "${PUEO_STATE_DIR:-}" ]]; then
        DB_PATH="${PUEO_STATE_DIR}/ha_agent_state.db"
    else
        DB_PATH="/state/ha_agent_state.db"
    fi

    echo
    echo "  ── Approval notifications ──"
    echo "  When Pueo encounters a CRITICAL issue it pauses and waits for your"
    echo "  approval before writing to Home Assistant. Choose how it notifies you."
    echo
    echo "  Options:"
    echo "    file    — writes a JSON file to a local directory; you approve by"
    echo "              touching <id>.approved in that directory (good for testing)"
    echo "    ntfy    — sends a push notification to ntfy.sh or a self-hosted"
    echo "              instance; you approve by touching the approval file via SSH"
    echo "    webhook — HTTP POST to any URL (e.g. an HA automation)"
    echo
    ask "Autonomy level (0=report-only 1=suggest 2=guided 3=autonomous 4=full-autonomous)"  "1"  AUTONOMY_LEVEL
    ask "Dashboard port"  "8080"  DASHBOARD_PORT
    ask "Notifier type (file/ntfy/webhook)"  "file"  NOTIFIER_TYPE

    NOTIFY_URL=""
    if [[ -n "${PUEO_STATE_DIR:-}" ]]; then
        NOTIFY_WATCH_DIR_DEFAULT="${PUEO_STATE_DIR}/hitl"
    else
        NOTIFY_WATCH_DIR_DEFAULT="/state/hitl"
    fi
    NOTIFY_WATCH_DIR="$NOTIFY_WATCH_DIR_DEFAULT"

    if [[ "$NOTIFIER_TYPE" == "ntfy" ]]; then
        echo
        echo "  ntfy topic URL format: https://ntfy.sh/<your-topic>"
        echo "  Pick a unique topic name — anyone who knows it can see your alerts."
        echo "  For self-hosted ntfy use: https://ntfy.example.com/<topic>"
        ask "ntfy topic URL"  "https://ntfy.sh/pueo-$(openssl rand -hex 8)"  NOTIFY_URL
        ask "Approval watch directory"  "$NOTIFY_WATCH_DIR_DEFAULT"  NOTIFY_WATCH_DIR
        echo
        echo "  To approve a pending repair (from this machine or via SSH):"
        echo "    touch ${NOTIFY_WATCH_DIR}/<notification-id>.approved"
        echo "  To reject:"
        echo "    touch ${NOTIFY_WATCH_DIR}/<notification-id>.rejected"
    elif [[ "$NOTIFIER_TYPE" == "webhook" ]]; then
        ask "Webhook URL"  ""  NOTIFY_URL
    else
        ask "Approval watch directory"  "$NOTIFY_WATCH_DIR_DEFAULT"  NOTIFY_WATCH_DIR
        NOTIFIER_TYPE="file"
    fi

    # ── Idle-sleep guard (macOS only) ─────────────────────────────────────────────
    if [[ "$DEPLOY_MODE" == "macos" || "$DEPLOY_MODE" == "both" ]]; then
        echo
        echo "  ── Idle sleep ──"
        echo "  While Pueo runs on macOS, the system may idle-sleep.  During sleep,"
        echo "  Pueo is fully paused: no log monitoring, no polls, no repairs, and"
        echo "  HA events that fire during sleep are missed.  On wake, Pueo reconnects"
        echo "  and runs a catch-up check of notifications, repairs, and updates."
        echo
        echo "  Keeping the Mac awake (recommended for always-on monitoring) blocks"
        echo "  idle sleep only — the display can still sleep.  Closing a laptop lid"
        echo "  still sleeps the Mac unless it is on power with an external display."
        echo "  The sleep assertion is released automatically when Pueo stops."
        echo
        ask "Keep this Mac awake while Pueo runs? (y/n)"  "y"  _PREVENT_SLEEP_RAW
        if [[ "$(echo "${_PREVENT_SLEEP_RAW}" | tr '[:upper:]' '[:lower:]')" =~ ^y ]]; then
            PREVENT_IDLE_SLEEP="true"
        else
            PREVENT_IDLE_SLEEP="false"
        fi
    else
        # Docker-only: container host's power settings decide; no caffeinate
        PREVENT_IDLE_SLEEP="false"
        info "Docker mode: host power settings control sleep — prevent_idle_sleep set to false."
    fi

    # ── SSH connectivity, HA version, and log file check ─────────────────────────
    echo
    info "Testing SSH connection to ${HA_HOST}..."
    _SSH="ssh -i ${HA_SSH_KEY} -o ConnectTimeout=5 -o BatchMode=yes -o StrictHostKeyChecking=no ${HA_USER}@${HA_HOST}"
    if $_SSH "echo ok" &>/dev/null; then
        ok "SSH connection to ${HA_HOST} successful"

        # Fetch HA version
        HA_KNOWN_VERSION=$($_SSH "ha core info 2>/dev/null | grep '^version:' | awk '{print \$2}'" 2>/dev/null || echo "")
        if [[ -n "$HA_KNOWN_VERSION" ]]; then
            ok "HA version: ${HA_KNOWN_VERSION}"
        else
            warn "Could not determine HA version — known_version will be empty in config.yaml"
        fi

        # Detect existing NetAlertX FA add-on
        _NAX_ALREADY_INSTALLED=false
        _nax_slug_line=$($_SSH "ha apps 2>/dev/null | grep -o 'slug: [^ ]*netalertx_fa[^ ]*'" 2>/dev/null || echo "")
        if [[ -n "$_nax_slug_line" ]]; then
            NAX_ADDON_SLUG="${_nax_slug_line#slug: }"
            _NAX_ALREADY_INSTALLED=true
            ok "NetAlertX Full Access already installed (${NAX_ADDON_SLUG}) — Pueo will adopt it"
        fi

        # Detect existing companion integrations (Spook, ha-upgrade-advisor)
        # State: "configured" | "downloaded" | "absent"
        _detect_companion() {
            local domain="$1"
            if $_SSH "test -d /config/custom_components/${domain}" 2>/dev/null; then
                if $_SSH "grep -q '\"domain\": \"${domain}\"' /config/.storage/core.config_entries" 2>/dev/null; then
                    echo "configured"
                else
                    echo "downloaded"
                fi
            else
                echo "absent"
            fi
        }
        _SPOOK_STATE=$(_detect_companion "spook" 2>/dev/null || echo "absent")
        _ADVISOR_STATE=$(_detect_companion "upgrade_advisor" 2>/dev/null || echo "absent")
        [[ "$_SPOOK_STATE"  == "configured" ]] && ok "Spook already installed and configured"
        [[ "$_SPOOK_STATE"  == "downloaded" ]] && info "Spook downloaded but not yet configured"
        [[ "$_ADVISOR_STATE" == "configured" ]] && ok "ha-upgrade-advisor already installed and configured"
        [[ "$_ADVISOR_STATE" == "downloaded" ]] && info "ha-upgrade-advisor downloaded but not yet configured"

    else
        warn "SSH connection failed — check that ${HA_HOST} is reachable and the key is authorized."
        warn "Test manually: ssh -i ${HA_SSH_KEY} ${HA_USER}@${HA_HOST}"
    fi

    echo
    echo "  ── NetAlertX ──────────────────────────────────────────────────"
    NAX_SETUP_DESIRED=false
    if $_NAX_ALREADY_INSTALLED; then
        echo "  NetAlertX Full Access (${NAX_ADDON_SLUG}) is already installed."
        echo "  Pueo will adopt it automatically on first start."
        echo "  You can change this later by editing netalertx.setup_desired in config.yaml."
        NAX_SETUP_DESIRED=true
    else
        echo "  NetAlertX is a network-presence monitor that Pueo can install"
        echo "  and manage automatically once the Pueo supervisor is running."
        echo "  If you say yes, Pueo will install and configure it on first start."
        echo "  You can change this later by editing netalertx.setup_desired in config.yaml."
        echo
        read -rp "  Set up NetAlertX automatically when Pueo runs? [Y/n]: " nax_setup_ans
        [[ "${nax_setup_ans:-Y}" =~ ^[Yy] ]] && NAX_SETUP_DESIRED=true
    fi

    # Deploy target: HA add-on (default) or separate Docker machine
    NAX_DEPLOY_TARGET="ha"
    NAX_DOCKER_HOST=""
    NAX_DOCKER_SSH_USER=""
    NAX_DOCKER_SSH_KEY_PATH=""
    if $NAX_SETUP_DESIRED; then
        if ! $_NAX_ALREADY_INSTALLED; then
            echo
            echo "  ── NetAlertX deploy target ─────────────────────────────────────"
            echo "  NetAlertX can be installed as a Home Assistant add-on (default)"
            echo "  or on a separate machine running Docker (recommended if HA disk"
            echo "  space is limited — the add-on database grows with your network)."
            echo
            read -rp "  Install on separate Docker machine instead of HA? [y/N]: " nax_docker_ans
            if [[ "${nax_docker_ans:-N}" =~ ^[Yy] ]]; then
                NAX_DEPLOY_TARGET="docker"
                echo
                ask "Docker host IP or hostname" "" NAX_DOCKER_HOST
                ask "SSH user on Docker host" "$(whoami)" NAX_DOCKER_SSH_USER
                ask "SSH key path for Docker host (blank = same as HA key)" "" NAX_DOCKER_SSH_KEY_PATH
                echo
                echo "  NetAlertX config files will be written to this directory on the Docker host."
                echo "  The directory MUST be writable by the SSH user."
                ask "NetAlertX config path on Docker host" "/opt/netalertx/config" NAX_DOCKER_CONFIG_PATH
                if [[ -n "$NAX_DOCKER_HOST" ]]; then
                    _DOCKER_SSH="ssh -i ${NAX_DOCKER_SSH_KEY_PATH:-$HA_SSH_KEY} \
                        -o StrictHostKeyChecking=no -o ConnectTimeout=5 \
                        ${NAX_DOCKER_SSH_USER:-$(whoami)}@${NAX_DOCKER_HOST}"
                    if $_DOCKER_SSH "echo ok" &>/dev/null 2>&1; then
                        ok "SSH to Docker host (${NAX_DOCKER_HOST}) succeeded"
                        docker_avail_gb=$({ $_DOCKER_SSH "df -k /opt 2>/dev/null || df -k /" 2>/dev/null || true; } \
                            | awk 'NR==2{printf "%d", $4/1048576}')
                        if [[ -n "$docker_avail_gb" && "$docker_avail_gb" -ge 5 ]]; then
                            ok "Docker host disk: ${docker_avail_gb} GB free (≥ 5 GB required)"
                        elif [[ -n "$docker_avail_gb" ]]; then
                            warn "Docker host disk: only ${docker_avail_gb} GB free (5 GB recommended)"
                            warn "NetAlertX install may fail. Free space before running."
                        fi
                    else
                        warn "SSH to Docker host (${NAX_DOCKER_HOST}) failed — check credentials."
                        warn "You can edit config.yaml later and run: pueo --mode netalertx-docker-setup"
                    fi
                fi
            fi
        fi

        echo
        if $_NAX_ALREADY_INSTALLED; then
            info "Pueo reads the NetAlertX API token automatically on first start."
        else
            echo "  NOTE: The NetAlertX API token can only be generated AFTER NetAlertX is"
            echo "  installed. If this is your first run, press Enter to skip."
            echo "  Once NetAlertX is running, find it at:"
            echo "    NetAlertX web UI → Settings → Main Settings → API Key"
            echo "  Then re-run setup.sh or edit config.yaml directly."
            echo
            ask_secret "NetAlertX API token, blank = set after first install (hidden)" NAX_API_TOKEN
            echo
        fi

        read -rp "  Add NetAlertX to the HA sidebar? [Y/n]: " nax_sidebar_ans
        NAX_SIDEBAR=true
        [[ "${nax_sidebar_ans:-Y}" =~ ^[Nn] ]] && NAX_SIDEBAR=false
    fi

    # ── Optional companion integrations ──────────────────────────────────────────
    _open_url() {
        # Open a URL in the default browser, macOS only.  On Linux/Docker just print it.
        local url="$1"
        if [[ "$(uname)" == "Darwin" ]]; then
            if open "$url" 2>/dev/null; then
                ok "Browser opened to: $url"
            else
                info "Could not open browser.  Visit: $url"
            fi
        else
            info "Visit: $url"
        fi
    }

    # Fall back to manual browser instructions when auto-setup is unavailable.
    _companion_browser_fallback() {
        local label="$1" url="$2"
        warn "  Could not run companion-setup automatically."
        info "  To install manually:"
        info "    1. Open: $url"
        info "    2. Click Download in HACS, then restart Home Assistant."
        info "    3. Go to Settings → Devices & Services → Add Integration and search for $label."
    }

    echo
    echo "  ── Optional: frenck/spook ─────────────────────────────────────────"
    echo "  Spook is a HACS custom integration that adds richer entity registry"
    echo "  analysis and dead-entity detection to HA's built-in repairs page."
    echo "  Pueo uses it automatically when detected; it is not required."
    echo "  Docs: https://spook.boo"
    echo
    if [[ "$_SPOOK_STATE" == "configured" ]]; then
        ok "Spook is already installed and configured — skipping."
    else
        if [[ "$_SPOOK_STATE" == "downloaded" ]]; then
            read -rp "  Spook is downloaded but not yet configured. Finish setup now? [Y/n]: " _spook_setup_ans
            _spook_run="${_spook_setup_ans:-Y}"
        else
            read -rp "  Install and set up Spook now? Pueo downloads it via HACS, takes a backup, and restarts HA [y/N]: " _spook_setup_ans
            _spook_run="${_spook_setup_ans:-N}"
        fi
        if [[ "$_spook_run" =~ ^[Yy] ]]; then
            if [[ "$DEPLOY_MODE" == "docker" ]]; then
                info "Docker mode — run the following after 'docker compose up -d' to install Spook:"
                echo "    docker exec pueo-agent python main.py --config /config/config.yaml --mode companion-setup --companion spook"
            else
                ok "Installing Spook (this takes a backup and restarts HA Core)…"
                .venv/bin/python main.py --config "$PRIMARY_CONFIG" --mode companion-setup --companion spook \
                    || _companion_browser_fallback "Spook" "https://my.home-assistant.io/redirect/hacs_repository/?owner=frenck&repository=spook&category=integration"
            fi
        else
            info "Skipping — Pueo will use Spook automatically if you install it later."
            info "  Run later: python main.py --mode companion-setup --companion spook"
        fi
    fi

    echo
    echo "  ── Optional: brianegge/ha-upgrade-advisor ─────────────────────────"
    echo "  ha-upgrade-advisor is a HACS integration that analyses HA updates"
    echo "  for breaking changes before you apply them.  Pueo reads its report"
    echo "  as a second opinion during update analysis; it is not required."
    echo
    if [[ "$_ADVISOR_STATE" == "configured" ]]; then
        ok "ha-upgrade-advisor is already installed and configured — skipping."
    else
        if [[ "$_ADVISOR_STATE" == "downloaded" ]]; then
            read -rp "  ha-upgrade-advisor is downloaded but not yet configured. Finish setup now? [Y/n]: " _advisor_setup_ans
            _advisor_run="${_advisor_setup_ans:-Y}"
        else
            read -rp "  Install and set up ha-upgrade-advisor now? Pueo downloads it via HACS, takes a backup, and restarts HA [y/N]: " _advisor_setup_ans
            _advisor_run="${_advisor_setup_ans:-N}"
        fi
        if [[ "$_advisor_run" =~ ^[Yy] ]]; then
            _ADVISOR_AGENT_ID=""
            if [[ "$DEPLOY_MODE" != "docker" ]]; then
                ok "Listing available HA conversation agents…"
                _AGENT_LIST=$(.venv/bin/python main.py --config "$PRIMARY_CONFIG" --mode companion-setup --list-agents 2>&1) || true
                echo "$_AGENT_LIST"
                echo
                if echo "$_AGENT_LIST" | grep -q "^  "; then
                    read -rp "  Enter the agent id to use with ha-upgrade-advisor (or press Enter to skip): " _ADVISOR_AGENT_ID
                else
                    warn "  No conversation agents found. Install an LLM conversation integration first"
                    warn "  (e.g. the HA Ollama integration pointed at Pueo's Ollama endpoint)."
                    warn "  Then re-run: python main.py --mode companion-setup --companion upgrade_advisor --agent-id <id>"
                    _advisor_run="N"
                fi
            fi

            if [[ "$_advisor_run" =~ ^[Yy] ]]; then
                if [[ "$DEPLOY_MODE" == "docker" ]]; then
                    info "Docker mode — run the following after 'docker compose up -d' to install ha-upgrade-advisor:"
                    echo "    docker exec pueo-agent python main.py --config /config/config.yaml --mode companion-setup --companion upgrade_advisor [--agent-id <agent-id>]"
                    info "  List available agents first:"
                    echo "    docker exec pueo-agent python main.py --config /config/config.yaml --mode companion-setup --list-agents"
                else
                    _advisor_cmd=".venv/bin/python main.py --config \"$PRIMARY_CONFIG\" --mode companion-setup --companion upgrade_advisor"
                    [[ -n "$_ADVISOR_AGENT_ID" ]] && _advisor_cmd="$_advisor_cmd --agent-id \"$_ADVISOR_AGENT_ID\""
                    ok "Installing ha-upgrade-advisor (this takes a backup and restarts HA Core)…"
                    eval "$_advisor_cmd" \
                        || _companion_browser_fallback "ha-upgrade-advisor" "https://my.home-assistant.io/redirect/hacs_repository/?owner=brianegge&repository=ha-upgrade-advisor&category=integration"
                fi
            fi
        else
            info "Skipping — Pueo will use ha-upgrade-advisor automatically if you install it later."
            info "  Run later: python main.py --mode companion-setup --companion upgrade_advisor"
        fi
    fi

    # ── Knowledge base contribution ───────────────────────────────────────────────
    echo
    echo "  ── Knowledge base contribution ────────────────────────────────────────"
    echo "  Pueo can contribute anonymized learned entries (decision rules,"
    echo "  pitfalls, procedure notes) to pueo-kb, the community runbook library."
    echo "  'off'    — no contribution (default)"
    echo "  'review' — generate the anonymized payload locally; a preview screen"
    echo "             in the Runbooks tab lets you inspect it before opening a PR."
    echo
    ask "KB contribution mode (off/review)"  "off"  KB_CONTRIBUTE

    # ── Write config ─────────────────────────────────────────────────────────────
    _write_config() {
        local dest="$1"
        local ollama_endpoint="$2"
        mkdir -p "$(dirname "$dest")"
        cat > "$dest" <<EOF
home_assistant:
  host: "${HA_HOST}"
  user: "${HA_USER}"
  ssh_key_path: "${HA_SSH_KEY}"
  api_token: "${HA_API_TOKEN}"
  api_port: 8123
  config_path: "${HA_CONFIG_PATH}"
  known_version: "${HA_KNOWN_VERSION}"

ollama:
  model: "${OLLAMA_MODEL}"
  model_auto: ${OLLAMA_MODEL_AUTO}
  endpoint: "${ollama_endpoint}"
  # think_mode: "auto"    # "auto" | "off" | "low" | "medium" | "high"
  # num_ctx: 0            # 0 = auto-derive from model context_length + available RAM
  # keep_alive: "auto"    # "auto" = "-1" in supervisor, "5m" in one-shot
  # idle_unload_minutes: 30  # 0 = keep loaded forever; >0 = unload after N idle minutes

llm:
  provider: "${LLM_PROVIDER}"
  openai_compat:
    base_url: "${OPENAI_COMPAT_BASE_URL_VAL}"
    model: "${OPENAI_COMPAT_MODEL_VAL}"
    num_ctx: 8192

cloud:
  model: "${CLOUD_MODEL_VAL}"
  max_cost_per_incident_usd: 0.50
  max_daily_spend_usd: 5.00
  # ANTHROPIC_API_KEY must be exported in the environment — never written here

netalertx:
  enabled: ${NAX_SETUP_DESIRED}
  setup_desired: ${NAX_SETUP_DESIRED}
  api_token: "${NAX_API_TOKEN}"
  sidebar: ${NAX_SIDEBAR}
  deploy_target: "${NAX_DEPLOY_TARGET}"
  docker_host: "${NAX_DOCKER_HOST}"
  docker_ssh_user: "${NAX_DOCKER_SSH_USER}"
  docker_ssh_key_path: "${NAX_DOCKER_SSH_KEY_PATH}"
  docker_config_path: "${NAX_DOCKER_CONFIG_PATH}"
  docker_image: "ghcr.io/netalertx/netalertx:latest"
  docker_min_disk_gb: 5.0
  addon_slug: "${NAX_ADDON_SLUG}"
  # Advanced tuning — edit config.yaml directly to override these defaults:
  # host: <same as home_assistant.host>
  # api_port: 20212
  # ssh_host: <same as home_assistant.host>
  # ssh_user: <same as home_assistant.user>
  # ssh_key_path: <same as home_assistant.ssh_key_path>
  # addon_repository_url: https://github.com/alexbelgium/hassio-addons
  # scan_interface: ""        # blank = auto-detected from default route
  # auto_generated_name_patterns: ["^unknown-", "^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$"]
  # max_scan_age_minutes: 20
  # event_poll_interval_minutes: 5
  # event_poll_failure_threshold: 3
  # log_container_name: netalertx
  # max_db_history_rows: 100000

agent:
  db_path: "${DB_PATH}"
  log_confidence_threshold: ${LOG_THRESHOLD}
  self_healing_enabled: ${SELF_HEALING}
  autonomy_level: ${AUTONOMY_LEVEL}
  escalation_preference: "hitl"     # hitl | cloud | cloud_then_hitl — where to route when agent is stuck
  dashboard_port: ${DASHBOARD_PORT}
  timeline_page_size: 25             # Number of events shown per page on the Timeline tab
  development_mode: ${DEVELOPMENT_MODE}
  kb_contribute: "${KB_CONTRIBUTE}"
  prevent_idle_sleep: ${PREVENT_IDLE_SLEEP}
  debug_level: ${DEBUG_LEVEL}         # 0=off 1=debug 2=verbose 3=ultra; debug_mode/debug_verbose below are legacy
  debug_mode: ${DEBUG_MODE}
  debug_verbose: ${DEBUG_VERBOSE}
  chat_allow_tool_registration: ${CHAT_ALLOW_TOOL_REGISTRATION}
  allow_diagnostic_wan: ${ALLOW_DIAGNOSTIC_WAN}
  ha_profile_refresh_hours: 24        # How often to rebuild the HA environment profile (integrations, versions)
  notifier: "${NOTIFIER_TYPE}"
  notify_url: "${NOTIFY_URL}"
  notify_watch_dir: "${NOTIFY_WATCH_DIR}"
  # Advanced tuning — edit config.yaml directly to override these defaults:
  # agent_max_tool_result_tokens: 4000  # Guardrail: truncate tool outputs exceeding this token count
  # ssh_retry_attempts: 3
  # ssh_retry_base_delay: 2.0
  # debounce_window_seconds: 30
  # repair_cooldown_seconds: 300
  # max_repairs_per_hour: 10
  # log_triage_cooldown_hours: 4  # Min hours between approval cards for same recurring log error
  # rejection_cooldown_hours: 24  # Hours a card is suppressed after rejection (doubles on repeat rejections)
  # known_issue_reminder_days: 7  # Days before a Known Issue generates a reminder card
  # runbook_validate_min_successes: 3  # Distinct-episode successes (with 0 failures) needed to auto-validate a candidate runbook
  # log_level: INFO
  # log_file: pueo.log
  # max_prompt_tokens: 7000
  # resource_poll_interval_seconds: 300
  # ha_disk_warn_gb: 5.0
  # ha_disk_critical_gb: 3.0  # keep above 1.0 (HA Supervisor hard-blocks backups below 1 GB); 3.0 leaves a 2 GB write buffer
  # ha_mem_warn_mb: 256
  # host_swap_warn_pct: 80.0           # DEPRECATED: no longer used
  # host_mem_psi_warn_pct: 10.0        # PSI some avg300 threshold for memory_pressure WARN
  # host_health_confirm_polls: 3       # Consecutive polls before a memory finding fires/clears
  # host_health_reinvestigate_hours: 24  # Min hours between investigations for the same recurring finding
  # host_disk_life_warn_pct: 80.0
  # host_health_investigation_enabled: true
  # pueo_action_reboot_window_minutes: 20
  # backup_offload_enabled: true
  # backup_local_dir: ""     # default: data_dir/backups
  # backup_retain_on_ha: 2
  # backup_retain_local_days: 30
  # backup_max_per_hour: 6
  # disk_recovery_auto_enabled: true
  # disk_recovery_recorder_keep_days: 30
  # disk_recovery_journal_max_mb: 200
  # ha_reload_stuck_seconds: 600
  update_check_interval_hours: ${HA_UPDATE_CHECK_INTERVAL_HOURS}
  notification_poll_interval_minutes: 5
  ha_repair_poll_interval_minutes: 5
  lovelace_check_interval_minutes: 30
  device_availability_enabled: true
  device_availability_grace_minutes: 10
  # device_availability_min_state_coverage: 0.5
  # device_availability_restart_settle_minutes: 15
  # device_recurrence_count: 3
  # device_recurrence_window_days: 14
  # verification_digest_hour: 9
  # ha_event_subscribe: true
  # ha_event_buffer_size: 500
  # ha_event_fallback_poll_minutes: 60
  # update_notify_on_available: true

mcp:
  enabled: ${MCP_ENABLED}
  port: ${MCP_PORT}
  token: "${MCP_TOKEN}"
EOF
    }

    if [[ "$DEPLOY_MODE" == "macos" || "$DEPLOY_MODE" == "both" ]]; then
        _write_config "$CONFIG_DEST_NATIVE" "http://localhost:11434"
        ok "macOS config written: ${CONFIG_DEST_NATIVE}"
    fi
    if [[ "$DEPLOY_MODE" == "docker" || "$DEPLOY_MODE" == "both" ]]; then
        _write_config "$CONFIG_DEST_DOCKER" "${OLLAMA_ENDPOINT_FOR_CONFIG}"
        ok "Docker config written: ${CONFIG_DEST_DOCKER}"
    fi
fi

# ── 4.5. docker-compose.yml generation ─────────────────────────────────────────
if [[ "$DEPLOY_MODE" == "docker" || "$DEPLOY_MODE" == "both" ]]; then
    hdr "4.5. Docker Compose"

    if [[ "$_RESET_MODE" == "true" && -f "${PUEO_DIR}/docker-compose.yml" ]]; then
        ok "Reset mode: docker-compose.yml already exists, keeping it"
    else

    mkdir -p "${PUEO_DIR}/config"

    # Resolve SSH key path for the volume mount
    _KEY_PATH="${HA_SSH_KEY:-$DEFAULT_SSH_KEY}"

    # Build the ANTHROPIC_API_KEY environment block
    if [[ "$LLM_PROVIDER" == "cloud" || "$LLM_PROVIDER" == "both" ]]; then
        _ANTHROPIC_ENV="      # ANTHROPIC_API_KEY is required for cloud/both LLM mode:
      # - ANTHROPIC_API_KEY=\${ANTHROPIC_API_KEY}"
    else
        _ANTHROPIC_ENV="      # ANTHROPIC_API_KEY is required only when LLM_PROVIDER=cloud or both.
      # Uncomment and set if you use cloud escalation:
      # - ANTHROPIC_API_KEY=\${ANTHROPIC_API_KEY}"
    fi

    cat > "${PUEO_DIR}/docker-compose.yml" <<EOF
services:
  pueo:
    build: .
    container_name: pueo-agent
    restart: unless-stopped
    network_mode: "host"
    volumes:
      - ./config:/config:ro
      - ${_KEY_PATH}:/root/.ssh/id_ed25519:ro
      - pueo-data:/data
      - pueo-state:/state
      - pueo-cache:/cache
      - pueo-logs:/logs
    environment:
      - TZ=${TZ:-America/New_York}
${_ANTHROPIC_ENV}

volumes:
  pueo-data:
  pueo-state:
  pueo-cache:
  pueo-logs:
EOF
    ok "docker-compose.yml written (SSH key mount: ${_KEY_PATH})"
    info "config.yaml is at ${CONFIG_DEST_DOCKER}"
    info "Start with: docker compose up -d"
    fi  # end reset-mode skip
fi

# ── 5. NetAlertX ──────────────────────────────────────────────────────────────────
hdr "5. NetAlertX"

if [[ "${NAX_SETUP_DESIRED:-false}" == "true" ]]; then
    ok "NetAlertX will be installed and configured automatically when Pueo starts."
    info "Approve the cards that appear on the dashboard to proceed through each setup step."
else
    info "NetAlertX setup is disabled."
    info "To enable: set 'netalertx.setup_desired: true' in config.yaml and restart Pueo."
fi

# ── 5.5. MCP server (optional) ───────────────────────────────────────────────────
hdr "5.5. MCP Server (optional)"

if [[ "$_RESET_MODE" != "true" ]]; then
    echo
    read -rp "  Enable Pueo MCP server (lets HA's AI assistants call Pueo tools)? [y/N]: " _mcp_ans
    if [[ "$_mcp_ans" =~ ^[Yy] ]]; then
        MCP_ENABLED=true
        read -rp "  MCP server port [8765]: " _mcp_port_ans
        MCP_PORT="${_mcp_port_ans:-8765}"
        echo -n "  MCP auth token (blank = no auth on trusted LAN): "
        read -rs MCP_TOKEN
        echo
        ok "MCP server enabled on port $MCP_PORT."
        echo
        info "Add the following to HA's configuration.yaml:"
        echo "    mcp:"
        echo "      servers:"
        echo "        - name: \"Pueo\""
        echo "          url: \"http://<this-machine>:${MCP_PORT}/sse\""
        [[ -n "$MCP_TOKEN" ]] && echo "            token: \"<your MCP_TOKEN>\""
    else
        info "MCP server disabled. Enable later: set 'mcp.enabled: true' in config.yaml."
    fi
fi

# ── 5.6. HA Sidebar (optional) ───────────────────────────────────────────────────
hdr "5.6. HA Sidebar (optional)"

if [[ "$_RESET_MODE" != "true" ]]; then
    echo
    read -rp "  Add Pueo to the Home Assistant sidebar? (edits configuration.yaml + restarts HA Core) [y/N]: " _sidebar_ans
    if [[ "$_sidebar_ans" =~ ^[Yy] ]]; then
        _LOCAL_HOSTNAME=$(scutil --get LocalHostName 2>/dev/null | tr '[:upper:]' '[:lower:]')
        if [[ -n "$_LOCAL_HOSTNAME" ]]; then
            _PUEO_HOST="${_LOCAL_HOSTNAME}.local"
        else
            _PUEO_HOST=$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}' || echo "127.0.0.1")
        fi
        ask "Pueo URL as seen from HA" "http://${_PUEO_HOST}:${DASHBOARD_PORT}" PUEO_SIDEBAR_URL
        info "(If HA uses HTTPS, the iframe will be blocked by mixed-content rules. Use HTTP on your LAN to avoid this.)"
        echo
        if [[ "$DEPLOY_MODE" == "docker" ]]; then
            info "Docker mode — run the following after 'docker compose up -d' to install the sidebar:"
            echo "    docker exec pueo-agent python main.py --config /config/config.yaml --mode ha-sidebar --url \"$PUEO_SIDEBAR_URL\""
        else
            ok "Installing HA sidebar (this may restart HA Core)…"
            .venv/bin/python main.py --config "$PRIMARY_CONFIG" --mode ha-sidebar --url "$PUEO_SIDEBAR_URL" \
                || warn "Sidebar install failed — run it manually: python main.py --mode ha-sidebar --url \"$PUEO_SIDEBAR_URL\""
        fi
    else
        info "Skipping sidebar install. Run later: python main.py --mode ha-sidebar"
    fi
fi

# ── 6. launchd service ───────────────────────────────────────────────────────────
hdr "6. launchd Service"

if [[ "$DEPLOY_MODE" == "docker" ]]; then
    info "Docker mode — skipping launchd service install."
    info "Restart policy is handled by Docker (restart: unless-stopped)."
else
    PLIST_LABEL="com.pueo.agent"
    PLIST_TARGET="$HOME/Library/LaunchAgents/${PLIST_LABEL}.plist"

    if launchctl list "$PLIST_LABEL" &>/dev/null 2>&1; then
        ok "Pueo launchd service is already installed and loaded"
    else
        if [[ "$_RESET_MODE" == "true" && "$_RESET_SVC_INSTALLED" == "true" ]]; then
            info "Reset mode: reinstalling launchd service (was installed before reset)"
            install_svc="Y"
        else
            echo
            read -rp "  Install Pueo as a launchd service (auto-start at login)? [Y/n]: " install_svc
        fi
        if [[ "${install_svc:-Y}" =~ ^[Yy] ]]; then
            PYTHON_PATH="${PUEO_DIR}/.venv/bin/python"
            mkdir -p "$PUEO_LOG_DIR"
            sed -e "s|{{ PUEO_DIR }}|${PUEO_DIR}|g" \
                -e "s|{{ PYTHON_PATH }}|${PYTHON_PATH}|g" \
                -e "s|{{ PUEO_CONFIG_DIR }}|${PUEO_CONFIG_DIR}|g" \
                -e "s|{{ PUEO_DATA_DIR }}|${PUEO_DATA_DIR}|g" \
                -e "s|{{ PUEO_STATE_DIR }}|${PUEO_STATE_DIR}|g" \
                -e "s|{{ PUEO_CACHE_DIR }}|${PUEO_CACHE_DIR}|g" \
                -e "s|{{ PUEO_LOG_DIR }}|${PUEO_LOG_DIR}|g" \
                deploy/pueo.launchd.plist.template > "$PLIST_TARGET"
            launchctl load -w "$PLIST_TARGET"
            ok "Pueo service installed and started: ${PLIST_LABEL}"
            info "Pueo will start automatically at login and restart on crash."
            info "Dashboard → http://127.0.0.1:8080"
        else
            info "Skipped — start manually: pueo"
        fi
    fi
fi

# ── 7. RAG Knowledge-Base Refresh ────────────────────────────────────────────────
hdr "7. RAG Knowledge-Base Refresh"

info "RAG refresh is managed by the Pueo supervisor (runs weekly, bootstraps on first start)."
info "To trigger a manual refresh: pueo --mode rag-refresh"
if [[ "$DEPLOY_MODE" == "docker" ]]; then
    info "  or: docker exec pueo-agent python main.py --mode rag-refresh"
fi

# ── 8. pueo command ──────────────────────────────────────────────────────────────
hdr "8. pueo Command"

if [[ "$DEPLOY_MODE" == "docker" ]]; then
    info "Docker mode — skipping pueo symlink install."
else
    PUEO_BIN="$SCRIPT_DIR/bin/pueo"
    PUEO_LINK="/usr/local/bin/pueo"

    chmod +x "$PUEO_BIN"
    if ln -sf "$PUEO_BIN" "$PUEO_LINK" 2>/dev/null; then
        ok "pueo command installed at $PUEO_LINK"
    else
        warn "Could not write to /usr/local/bin (try: sudo ln -sf \"$PUEO_BIN\" $PUEO_LINK)"
        info "Or add $SCRIPT_DIR/bin to your PATH manually"
    fi
fi

# ── Done ─────────────────────────────────────────────────────────────────────────
echo
echo -e "${GREEN}${BOLD}✔  Pueo is ready.${NC}"
echo

if [[ "$DEPLOY_MODE" == "macos" || "$DEPLOY_MODE" == "both" ]]; then
    echo "  ── macOS ──────────────────────────────────────────────────────"
    echo "  Start Pueo           : pueo"
    echo "  Live log             : tail -f ${PUEO_LOG_DIR}/pueo.log"
    echo "  Dashboard            : http://127.0.0.1:8080"
    echo
    echo "  Other modes:"
    echo "    pueo --mode monitor"
    echo "    pueo --mode diagnose"
    echo "    pueo --mode dashboard"
    echo
    echo "  NetAlertX install    : pueo --mode netalertx-setup"
    echo "  NetAlertX diagnose   : pueo --mode netalertx-diagnose"
    echo
fi
if [[ "$DEPLOY_MODE" == "docker" || "$DEPLOY_MODE" == "both" ]]; then
    echo "  ── Docker ─────────────────────────────────────────────────────"
    echo "  Start Pueo           : docker compose up -d"
    echo "  Live log             : docker compose logs -f pueo"
    echo "  Dashboard            : http://127.0.0.1:8080"
    echo
    echo "  One-shot modes:"
    echo "    docker exec pueo-agent python main.py --mode diagnose"
    echo "    docker exec pueo-agent python main.py --mode rag-refresh"
    echo "    docker exec pueo-agent python main.py --mode update-check"
    echo
fi
