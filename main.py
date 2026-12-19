#!/usr/bin/env python3
"""
Pueo entry point. Reads config.yaml and dispatches to the chosen agent mode.
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

import paths as _paths

_DEFAULT_CONFIG = _paths.get_dirs().config_dir / "config.yaml"

# macOS defaults to a 256 soft FD limit, which Pueo's baseline (ChromaDB, SSH
# streams, websockets, SSE clients) plus a burst can exhaust (#769).
_FD_TARGET = 4096
# Cap concurrent dashboard connections so browser tabs cannot exhaust FDs.
DASHBOARD_LIMIT_CONCURRENCY = 64

if TYPE_CHECKING:
    from interfaces import KnowledgeStoreClientProtocol


def _raise_fd_limit() -> tuple[int, int] | None:
    """Raise the soft RLIMIT_NOFILE to min(hard, _FD_TARGET).

    Returns (old_soft, new_soft) when the limit was changed, else None.
    Never raises — platforms that refuse simply keep their current limit.
    """
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = _FD_TARGET if hard == resource.RLIM_INFINITY else min(hard, _FD_TARGET)
        if soft != resource.RLIM_INFINITY and soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
            return soft, target
    except (ImportError, ValueError, OSError):  # nosec B110
        pass
    return None


def _write_pid_file() -> None:
    """Write our PID to the state-dir PID file.

    bin/pueo is the sole authority on PID file lifecycle — it writes the file
    on start and removes it on stop.  We update it here so that direct
    ``python main.py`` invocations also produce a readable PID file, but we
    do NOT register an atexit cleanup: deleting the file on Python exit can
    race with the process staying alive (e.g. daemon threads) and leave
    bin/pueo unable to find a running process.
    """
    pid_file = _paths.get_dirs().state_dir / "pueo.pid"
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(str(os.getpid()))
    except Exception:  # nosec B110
        pass


def _reembed_orphaned_runbooks(
    store: "KnowledgeStoreClientProtocol", db_path: str, log: "Any"
) -> int:
    """Upsert agent_strategies rows that were never embedded in ChromaDB.

    Runs at every RAG refresh so runbooks saved while the store was offline
    become retrievable in subsequent sessions. Uses upsert semantics so it
    is safe to run repeatedly — only updates entries already in ChromaDB,
    does not duplicate them.
    """
    import sqlite3

    try:
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT id, title, trigger_pattern, approach, runbook_state"
                " FROM agent_strategies"
                " WHERE runbook_state != 'seed'"
            ).fetchall()
    except Exception as exc:
        log.warning("reembed_runbooks_db_read_failed", error=str(exc))
        return 0

    n = 0
    for row_id, title, trigger_pattern, approach, runbook_state in rows:
        text = (
            f"# {title}\n\n"
            f"Trigger: {trigger_pattern or ''}\n\n"
            f"Type: {runbook_state or 'candidate'}\n\n"
            f"{approach or ''}"
        )
        meta = {
            "source": "agent_learned",
            "title": title or "",
            "trigger_pattern": trigger_pattern or "",
            "strategy_id": row_id,
            "runbook_type": runbook_state or "candidate",
        }
        try:
            store.upsert("strategies", [row_id], [text], [meta])
            n += 1
        except Exception as exc:
            log.warning("reembed_runbook_failed", strategy_id=row_id, error=str(exc))
    return n


def run_rag_refresh(
    store: "KnowledgeStoreClientProtocol",
    *,
    on_step: Optional[Callable[[str], None]] = None,
) -> None:
    """Scrape and embed all RAG knowledge sources into ChromaDB.

    Steps (in order):
      1. Fetch + embed HA Core release notes (breaking changes for configured versions)
      2. Fetch + embed HACS component changelogs (auto-discovered from HA instance)
      3. Fetch + embed HA integration docs for installed integrations
      3.2 Pre-populate HA source cache (manifest.json + __init__.py per domain)
      3.5 Fetch + embed HA concept pages
      3.7 Fetch + embed HA developer docs (architecture, entity model, config flows,
          Supervisor/WebSocket/REST API pages from developers.home-assistant.io)
      5. Seed strategies from prompt files + dynamic HA instance profile
      5.5 Home profile seed
      6. Re-embed orphaned candidate/gap runbooks
      7. Embed new repair episodes from SQLite into `repair_history`
      8. Fetch + embed HA best-practice skills (homeassistant-ai/skills reference files)
      9. Sync from federated pueo-kb (when PUEO_KB_REPO is configured)
    """
    import config
    from utils.ha.ha_environment import load_environment_profile
    from utils.knowledge.ha_blog_scraper import fetch_blog_release_notes
    from utils.knowledge.ha_docs_scraper import (
        discover_installed_integrations,
        embed_cached_integration_docs,
        fetch_integration_doc,
    )
    from utils.knowledge.ha_release_notes_scraper import (
        fetch_ha_release_notes,
        scrape_cached_release_notes,
    )
    from utils.knowledge.hacs_scraper import (
        discover_hacs_integrations,
        embed_cached_changelogs,
        fetch_hacs_changelog,
    )

    from utils.core.logging import get_logger
    from utils.core.timeline import write_timeline_event

    _log = get_logger("rag_refresh")

    def _cb(label: str) -> None:
        if on_step:
            try:
                on_step(label)
            except Exception:  # nosec B110 — progress callback is best-effort
                pass

    ha_url = f"http://{config.HA_HOST}:{config.HA_API_PORT}"
    ha_token = config.HA_API_TOKEN

    # Load the last-known HA version to tag chunks with version metadata
    _env_profile = load_environment_profile(config.DB_PATH)
    _ha_version = _env_profile.ha_version if _env_profile else ""

    write_timeline_event(
        "INFO", "rag_refresh", "RAG refresh started (manual/scheduled)"
    )

    # ── 1. HA release notes ──────────────────────────────────────────────────
    _cb("Fetching HA release notes")
    _log.info(
        "rag_refresh_step",
        step="fetch_release_notes",
        versions=config.RAG_HA_VERSIONS_TO_FETCH,
    )
    n_fetched_notes = fetch_ha_release_notes(
        config.HA_UPDATE_RELEASE_NOTES_CACHE_DIR, config.RAG_HA_VERSIONS_TO_FETCH
    )
    _log.info(
        "rag_refresh_step_done", step="fetch_release_notes", fetched=n_fetched_notes
    )

    _cb("Fetching blog entries")
    _log.info("rag_refresh_step", step="fetch_blog_stubs")
    n_blog = fetch_blog_release_notes(config.HA_UPDATE_RELEASE_NOTES_CACHE_DIR)
    _log.info("rag_refresh_step_done", step="fetch_blog_stubs", replaced=n_blog)

    _cb("Embedding release notes")
    _log.info("rag_refresh_step", step="embed_release_notes")
    ha_ids: set[str] = set()
    n_ha = scrape_cached_release_notes(
        config.HA_UPDATE_RELEASE_NOTES_CACHE_DIR, store, ha_ids
    )
    _log.info("rag_refresh_step_done", step="embed_release_notes", embedded=n_ha)
    if ha_ids:
        store.prune("ha_release_notes", ha_ids)

    # ── 2. HACS changelogs ───────────────────────────────────────────────────
    _cb("Discovering HACS components")
    _log.info("rag_refresh_step", step="discover_hacs")
    if ha_token:
        hacs_pairs = discover_hacs_integrations(ha_url, ha_token)
        slugs = [s for s, _, _, _ in hacs_pairs]
        _log.info(
            "rag_refresh_step_done",
            step="discover_hacs",
            count=len(hacs_pairs),
            integrations=slugs,
        )
        for slug, repo, _, _ in hacs_pairs:
            fetch_hacs_changelog(slug, repo, config.RAG_HACS_CACHE_DIR)
    else:
        _log.info(
            "rag_refresh_step_skipped", step="discover_hacs", reason="no_ha_token"
        )

    _cb("Embedding HACS changelogs")
    _log.info("rag_refresh_step", step="embed_hacs")
    hacs_ids: set[str] = set()
    n_hacs = embed_cached_changelogs(
        config.RAG_HACS_CACHE_DIR, store, hacs_ids, _ha_version
    )
    _log.info("rag_refresh_step_done", step="embed_hacs", embedded=n_hacs)
    if hacs_ids:
        store.prune("hacs_changelogs", hacs_ids)

    # ── 3. HA integration docs ───────────────────────────────────────────────
    _cb("Discovering HA integrations")
    _log.info("rag_refresh_step", step="discover_integrations")
    n_fetched_docs = n_cached_docs = n_missing_docs = 0
    if ha_token:
        domains = discover_installed_integrations(ha_url, ha_token)
        _log.info(
            "rag_refresh_step_done", step="discover_integrations", domains=len(domains)
        )
        for domain in domains:
            result = fetch_integration_doc(domain, config.RAG_HA_DOCS_CACHE_DIR)
            if result == 1:
                n_fetched_docs += 1
            elif result == 0:
                n_cached_docs += 1
            else:
                n_missing_docs += 1
        _log.info(
            "rag_refresh_integration_docs_fetched",
            fetched=n_fetched_docs,
            cached=n_cached_docs,
            missing=n_missing_docs,
        )
    else:
        _log.info(
            "rag_refresh_step_skipped",
            step="discover_integrations",
            reason="no_ha_token",
        )

    _cb("Embedding integration docs")
    _log.info("rag_refresh_step", step="embed_integration_docs")
    docs_ids: set[str] = set()
    n_docs = embed_cached_integration_docs(
        config.RAG_HA_DOCS_CACHE_DIR, store, docs_ids, _ha_version
    )
    _log.info("rag_refresh_step_done", step="embed_integration_docs", embedded=n_docs)
    if docs_ids:
        store.prune("ha_integration_docs", docs_ids)

    # ── 3.2. HA source cache pre-population ─────────────────────────────────
    if ha_token:
        from utils.knowledge.ha_source_cache import preload_domains

        _cb("Pre-populating HA source cache")
        _log.info("rag_refresh_step", step="preload_ha_source_cache")
        _source_domains = discover_installed_integrations(ha_url, ha_token)
        _ttl = config.RAG_REFRESH_INTERVAL_HOURS * 3600
        _src_fetched, _src_skipped = preload_domains(
            _source_domains, config.HA_SOURCE_CACHE_DIR, _ttl
        )
        _log.info(
            "rag_refresh_step_done",
            step="preload_ha_source_cache",
            fetched=_src_fetched,
            skipped=_src_skipped,
            domains=len(_source_domains),
        )
    else:
        _log.info(
            "rag_refresh_step_skipped",
            step="preload_ha_source_cache",
            reason="no_ha_token",
        )

    # ── 3.5. HA concept docs ────────────────────────────────────────────────
    from utils.knowledge.ha_concepts_scraper import (
        embed_cached_concept_docs,
        fetch_concept_docs,
    )

    _cb("Fetching HA concept docs")
    _log.info("rag_refresh_step", step="fetch_concept_docs")
    n_fetched_concepts = fetch_concept_docs(config.HA_CONCEPTS_CACHE_DIR)
    _log.info(
        "rag_refresh_step_done", step="fetch_concept_docs", fetched=n_fetched_concepts
    )

    _cb("Embedding HA concept docs")
    _log.info("rag_refresh_step", step="embed_concept_docs")
    concepts_ids: set[str] = set()
    n_concepts = embed_cached_concept_docs(
        config.HA_CONCEPTS_CACHE_DIR, store, concepts_ids, _ha_version
    )
    _log.info("rag_refresh_step_done", step="embed_concept_docs", embedded=n_concepts)
    if concepts_ids:
        store.prune("ha_concepts", concepts_ids)

    # ── 3.7. HA developer docs ───────────────────────────────────────────────
    from utils.knowledge.ha_developer_docs_scraper import (
        embed_cached_developer_docs,
        fetch_developer_docs,
    )

    _cb("Fetching HA developer docs")
    _log.info("rag_refresh_step", step="fetch_developer_docs")
    n_fetched_dev = fetch_developer_docs(config.HA_DEVELOPER_DOCS_CACHE_DIR)
    _log.info(
        "rag_refresh_step_done", step="fetch_developer_docs", fetched=n_fetched_dev
    )

    _cb("Embedding developer docs")
    _log.info("rag_refresh_step", step="embed_developer_docs")
    dev_ids: set[str] = set()
    n_developer_docs = embed_cached_developer_docs(
        config.HA_DEVELOPER_DOCS_CACHE_DIR, store, dev_ids, _ha_version
    )
    _log.info(
        "rag_refresh_step_done", step="embed_developer_docs", embedded=n_developer_docs
    )
    if dev_ids:
        store.prune("ha_developer_docs", dev_ids)

    # ── 5. Strategy seeding ──────────────────────────────────────────────────
    from utils.knowledge.strategy_seeder import seed_home_profile, seed_strategies

    _cb("Seeding strategy runbooks")
    _log.info("rag_refresh_step", step="seed_strategies")
    n_strategies = seed_strategies(store, db_path=config.DB_PATH)
    _log.info("rag_refresh_step_done", step="seed_strategies", seeded=n_strategies)

    # ── 5.5. Home profile seed ────────────────────────────────────────────────
    _cb("Seeding home profile")
    _log.info("rag_refresh_step", step="seed_home_profile")
    n_home_profile = seed_home_profile(store, _env_profile, db_path=config.DB_PATH)
    _log.info("rag_refresh_step_done", step="seed_home_profile", seeded=n_home_profile)

    # ── 5.6. Re-lint runbook entries ─────────────────────────────────────────
    from utils.knowledge.runbook_distiller import relint_runbook_entries

    _cb("Re-linting runbook entries")
    _log.info("rag_refresh_step", step="relint_entries")
    n_relinted = relint_runbook_entries(config.DB_PATH)
    _log.info("rag_refresh_step_done", step="relint_entries", retired=n_relinted)

    # ── 6. Re-embed orphaned SQLite runbooks ─────────────────────────────────
    _cb("Re-embedding orphaned runbooks")
    _log.info("rag_refresh_step", step="reembed_orphaned_runbooks")
    n_reembedded = _reembed_orphaned_runbooks(store, config.DB_PATH, _log)
    _log.info(
        "rag_refresh_step_done", step="reembed_orphaned_runbooks", embedded=n_reembedded
    )

    # ── 7. Repair episode embedding ──────────────────────────────────────────
    from utils.knowledge.repair_episode_embedder import embed_repair_episodes

    _cb("Embedding repair episodes")
    _log.info("rag_refresh_step", step="embed_repair_episodes")
    n_episodes = embed_repair_episodes(store, config.DB_PATH)
    _log.info(
        "rag_refresh_step_done", step="embed_repair_episodes", embedded=n_episodes
    )

    # ── 8. HA best-practices skills ─────────────────────────────────────────
    from utils.knowledge.ha_skills_scraper import (
        embed_cached_ha_skills,
        fetch_ha_skills,
        parse_deprecated_keys,
    )

    _cb("Fetching HA skills")
    _log.info("rag_refresh_step", step="fetch_ha_skills")
    skills_ids: set[str] = set()
    n_fetched_skills = fetch_ha_skills(config.HA_SKILLS_CACHE_DIR)
    _log.info("rag_refresh_step_done", step="fetch_ha_skills", fetched=n_fetched_skills)
    _cb("Embedding HA skills")
    _log.info("rag_refresh_step", step="embed_ha_skills")
    n_skills = embed_cached_ha_skills(
        config.HA_SKILLS_CACHE_DIR, store, collected_ids=skills_ids
    )
    store.prune("ha_best_practices", skills_ids)
    _log.info("rag_refresh_step_done", step="embed_ha_skills", embedded=n_skills)
    _cb("Parsing deprecated YAML keys")
    _log.info("rag_refresh_step", step="parse_deprecated_keys")
    n_deprecated = len(parse_deprecated_keys(config.HA_SKILLS_CACHE_DIR))
    _log.info("rag_refresh_step_done", step="parse_deprecated_keys", count=n_deprecated)

    # ── 9. 90-day decay — entries not reinforced recently rank lower ─────────
    from utils.knowledge.runbook_distiller import decay_runbook_entries

    _cb("Applying 90-day decay to runbook entries")
    _log.info("rag_refresh_step", step="decay_runbook_entries")
    n_decayed = decay_runbook_entries(config.DB_PATH)
    _log.info("rag_refresh_step_done", step="decay_runbook_entries", marked=n_decayed)

    # ── 10. pueo-kb sync ─────────────────────────────────────────────────────
    from utils.knowledge.strategy_seeder import (
        _RETIRED_SEED_PROMPTS as _retired_seeds,
        _SEED_PROMPTS as _seed_prompts,
    )

    # Retired seeds are included so pueo-kb copies of them are not ingested either.
    _local_seed_filenames: frozenset[str] = (
        frozenset(fn for fn, _, _ in _seed_prompts) | _retired_seeds
    )

    n_kb_sync = 0
    if config.PUEO_KB_REPO:
        from utils.knowledge.kb_ingester import KbIngestError, run_kb_sync

        _cb("Syncing pueo-kb")
        _log.info("rag_refresh_step", step="kb_sync")
        _integration_profile: list[str] = []
        if _env_profile and _env_profile.installed_integrations:
            _integration_profile = _env_profile.installed_integrations
        try:
            n_kb_sync = run_kb_sync(
                config.PUEO_KB_REPO,
                config.KB_SYNC_CACHE_DIR,
                store,
                _integration_profile,
                _local_seed_filenames,
                db_path=config.DB_PATH,
            )
            _log.info("rag_refresh_step_done", step="kb_sync", embedded=n_kb_sync)
        except KbIngestError as exc:
            _log.warning("kb_sync_failed", error=str(exc))
        except Exception as exc:  # nosec B110 — kb sync failure is non-fatal
            _log.warning("kb_sync_error", error=str(exc))
    else:
        _log.info("rag_refresh_step_skipped", step="kb_sync", reason="not_configured")

    # ── 10.5. Prune orphaned strategies ──────────────────────────────────────
    from utils.knowledge.kb_ingester import load_kb_manifest_ids
    from utils.knowledge.strategy_seeder import prune_strategies

    _cb("Pruning orphaned strategy runbooks")
    _log.info("rag_refresh_step", step="prune_strategies")
    _kb_manifest_ids = load_kb_manifest_ids(config.KB_SYNC_CACHE_DIR)
    n_pruned = prune_strategies(store, config.DB_PATH, _kb_manifest_ids)
    _log.info("rag_refresh_step_done", step="prune_strategies", pruned=n_pruned)

    from utils.knowledge.knowledge_store import COLLECTIONS

    total = (
        n_ha
        + n_hacs
        + n_docs
        + n_concepts
        + n_developer_docs
        + n_strategies
        + n_home_profile
        + n_reembedded
        + n_episodes
        + n_skills
        + n_kb_sync
    )
    _write_last_rag_refresh(config.DB_PATH, time.time())
    write_timeline_event(
        "INFO", "rag_refresh", "RAG refresh complete (manual/scheduled)"
    )
    _log.info(
        "rag_refresh_complete",
        total_embedded=total,
        collections=len(COLLECTIONS),
    )


def _load_registered_tools(executor: "Any", db_path: str) -> None:
    """Load approved dynamic tools from registered_tools DB into the shared executor."""
    import importlib.util
    import sqlite3

    from utils.core.logging import get_logger

    log = get_logger("main")
    try:
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT name, code FROM registered_tools").fetchall()
    except Exception as exc:
        log.error("registered_tools_load_failed", error=str(exc))
        return

    from paths import get_dirs

    user_tools_dir = get_dirs().state_dir / "tools"
    for tool_name, _code in rows:
        tool_file = user_tools_dir / f"{tool_name}.py"
        if not tool_file.exists():
            continue
        try:
            module_name = f"pueo_tools.{tool_name}"
            spec = importlib.util.spec_from_file_location(module_name, tool_file)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            import sys

            sys.modules[module_name] = mod
            spec.loader.exec_module(mod)  # type: ignore[union-attr]
            fn = getattr(mod, "tool_implementation", None) or getattr(
                mod, tool_name, None
            )
            if fn is not None:
                executor.register_dynamic_tool(tool_name, fn)
                log.info("dynamic_tool_loaded", tool=tool_name)
        except Exception as exc:
            log.warning("dynamic_tool_load_failed", tool=tool_name, error=str(exc))


_RAG_LAST_RUN_PREF_KEY = "rag_refresh:last_run_at"
# Hard-exit watchdog: if the event loop hasn't unwound within this many seconds
# after SIGTERM, os._exit(0) is called from a daemon thread.
_SHUTDOWN_GRACE_S: float = 10.0


def _read_last_rag_refresh(db_path: str) -> Optional[float]:
    """Return the epoch time of the last completed RAG refresh, or None."""
    import sqlite3

    try:
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key = ?",
                (_RAG_LAST_RUN_PREF_KEY,),
            ).fetchone()
            return float(row[0]) if row else None
    except Exception:  # nosec B110 — table may not exist yet / bad value
        return None


def _write_last_rag_refresh(db_path: str, ts: float) -> None:
    """Persist the completion time of a RAG refresh so restarts keep the schedule."""
    import sqlite3

    from utils.core.logging import get_logger

    try:
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO user_prefs (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_RAG_LAST_RUN_PREF_KEY, str(ts)),
            )
            conn.commit()
    except Exception as exc:  # nosec B110
        get_logger("main").warning("rag_last_run_write_failed", error=str(exc))


def _rag_first_sleep_seconds(
    last_run_at: Optional[float], interval_seconds: float, now: float
) -> float:
    """Seconds until the next scheduled refresh: the remaining interval, not a full one."""
    if last_run_at is None:
        return interval_seconds
    return max(0.0, min(interval_seconds, interval_seconds - (now - last_run_at)))


def _rag_startup_step(knowledge_store: Any, db_path: str) -> tuple[int, int]:
    """Cheap startup sync: seed changed seed prompts and embed new repair episodes.

    Lets newly merged seeds and freshly recorded episodes reach ChromaDB without
    waiting for the weekly full refresh. Returns (seeded, episodes_embedded).
    """
    from utils.knowledge.repair_episode_embedder import embed_repair_episodes
    from utils.knowledge.strategy_seeder import (
        normalize_legacy_signatures,
        seed_strategies,
    )

    normalize_legacy_signatures(db_path)
    seeded = seed_strategies(knowledge_store, db_path=db_path, only_changed=True)
    embedded = embed_repair_episodes(knowledge_store, db_path)
    return seeded, embedded


async def _rag_refresh_loop(knowledge_store: Any, interval_hours: int) -> None:
    """Periodically scrape and embed RAG content (release notes, HACS, HA docs).

    Runs immediately on startup when any bootstrap collection is empty so a fresh
    install populates ChromaDB without requiring a manual --mode rag-refresh invocation.
    Bootstrap collections are those run_rag_refresh always populates without a token
    (ha_release_notes, strategies). Token-gated collections (hacs_changelogs,
    ha_integration_docs) are excluded from the trigger — they may be legitimately empty
    and are covered by the weekly scheduled refresh.
    Subsequent runs fire every interval_hours (default 168 = weekly).
    """
    from utils.agent.supervisor import get_supervisor_instance, set_rag_refreshing
    from utils.core.logging import get_logger as _gl
    from utils.core.timeline import write_timeline_event

    _log = _gl("main")

    # Bootstrap collections run_rag_refresh always populates (no token needed).
    # Token-gated collections are added when the token is available — on a fresh
    # install with a configured token they should not stay empty across restarts.
    import config as _cfg

    _BOOTSTRAP_COLLECTIONS: list[str] = ["ha_release_notes", "strategies"]
    if _cfg.HA_API_TOKEN:
        _BOOTSTRAP_COLLECTIONS += ["hacs_changelogs", "ha_integration_docs"]
    empty_bootstrap = [
        c for c in _BOOTSTRAP_COLLECTIONS if knowledge_store.collection_count(c) == 0
    ]
    if empty_bootstrap:
        _log.info(
            "rag_refresh_start", reason="collections_empty", empty=empty_bootstrap
        )
        # run_rag_refresh writes its own "RAG refresh started" timeline row; no duplicate here.
        # Pause agent-spawning loops while KB is empty so they don't run with
        # an empty knowledge base. ha_log_monitor is NOT paused — we must not
        # miss critical errors during startup.
        _AGENT_LOOPS = (
            "update_check",
            "repair_poll",
            "notification_poll",
            "lovelace_poll",
        )
        _sv_pre = get_supervisor_instance()
        if _sv_pre is not None:
            for _lname in _AGENT_LOOPS:
                try:
                    _sv_pre.pause(_lname)
                except Exception:  # nosec B110 — loop may not be registered yet
                    pass
        try:
            set_rag_refreshing(True)
            from utils.agent.supervisor import publish_event as _publish_event_bs

            _ev_loop_bs = asyncio.get_running_loop()

            def _step_cb_bs(label: str) -> None:
                _ev_loop_bs.call_soon_threadsafe(
                    _publish_event_bs,
                    {
                        "event_type": "agent_step",
                        "activity": "rag_refresh",
                        "status": label,
                    },
                )

            await asyncio.to_thread(
                run_rag_refresh, knowledge_store, on_step=_step_cb_bs
            )
            _log.info("rag_refresh_done")
            write_timeline_event("INFO", "rag_refresh", "RAG refresh complete")
            _sv = get_supervisor_instance()
            if _sv:
                try:
                    _rag_total = knowledge_store.total_count()
                    _rag_outcome = f"Refreshed ({_rag_total} docs)"
                except Exception:  # nosec B110
                    _rag_outcome = "Refreshed"
                _sv.touch("rag_refresh", outcome=_rag_outcome)
        except Exception as exc:  # pragma: no cover  # nosec B110
            _log.warning("rag_refresh_failed", error=str(exc))
            write_timeline_event(
                "WARN", "rag_refresh", f"RAG refresh failed: {exc}"
            )  # pragma: no cover
        finally:
            set_rag_refreshing(False)
            if _sv_pre is not None and not _sv_pre.is_shutting_down():
                for _lname in _AGENT_LOOPS:
                    try:
                        _sv_pre.run_now(_lname)
                    except Exception:  # nosec B110
                        pass
                    await asyncio.sleep(5)

    else:
        try:
            _seeded, _embedded = await asyncio.to_thread(
                _rag_startup_step, knowledge_store, _cfg.DB_PATH
            )
            _log.info(
                "rag_startup_step_done", seeded=_seeded, episodes_embedded=_embedded
            )
        except Exception as exc:  # nosec B110 — startup sync is best-effort
            _log.warning("rag_startup_step_failed", error=str(exc))

    interval_seconds = interval_hours * 3600
    first_sleep = _rag_first_sleep_seconds(
        _read_last_rag_refresh(_cfg.DB_PATH), interval_seconds, time.time()
    )
    _next_hours = round(first_sleep / 3600, 1)
    _log.info("rag_refresh_loop_started", next_run_hours=_next_hours)
    write_timeline_event(
        "INFO",
        "rag_refresh",
        f"RAG refresh scheduled (next run in {_next_hours}h)",
    )

    sleep_seconds = first_sleep
    while True:
        from utils.agent.supervisor import supervised_sleep as _sup_sleep_rag

        await _sup_sleep_rag("rag_refresh", sleep_seconds)
        sleep_seconds = interval_seconds
        _log.info("rag_refresh_start", reason="scheduled")
        write_timeline_event(
            "INFO",
            "rag_refresh",
            "RAG refresh started (scheduled)",
            {"reason": "scheduled"},
        )
        try:
            set_rag_refreshing(True)
            from utils.agent.supervisor import publish_event as _publish_event_sched

            _ev_loop_sched = asyncio.get_running_loop()

            def _step_cb_sched(label: str) -> None:
                _ev_loop_sched.call_soon_threadsafe(
                    _publish_event_sched,
                    {
                        "event_type": "agent_step",
                        "activity": "rag_refresh",
                        "status": label,
                    },
                )

            await asyncio.to_thread(
                run_rag_refresh, knowledge_store, on_step=_step_cb_sched
            )
            _log.info("rag_refresh_done")
            write_timeline_event("INFO", "rag_refresh", "RAG refresh complete")
            _sv = get_supervisor_instance()
            if _sv:
                try:
                    _rag_total = knowledge_store.total_count()
                    _rag_outcome = f"Refreshed ({_rag_total} docs)"
                except Exception:  # nosec B110
                    _rag_outcome = "Refreshed"
                _sv.touch("rag_refresh", outcome=_rag_outcome)
        except Exception as exc:  # pragma: no cover  # nosec B110
            _log.warning("rag_refresh_failed", error=str(exc))
            write_timeline_event(
                "WARN", "rag_refresh", f"RAG refresh failed: {exc}"
            )  # pragma: no cover
        finally:
            set_rag_refreshing(False)


async def send_due_reminders(
    db_path: str,
    watch_dir: str,
    notifier: Any,
    reminder_days: int,
) -> int:
    """Send one reminder card per due Known Issue; returns the count sent.

    Uses a stable notification_id (ki_reminder:<card_key>) so the FileNotifier
    overwrites the same file each time instead of accumulating UUID-named cards.
    Old UUID-based reminders for the same key are closed the first time a stable
    reminder is sent for that key.
    """
    import sqlite3
    import time as _time
    from pathlib import Path as _Path

    from utils.hitl.hitl_tracker import (
        backfill_summary,
        check_reminders_due,
        close_known_issue_reminder,
        stable_nid,
        touch_reminder_sent,
    )

    def _fetch_due() -> list:
        with sqlite3.connect(db_path) as conn:
            return check_reminders_due(conn, reminder_days)

    def _touch_and_backfill(_key: str) -> None:
        with sqlite3.connect(db_path) as conn:
            backfill_summary(conn, _key, watch_dir)
            touch_reminder_sent(conn, _key)

    due = await asyncio.to_thread(_fetch_due)
    for issue in due:
        card_key = issue["card_key"]
        reminder_nid = stable_nid(f"ki_reminder:{card_key}")

        # Ensure summary is populated (backfill from original card JSON if needed).
        await asyncio.to_thread(_touch_and_backfill, card_key)

        # Re-fetch to get backfilled summary.
        def _get_summary(_key: str) -> str:
            with sqlite3.connect(db_path) as conn:
                row = conn.execute(
                    "SELECT summary FROM hitl_suppression WHERE card_key = ?", (_key,)
                ).fetchone()
            return (row[0] or "") if row else ""

        summary = await asyncio.to_thread(_get_summary, card_key)

        # Close any old UUID-based pending reminders for this key (one-time cleanup).
        _hitl_path = _Path(watch_dir)
        for _json_path in _hitl_path.glob("*.json"):
            _nid = _json_path.stem
            if _nid == reminder_nid:
                continue
            try:
                import json as _json

                _card = _json.loads(_json_path.read_text())
                _pl = _card.get("payload", {}) or {}
                if (
                    _pl.get("card_type") == "known_issue_reminder"
                    and _pl.get("card_key") == card_key
                ):
                    (_hitl_path / f"{_nid}.resolved").touch()
            except Exception:  # nosec B110
                pass

        suppressed_since = ""
        if issue.get("first_sent_at"):
            import datetime as _dt

            ts = float(issue["first_sent_at"])
            suppressed_since = _dt.datetime.fromtimestamp(
                ts, tz=_dt.timezone.utc
            ).strftime("%Y-%m-%d")
        last_action = issue.get("last_action") or "suppressed"
        rejection_count = issue.get("rejection_count", 0)

        body_parts = []
        if summary:
            body_parts.append(summary)
        body_parts.append(
            f"Suppressed since {suppressed_since} ({last_action}). "
            f"Rejected {rejection_count} time(s) before suppression."
        )
        body_parts.append(
            f"This issue has been suppressed for over {reminder_days} day(s). "
            "Use the buttons below to keep suppressing it, resolve it, or stop receiving reminders."
        )
        body = "\n\n".join(body_parts)

        original_card_nid = issue.get("card_nid") or ""
        payload: dict = {
            "card_type": "known_issue_reminder",
            "notification_id": reminder_nid,
            "card_key": card_key,
            "card_nid": original_card_nid,
            "summary": summary,
            "suppressed_at": issue.get("first_sent_at") or 0,
            "original_card_type": issue["card_type"],
            "description": issue["description"],
        }
        if issue.get("card_nid"):
            payload["episode_nid"] = issue["card_nid"]

        # Clear old resolved/approved/rejected sentinels so the reminder re-appears.
        for _suffix in (
            ".approved",
            ".rejected",
            ".deferred",
            ".resolved",
            ".in_progress",
        ):
            (_hitl_path / f"{reminder_nid}{_suffix}").unlink(missing_ok=True)

        await notifier.send(
            subject=f"Pueo: Known Issue reminder — {issue['description']}",
            body=body,
            payload=payload,
        )

    return len(due)


async def _known_issues_poll_loop(
    db_path: str, reminder_days: int, notifier: Any, watch_dir: str = ""
) -> None:
    """Hourly: fire one reminder card for each Known Issue older than reminder_days."""
    from utils.agent.supervisor import get_supervisor_instance
    from utils.core.logging import get_logger as _gl
    import config as _cfg

    _log = _gl("main")
    _watch = watch_dir or _cfg.NOTIFY_WATCH_DIR
    while True:
        from utils.agent.supervisor import supervised_sleep as _sup_sleep_ki

        await _sup_sleep_ki("known_issues_poll", 3600)
        try:
            sent = await send_due_reminders(db_path, _watch, notifier, reminder_days)
            due_len = sent
        except Exception as exc:
            _log.warning("known_issues_poll_failed", error=str(exc))
            due_len = 0
        _sv = get_supervisor_instance()
        if _sv:
            _ki_outcome = (
                "No reminders due" if not due_len else f"{due_len} reminder(s) sent"
            )
            _sv.touch("known_issues_poll", outcome=_ki_outcome)


async def _ollama_monitor_loop() -> None:
    """15-second poll of GET /api/ps to track which models are loaded in Ollama."""
    import config as _cfg
    from utils.llm.ollama_monitor import poll_ollama_ps
    from utils.agent.supervisor import (
        get_active_llm_calls,
        get_supervisor_instance,
        publish_event,
        update_ollama_status_cache,
    )

    while True:
        from utils.agent.supervisor import supervised_sleep as _sup_sleep_ol

        await _sup_sleep_ol("ollama_monitor", 15)
        models = await asyncio.to_thread(poll_ollama_ps, _cfg.OLLAMA_ENDPOINT)
        active_calls = get_active_llm_calls()
        status = {
            "models": [
                {
                    "name": m.name,
                    "size_bytes": m.size_bytes,
                    "size_vram_bytes": m.size_vram_bytes,
                    "attribution": m.attribution,
                }
                for m in models
            ],
            "active_calls": active_calls,
            "unavailable": False,
        }
        update_ollama_status_cache(status)
        publish_event({"type": "ollama_status", "data": status})
        _sv = get_supervisor_instance()
        if _sv:
            loaded = len(models)
            _sv.touch(
                "ollama_monitor",
                outcome=f"{loaded} model(s) loaded" if loaded else "idle",
            )


def _is_ai_agent_ha_automation_event(ev: dict) -> bool:
    """Return True when *ev* is an event from an ai_agent_ha-managed automation.

    Matches both ``automation_triggered`` (entity_id in the event root) and
    ``state_changed`` for ``automation.ai_agent_auto_*`` entities.  Used to wake
    ``lovelace_poll`` for a post-change validation investigation.
    """
    etype = ev.get("event_type", "")
    if etype == "automation_triggered":
        entity_id: str = ev.get("entity_id", "") or (ev.get("data") or {}).get(
            "entity_id", ""
        )
        return entity_id.startswith("automation.ai_agent_auto_")
    if etype == "state_changed":
        entity_id = ev.get("entity_id", "") or (ev.get("data") or {}).get(
            "entity_id", ""
        )
        return entity_id.startswith("automation.ai_agent_auto_")
    return False


def _is_update_wake_worthy(ev: dict) -> bool:
    """Return True only when a ``state_changed`` event for an ``update.*`` entity
    represents a meaningful change that warrants waking the update_check loop.

    Attribute-only mutations (``in_progress``, ``update_percentage``, …) that happen
    every few seconds during an install are *not* wake-worthy — they generate a wake
    storm that duplicates "Update available" timeline entries and queues redundant
    analysis runs.

    An event is wake-worthy when:
    - the entity state value itself changed (e.g. "on" → "off"), OR
    - ``attributes.latest_version`` changed (a new version became available), OR
    - ``old_state`` is absent (first time we see the entity, treat as worthy).
    """
    data = ev.get("data", {})
    old = data.get("old_state") or {}
    new = data.get("new_state") or {}

    # No old state: entity is new or just loaded — treat as worthy.
    if not old:
        return True

    old_state_val = old.get("state", "")
    new_state_val = new.get("state", "")
    if old_state_val != new_state_val:
        return True

    old_latest = (old.get("attributes") or {}).get("latest_version", "")
    new_latest = (new.get("attributes") or {}).get("latest_version", "")
    if old_latest != new_latest:
        return True

    return False


_CATCHUP_WAKE_TARGETS = ("notification_poll", "repair_poll", "update_check")


def _catchup_wake_targets(
    prev_sessions: int,
    cur_sessions: int,
    slept_s: float,
) -> list[str]:
    """Return the poll-loop names that need a catch-up wake.

    Two independent triggers:
    - Host wake after sleep: ``slept_s >= HOST_SLEEP_THRESHOLD_SECONDS``
    - Subscriber reconnect: ``cur_sessions > prev_sessions > 0``
      (first connect is not a reconnect; increments handled in S2 when
      session_count() is wired to the real subscriber).

    Returns an empty list when nothing happened.  The returned set is the
    same for both triggers — all three time-sensitive poll loops need a nudge.
    """
    from utils.system.sleep_guard import HOST_SLEEP_THRESHOLD_SECONDS

    if slept_s >= HOST_SLEEP_THRESHOLD_SECONDS:
        return list(_CATCHUP_WAKE_TARGETS)
    if cur_sessions > prev_sessions > 0:
        return list(_CATCHUP_WAKE_TARGETS)
    return []


async def supervisor_main(config_path: Path) -> None:
    """Start all monitoring loops and the dashboard in a single supervised asyncio process."""
    _write_pid_file()
    import config as cfg
    from agents import ha_agent_advanced
    import uvicorn
    from utils.hitl.notify import get_notifier
    from utils.disk.resource import ResourcePoller
    from utils.ha.ssh_client import AsyncSSHClient
    from utils.agent.supervisor import (
        LoopSupervisor,
        event_bus,
        set_supervisor_instance,
    )
    from web.dashboard import app as dashboard_app

    ha_agent_advanced.init_local_database()

    # Start uvicorn immediately so the dashboard is reachable during the slow
    # startup work (hardware detection, update reconcile, initial profile build).
    # Signal handlers are registered here so SIGTERM is handled from the start.
    # _shutdown guards on supervisor/mcp being None during early startup.
    supervisor: LoopSupervisor | None = (
        None  # assigned below after all loops are registered
    )
    _mcp_server_obj = None  # assigned below when MCP is enabled
    loop = asyncio.get_running_loop()
    uvi_config = uvicorn.Config(
        dashboard_app,
        host="127.0.0.1",
        port=cfg.DASHBOARD_PORT,
        log_level="warning",
        limit_concurrency=DASHBOARD_LIMIT_CONCURRENCY,
    )
    server = uvicorn.Server(uvi_config)

    def _shutdown() -> None:
        from utils.core.logging import get_logger as _gl

        _gl("main").info("shutdown_requested", pid=os.getpid())
        # Mute uvicorn.error before cancellation so the expected CancelledErrors
        # from open SSE connections (listen_for_disconnect / lifespan) don't
        # flood the terminal.  They are normal shutdown noise, not real errors.
        logging.getLogger("uvicorn.error").setLevel(logging.CRITICAL)
        if supervisor is not None:
            supervisor.cancel_all()
        server.should_exit = True
        if _mcp_server_obj is not None:
            _mcp_server_obj.stop()
        from utils.system.sleep_guard import get_sleep_guard

        get_sleep_guard().stop()

        # Hard-exit watchdog: if the event loop doesn't unwind within
        # _SHUTDOWN_GRACE_S, flush log handlers and force-exit.  Runs on a
        # daemon thread so it fires even if the event loop is blocked.
        def _watchdog() -> None:
            from utils.core.logging import get_logger as _wl

            _wl("main").warning("shutdown_forced", grace_s=_SHUTDOWN_GRACE_S)
            for h in logging.root.handlers:
                try:
                    h.flush()
                except Exception:  # nosec B110
                    pass
            os._exit(0)  # noqa: SLF001  # hard exit — asyncio.run never sees this

        _t = threading.Timer(_SHUTDOWN_GRACE_S, _watchdog)
        _t.daemon = True
        _t.start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _shutdown)

    serve_task = asyncio.create_task(server.serve())

    # Keep reconcile_backup_inventory() inline — it is fast (one SSH call) and
    # the backup_sync loop depends on the inventory being populated at startup.
    # offload_pending_backups() runs on the first iteration of backup_sync instead.
    try:
        await ha_agent_advanced.reconcile_backup_inventory()
    except Exception as _e:  # nosec B110
        from utils.core.logging import get_logger as _gl

        _gl("main").warning("backup_startup_failed", error=str(_e))

    # Resolve any *.in_progress update cards left from a previous crashed run.
    try:
        from agents.ha_update_manager import reconcile_in_progress_updates
        from utils.hitl.notify import get_notifier as _get_notifier
        from utils.ha.ssh_client import AsyncSSHClient as _SSH

        _reconcile_ssh = _SSH(cfg.HA_HOST, cfg.HA_USER, cfg.SSH_KEY_PATH)
        _reconcile_notifier = _get_notifier(
            cfg.NOTIFIER, cfg.NOTIFY_URL, cfg.NOTIFY_WATCH_DIR
        )
        await reconcile_in_progress_updates(_reconcile_ssh, _reconcile_notifier)
    except Exception as _e:  # nosec B110
        from utils.core.logging import get_logger as _gl

        _gl("main").warning("update_reconcile_startup_failed", error=str(_e))

    # Detect local hardware and populate the model cache; optionally auto-select model
    try:
        from utils.disk.hardware import (
            detect_local_hardware,
            list_ollama_models,
            select_best_model,
        )
        import asyncio as _asyncio

        _profile = await _asyncio.to_thread(detect_local_hardware)
        _models = await _asyncio.to_thread(list_ollama_models)
        ha_agent_advanced.store_hardware_profile(
            chip=_profile.chip,
            arch=_profile.arch,
            ram_gb=_profile.ram_gb,
            cpu_cores=_profile.cpu_cores,
            detected_at=_profile.detected_at,
        )
        ha_agent_advanced.store_model_cache(
            [
                {
                    "name": m.name,
                    "size_gb": m.size_gb,
                    "has_tools": m.has_tools,
                    "context_length": m.context_length,
                    "last_seen_at": m.last_seen_at,
                }
                for m in _models
            ]
        )
        if cfg.OLLAMA_MODEL_AUTO:
            _best = await _asyncio.to_thread(select_best_model)
            if _best != cfg.OLLAMA_MODEL:
                from utils.core.logging import get_logger as _get_logger

                _get_logger("main").info(
                    "model_auto_switch",
                    previous=cfg.OLLAMA_MODEL,
                    selected=_best,
                )
                cfg.OLLAMA_MODEL = _best
    except Exception as exc:  # nosec B110 — hardware detection must not block startup
        from utils.core.logging import get_logger as _get_logger

        _get_logger("main").warning("model_auto_select_failed", error=str(exc))

    try:
        from utils.disk.hardware import run_think_probe as _run_think_probe

        await _run_think_probe(cfg.OLLAMA_MODEL, cfg.DB_PATH)
    except Exception as _exc:  # nosec B110 — probe must not block startup
        from utils.core.logging import get_logger as _get_logger

        _get_logger("main").warning("think_probe_startup_failed", error=str(_exc))

    # Deferred after auto-select so ha_log_monitor.py captures the final OLLAMA_MODEL.
    from agents.ha_log_monitor import (
        poll_for_notifications,
        poll_for_repairs,
        poll_for_updates,
        tail_remote_log_stream,
    )

    notifier = get_notifier(cfg.NOTIFIER, cfg.NOTIFY_URL, cfg.NOTIFY_WATCH_DIR)
    supervisor = LoopSupervisor(bus=event_bus)
    set_supervisor_instance(supervisor)
    _supervisor_start_time = __import__("time").monotonic()

    from utils.agent.work_queue import init_work_queue as _init_wq

    work_queue = _init_wq()

    # Build shared ToolExecutor and attach to supervisor so the chat loop and
    # dashboard code_proposal handler share the same dynamic-tools registry.
    from utils.agent.autonomy import AutonomyGate
    from utils.agent.tool_executor import ToolExecutor

    knowledge_store = None
    try:
        from utils.knowledge.knowledge_store import ChromaKnowledgeStore
        from utils.core.logging import get_logger as _get_logger

        _ks_log = _get_logger("main")
        chroma_path = Path(cfg.CHROMADB_PATH)
        knowledge_store = ChromaKnowledgeStore(
            str(chroma_path),
            cfg.RAG_EMBED_MODEL,
            cfg.OLLAMA_ENDPOINT,
            hybrid_weight=cfg.RAG_HYBRID_WEIGHT,
        )
        _ks_log.info("knowledge_store_ready", path=str(chroma_path))
    except Exception as exc:  # pragma: no cover
        import traceback as _tb

        _get_logger("main").error(
            "knowledge_store_init_failed",
            error=str(exc),
            traceback=_tb.format_exc(),
        )

    # Wire NAX clients at construction time so chat tools (INVESTIGATE_DEVICE,
    # RESTART_NETALERTX, etc.) receive the same clients as the automated pipeline.
    _nax_api = None
    _nax_ssh = None
    if cfg.NETALERTX_HOST:
        from netalertx.api_client import NetAlertXAPIClient

        _nax_api = NetAlertXAPIClient(
            f"http://{cfg.NETALERTX_HOST}:{cfg.NETALERTX_API_PORT}",
            cfg.NETALERTX_API_TOKEN,
        )
        _nax_ssh = AsyncSSHClient(
            cfg.NETALERTX_SSH_HOST, cfg.NETALERTX_SSH_USER, cfg.NETALERTX_SSH_KEY_PATH
        )

    _shared_executor = ToolExecutor(
        ha_ssh_client=AsyncSSHClient(cfg.HA_HOST, cfg.HA_USER, cfg.SSH_KEY_PATH),
        gate=AutonomyGate(cfg.AUTONOMY_LEVEL),
        notifier=notifier,
        db_path=cfg.DB_PATH,
        knowledge_store=knowledge_store,
        netalertx_api_client=_nax_api,
        nax_ssh_client=_nax_ssh,
        netalertx_container_name=cfg.NETALERTX_LOG_CONTAINER_NAME,
    )
    supervisor._tool_executor = _shared_executor
    _load_registered_tools(_shared_executor, cfg.DB_PATH)

    # Build the initial HA environment profile and register a periodic refresh loop.
    if cfg.HA_API_TOKEN:
        from utils.ha.ha_environment import (
            build_environment_profile,
            save_environment_profile,
        )
        from utils.ha.ha_rest_client import HARestClient as _HARestClient
        from utils.ha.ha_ws_client import HAWebSocketClient

        _profile_ssh = AsyncSSHClient(cfg.HA_HOST, cfg.HA_USER, cfg.SSH_KEY_PATH)
        _profile_ws = HAWebSocketClient(cfg.HA_HOST, cfg.HA_API_PORT, cfg.HA_API_TOKEN)
        _profile_rest = _HARestClient(cfg.HA_HOST, cfg.HA_API_PORT, cfg.HA_API_TOKEN)
        _shared_executor.set_ws_client(_profile_ws)
        _shared_executor.set_rest_client(_profile_rest)

        async def _notify_hacs_unloaded(p) -> None:
            """Send one-time cards for HACS integrations downloaded but not set up.

            Companions in COMPANION_DOMAINS get an actionable CARD_TYPE_COMPANION_SETUP
            card.  Other HACS domains get a CARD_TYPE_INTEGRATION_SETUP card with a
            "Help me set this up" button that launches a setup investigation.
            """
            from utils.ha.companion_setup import COMPANION_DOMAINS
            from utils.hitl.card_types import (
                CARD_TYPE_COMPANION_SETUP,
                CARD_TYPE_INTEGRATION_SETUP,
                hacs_unloaded_card_key,
            )
            from utils.hitl.hitl_tracker import (
                mark_card_resolved,
                mark_card_sent,
                should_send_card,
            )

            unloaded_set = set(p.hacs_unloaded_domains)
            disabled_set = set(getattr(p, "disabled_config_entry_domains", []))
            try:

                def _db_work() -> list[str]:
                    import sqlite3 as _sqlite3

                    to_send: list[str] = []
                    with _sqlite3.connect(cfg.DB_PATH) as conn:
                        rows = conn.execute(
                            "SELECT card_key FROM hitl_suppression"
                            " WHERE card_key LIKE 'hacs_unloaded:%'"
                        ).fetchall()
                        for (card_key,) in rows:
                            _d = card_key[len("hacs_unloaded:") :]
                            if _d and _d not in unloaded_set:
                                mark_card_resolved(conn, card_key)
                        for domain in sorted(unloaded_set):
                            if should_send_card(conn, hacs_unloaded_card_key(domain)):
                                to_send.append(domain)
                    return to_send

                to_send_domains = await asyncio.to_thread(_db_work)
                for domain in to_send_domains:
                    card_key = hacs_unloaded_card_key(domain)
                    is_companion = domain in COMPANION_DOMAINS

                    if is_companion:
                        # Fetch conversation agents for upgrade_advisor so the card
                        # can populate the agent dropdown.
                        conversation_agents: list[dict] = []
                        if domain == "upgrade_advisor":
                            try:
                                conversation_agents = (
                                    await _profile_ws.list_conversation_agents()
                                )
                            except Exception:  # nosec B110
                                pass
                        ct = CARD_TYPE_COMPANION_SETUP
                        body = (
                            f"The {domain} companion is downloaded via HACS but has no "
                            "config entry. Approve to install and configure it now — "
                            "Pueo will take a backup first."
                        )
                        extra_payload: dict = {
                            "conversation_agents": conversation_agents,
                        }
                    elif domain in disabled_set:
                        ct = CARD_TYPE_INTEGRATION_SETUP
                        body = (
                            f"The {domain} integration is downloaded via HACS and has a "
                            "disabled config entry — it isn't running. Click "
                            '"Help me set this up" to have Pueo research how to enable '
                            "it, or remove it in HACS."
                        )
                        extra_payload = {"informational": True}
                    else:
                        ct = CARD_TYPE_INTEGRATION_SETUP
                        body = (
                            f"The {domain} integration is downloaded via HACS but has "
                            "no config entry — it isn't running. Click "
                            '"Help me set this up" to have Pueo research and plan the '
                            "setup, or remove it in HACS."
                        )
                        extra_payload = {"informational": True}

                    await notifier.send(
                        subject=f"HACS integration downloaded but not set up: {domain}",
                        body=body,
                        payload={
                            "card_type": ct,
                            "suppression_key": card_key,
                            "fingerprint": domain,
                            "domain": domain,
                            **extra_payload,
                        },
                    )

                    def _mark_sent(k: str = card_key, _ct: str = ct) -> None:
                        import sqlite3 as _sqlite3

                        _domain = k.removeprefix("hacs_unloaded:")
                        with _sqlite3.connect(cfg.DB_PATH) as conn:
                            mark_card_sent(
                                conn,
                                k,
                                _ct,
                                f"HACS integration not loaded: {_domain}",
                            )

                    await asyncio.to_thread(_mark_sent)
            except Exception as exc:  # pragma: no cover  # nosec B110
                from utils.core.logging import get_logger as _gl

                _gl("main").warning("hacs_unloaded_notify_failed", exc=str(exc))

        async def _profile_refresh_loop() -> None:
            while True:
                _p = None
                try:
                    _p = await build_environment_profile(
                        ssh_client=_profile_ssh,
                        ws_client=_profile_ws,
                        ha_token=cfg.HA_API_TOKEN,
                        ha_url=f"http://{cfg.HA_HOST}:{cfg.HA_API_PORT}",
                        config_remote_path=cfg.CONFIG_REMOTE_PATH,
                    )
                    _shared_executor.set_ha_profile(_p)
                    save_environment_profile(_p, cfg.DB_PATH)
                    await _notify_hacs_unloaded(_p)
                except Exception as exc:  # pragma: no cover  # nosec B110
                    from utils.core.logging import get_logger as _gl

                    _gl("main").warning("ha_profile_refresh_failed", exc=str(exc))
                _prof_outcome = (
                    f"Core {_p.ha_version}"
                    if _p and _p.ha_version
                    else "Profile refreshed"
                )
                supervisor.touch("profile_refresh", outcome=_prof_outcome)
                from utils.agent.supervisor import supervised_sleep as _sup_sleep_pr

                await _sup_sleep_pr(
                    "profile_refresh", cfg.HA_PROFILE_REFRESH_HOURS * 3600
                )

        # Eagerly build the initial profile before poll loops start so agent
        # sessions (update_check, repair_poll, lovelace_poll) have integration
        # data available from the very first session after startup.
        try:
            _p_initial = await build_environment_profile(
                ssh_client=_profile_ssh,
                ws_client=_profile_ws,
                ha_token=cfg.HA_API_TOKEN,
                ha_url=f"http://{cfg.HA_HOST}:{cfg.HA_API_PORT}",
                config_remote_path=cfg.CONFIG_REMOTE_PATH,
            )
            _shared_executor.set_ha_profile(_p_initial)
            save_environment_profile(_p_initial, cfg.DB_PATH)
            await _notify_hacs_unloaded(_p_initial)
        except Exception as _exc:  # pragma: no cover  # nosec B110
            from utils.core.logging import get_logger as _gl

            _gl("main").warning("ha_profile_initial_build_failed", exc=str(_exc))

        supervisor.start(
            "profile_refresh",
            _profile_refresh_loop,
            interval_seconds=int(cfg.HA_PROFILE_REFRESH_HOURS * 3600),
        )

    # Periodic backup reconciliation and offload loop — keeps inventory in sync and
    # ensures new HA-side backups (including automatic daily ones) are pulled locally.
    async def _backup_reconcile_loop() -> None:
        from utils.core.logging import get_logger as _gl
        from utils.ha.ssh_client import AsyncSSHClient as _SSH

        _log = _gl("main")
        _first_iter = True
        while True:
            if _first_iter:
                _first_iter = False
                # First iteration: skip sleep and reconcile — reconcile_backup_inventory()
                # ran at startup.  Run the offload immediately in the background.
                ssh = _SSH(cfg.HA_HOST, cfg.HA_USER, cfg.SSH_KEY_PATH)
            else:
                from utils.agent.supervisor import supervised_sleep as _sup_sleep_bs

                await _sup_sleep_bs("backup_sync", 30 * 60)
                ssh = _SSH(cfg.HA_HOST, cfg.HA_USER, cfg.SSH_KEY_PATH)
                try:
                    await ha_agent_advanced.reconcile_backup_inventory(ssh_client=ssh)
                except Exception as e:  # pragma: no cover  # nosec B110
                    _log.warning("backup_reconcile_loop_failed", error=str(e))
            # Offload + retention enforcement issues SSH writes (ha backups remove).
            # Route through the work queue so it doesn't overlap with repair sessions
            # that call ha backup new (ADR 026).
            try:
                from utils.agent.work_queue import (
                    PRIORITY_LOW,
                    WorkItem,
                    get_work_queue_or_none,
                )

                _ssh_ref = ssh

                async def _backup_enforcement_coro() -> None:
                    try:
                        await ha_agent_advanced.offload_pending_backups(
                            ssh_client=_ssh_ref
                        )
                    except Exception as _be:  # nosec B110
                        _log.warning("backup_offload_loop_failed", error=str(_be))

                _wq_bs = get_work_queue_or_none()
                if _wq_bs is not None:
                    await _wq_bs.submit(
                        WorkItem(
                            priority=PRIORITY_LOW,
                            activity_type="backup_sync",
                            description="Periodic backup offload and retention enforcement",
                            dedup_key="backup_sync",
                            suppress_while_running=frozenset(),
                            coro_factory=_backup_enforcement_coro,
                        )
                    )
                else:
                    await ha_agent_advanced.offload_pending_backups(ssh_client=ssh)
            except Exception as e:  # pragma: no cover  # nosec B110
                _log.warning("backup_offload_loop_failed", error=str(e))
            try:
                from pathlib import Path as _Path
                from utils.disk.archiver import enforce_archive_retention as _ear

                _ear(
                    _Path(cfg.PUEO_ARCHIVE_DIR),
                    int(cfg.PUEO_ARCHIVE_MAX_GB * 1_000_000_000),
                )
            except Exception as e:  # pragma: no cover  # nosec B110
                _log.warning("archive_retention_loop_failed", error=str(e))
            import sqlite3 as _sqlite3

            try:

                def _count_backups() -> int:
                    with _sqlite3.connect(cfg.DB_PATH) as _bc:
                        return _bc.execute(
                            "SELECT COUNT(*) FROM backup_registry"
                            " WHERE deleted_from_ha_at IS NULL"
                        ).fetchone()[0]

                _bn = await asyncio.to_thread(_count_backups)
                _bs_outcome = f"In sync ({_bn} backup{'s' if _bn != 1 else ''})"
            except Exception:  # nosec B110
                _bs_outcome = "In sync"
            supervisor.touch("backup_sync", outcome=_bs_outcome)

            # Heartbeat — once per backup_sync cycle (~30 min) at INFO.
            _uptime_s = int(__import__("time").monotonic() - _supervisor_start_time)
            _log.info(
                "supervisor_loop_heartbeat",
                loop="backup_sync",
                status="running",
                uptime_s=_uptime_s,
            )

            # Episode rotation — remove HTML episode dirs older than retention policy.
            try:
                from utils.debug.episode_writer import rotate_old_episodes as _roe
                from paths import get_dirs as _gd

                await asyncio.to_thread(
                    _roe,
                    _gd().data_dir / "debug_episodes",
                    cfg.DEBUG_EPISODE_RETENTION_DAYS,
                )
            except Exception as _re:  # nosec B110
                _log.warning("episode_rotation_failed", error=str(_re))

            # Sweep sessions still pending after 48 h → unverified (payload dropped).
            # Sessions whose HITL card is still open are held for up to 14 days.
            # Unverified sessions are never distilled (ADR 044).
            try:
                from agents.ha_agent_advanced import (
                    sweep_stale_pending_usage as _spu,
                )

                await asyncio.to_thread(_spu)
            except Exception as _spe:  # nosec B110
                _log.warning("runbook_usage_sweep_failed", error=str(_spe))

            # Once a day: one card listing every open verification question (ADR 050).
            try:
                from utils.knowledge.session_verification import (
                    maybe_send_verification_digest as _msvd,
                )

                await _msvd(
                    notifier,
                    cfg.DB_PATH,
                    cfg.NOTIFY_WATCH_DIR,
                    cfg.VERIFICATION_DIGEST_HOUR,
                )
            except Exception as _vde:  # nosec B110
                _log.warning("verification_digest_failed", error=str(_vde))

    supervisor.start("backup_sync", _backup_reconcile_loop, interval_seconds=1800)

    # Ollama real-time model monitor (15-second poll of /api/ps)
    supervisor.start("ollama_monitor", _ollama_monitor_loop, interval_seconds=15)

    from utils.llm.llm_factory import make_llm_client

    # HA log monitor loops (SSH tail + AI triage) — streaming, no fixed interval.
    # One shared LLM client for triage; never one per log line (#769).
    _triage_llm_client = make_llm_client()
    supervisor.start(
        "ha_log_monitor",
        lambda: tail_remote_log_stream(
            source="core",
            notifier=notifier,
            llm_client=_triage_llm_client,
            knowledge_store=knowledge_store,
        ),
    )
    supervisor.start(
        "ha_log_monitor_supervisor",
        lambda: tail_remote_log_stream(
            source="supervisor",
            notifier=notifier,
            llm_client=_triage_llm_client,
            knowledge_store=knowledge_store,
        ),
    )

    # Resource polling loop — create a fresh poller on each supervisor restart.
    # Pass rest_client so the poller can call recorder.purge during disk-critical auto-recovery.
    _rest_client_for_poller = None
    if cfg.HA_API_TOKEN:
        from utils.ha.ha_rest_client import HARestClient

        _rest_client_for_poller = HARestClient(
            cfg.HA_HOST, cfg.HA_API_PORT, cfg.HA_API_TOKEN
        )

    supervisor.start(
        "resource_poll",
        lambda: ResourcePoller(
            ssh_client=AsyncSSHClient(cfg.HA_HOST, cfg.HA_USER, cfg.SSH_KEY_PATH),
            notifier=notifier,
            interval_seconds=cfg.RESOURCE_POLL_INTERVAL_SECONDS,
            disk_warn_gb=cfg.HA_DISK_WARN_GB,
            disk_critical_gb=cfg.HA_DISK_CRITICAL_GB,
            mem_warn_mb=cfg.HA_MEM_WARN_MB,
            rest_client=_rest_client_for_poller,
            llm_client=make_llm_client(),
            knowledge_store=knowledge_store,
            db_path=cfg.DB_PATH,
        ).run(),
        interval_seconds=cfg.RESOURCE_POLL_INTERVAL_SECONDS,
    )

    if knowledge_store is not None:
        supervisor.start(
            "rag_refresh",
            lambda: _rag_refresh_loop(knowledge_store, cfg.RAG_REFRESH_INTERVAL_HOURS),
            interval_seconds=int(cfg.RAG_REFRESH_INTERVAL_HOURS * 3600),
        )

    # Per-path disk usage polling loop
    from utils.disk.disk_usage import DiskUsagePoller

    supervisor.start(
        "disk_usage_poll",
        lambda: DiskUsagePoller(
            ssh_client=AsyncSSHClient(cfg.HA_HOST, cfg.HA_USER, cfg.SSH_KEY_PATH),
            interval_seconds=cfg.DISK_USAGE_POLL_INTERVAL_SECONDS,
        ).run(),
        interval_seconds=cfg.DISK_USAGE_POLL_INTERVAL_SECONDS,
    )

    # HA event subscriber — created before poll loops so it can reduce their poll rate.
    # The run_forever task is started after poll loops to preserve supervisor task order.
    _event_sub = None
    if cfg.HA_EVENT_SUBSCRIBE and cfg.HA_API_TOKEN:
        from utils.ha.ha_event_subscriber import HAEventSubscriber as _HAEventSubscriber

        _event_sub = _HAEventSubscriber(
            cfg.HA_HOST,
            cfg.HA_API_PORT,
            cfg.HA_API_TOKEN,
            buffer_size=cfg.HA_EVENT_BUFFER_SIZE,
        )
        _shared_executor.set_event_subscriber(_event_sub)

    # Update check loop (only if interval > 0 and token is configured)
    if cfg.HA_UPDATE_CHECK_INTERVAL_HOURS > 0 and cfg.HA_API_TOKEN:
        _esub_uc = _event_sub
        supervisor.start(
            "update_check",
            lambda: poll_for_updates(
                notifier=notifier,
                knowledge_store=knowledge_store,
                event_subscriber=_esub_uc,
            ),
            interval_seconds=int(cfg.HA_UPDATE_CHECK_INTERVAL_HOURS * 3600),
        )

    # Notification polling loop (only if interval > 0 and token is configured)
    if cfg.HA_NOTIFICATION_POLL_INTERVAL_MINUTES > 0 and cfg.HA_API_TOKEN:
        _esub_np = _event_sub
        supervisor.start(
            "notification_poll",
            lambda: poll_for_notifications(
                notifier=notifier,
                knowledge_store=knowledge_store,
                event_subscriber=_esub_np,
            ),
            interval_seconds=cfg.HA_NOTIFICATION_POLL_INTERVAL_MINUTES * 60,
        )

    # HA Repairs polling loop (only if interval > 0 and token is configured)
    if cfg.HA_REPAIR_POLL_INTERVAL_MINUTES > 0 and cfg.HA_API_TOKEN:
        _esub_rp = _event_sub
        supervisor.start(
            "repair_poll",
            lambda: poll_for_repairs(
                notifier=notifier,
                knowledge_store=knowledge_store,
                event_subscriber=_esub_rp,
            ),
            interval_seconds=cfg.HA_REPAIR_POLL_INTERVAL_MINUTES * 60,
        )

    # Lovelace dashboard entity health check (only if interval > 0 and token is configured)
    if cfg.HA_LOVELACE_CHECK_INTERVAL_MINUTES > 0 and cfg.HA_API_TOKEN:
        from agents.ha_lovelace_monitor import poll_for_dashboard_entity_issues

        supervisor.start(
            "lovelace_poll",
            lambda: poll_for_dashboard_entity_issues(
                notifier=notifier, knowledge_store=knowledge_store
            ),
            interval_seconds=cfg.HA_LOVELACE_CHECK_INTERVAL_MINUTES * 60,
        )

    # Device availability poll loop (only if enabled and token is configured)
    if cfg.DEVICE_AVAILABILITY_ENABLED and cfg.HA_API_TOKEN:
        from utils.ha.device_availability import poll_device_availability

        supervisor.start(
            "device_availability_poll",
            lambda: poll_device_availability(
                notifier=notifier,
                knowledge_store=knowledge_store,
                netalertx_api_client=_nax_api,
                ha_rest_client=_rest_client_for_poller,
            ),
            interval_seconds=60,
        )

    # HA event subscriber tasks — run_forever + wake dispatcher
    if _event_sub is not None:
        supervisor.start("ha_event_subscriber", _event_sub.run_forever)

        _esub_wd = _event_sub
        _sv_wd = supervisor
        _exec_wd = _shared_executor

        async def _ha_event_wake_dispatcher() -> None:
            """Watch the event ring buffer and wake poll loops on relevant HA events."""
            import time as _time
            from utils.core.logging import get_logger as _gl_wd

            _DEBOUNCE = 5.0
            _POLL = 1.0
            _last_wake: dict[str, float] = {}
            _last_checked = _time.time()
            _prev_wall = _time.time()
            _prev_mono = _time.monotonic()
            _prev_sessions = 0
            while True:
                await asyncio.sleep(_POLL)
                now = _time.time()
                now_mono = _time.monotonic()
                from utils.system.sleep_guard import (
                    host_sleep_seconds,
                    HOST_SLEEP_THRESHOLD_SECONDS,
                )

                _slept = host_sleep_seconds(_prev_wall, _prev_mono, now, now_mono)
                _prev_wall = now
                _prev_mono = now_mono
                _cur_sessions = _esub_wd.session_count()
                catchup = _catchup_wake_targets(_prev_sessions, _cur_sessions, _slept)
                if _cur_sessions > _prev_sessions > 0:
                    from utils.ha.device_availability import (
                        confirm_ha_restart,
                        record_ha_start,
                    )

                    if _slept >= HOST_SLEEP_THRESHOLD_SECONDS:
                        _gl_wd("main").info(
                            "ha_start_skipped",
                            reason="host_sleep",
                            slept_s=round(_slept, 1),
                        )
                    else:
                        _rest = getattr(_exec_wd, "_rest_client", None)
                        _confirmed = await confirm_ha_restart(_rest, cfg.DB_PATH, now)
                        if _confirmed:
                            await asyncio.to_thread(record_ha_start, cfg.DB_PATH, now)
                        else:
                            _gl_wd("main").info(
                                "ha_start_skipped",
                                reason="unconfirmed",
                            )
                _prev_sessions = _cur_sessions
                if catchup:
                    if _slept >= HOST_SLEEP_THRESHOLD_SECONDS:
                        _gl_wd("main").info(
                            "host_sleep_detected", slept_s=round(_slept, 1)
                        )
                        from utils.agent.supervisor import record_host_sleep

                        record_host_sleep(now)
                    else:
                        _gl_wd("main").info(
                            "ha_event_subscriber_reconnect_catchup",
                            session_count=_cur_sessions,
                        )
                    for _ct in catchup:
                        _last_wake[_ct] = now
                        try:
                            _sv_wd.wake(_ct)
                        except Exception:  # nosec B110
                            pass
                if not _esub_wd.is_connected():
                    continue
                all_events = _esub_wd.get_events(limit=100)
                new_events = [
                    e for e in all_events if e.get("time", 0) >= _last_checked
                ]
                _last_checked = now
                _profile_wd = _exec_wd.ha_profile
                _ai_installed = _profile_wd is not None and getattr(
                    _profile_wd, "ai_agent_ha_installed", False
                )
                for ev in new_events:
                    etype = ev.get("event_type", "")
                    target: str | None = None
                    if etype == "persistent_notification_event":
                        target = "notification_poll"
                    elif etype == "repairs_issue_registry_updated":
                        target = "repair_poll"
                    elif etype == "state_changed":
                        if ev.get("entity_id", "").startswith(
                            "update."
                        ) and _is_update_wake_worthy(ev):
                            target = "update_check"
                        elif _ai_installed and _is_ai_agent_ha_automation_event(ev):
                            target = "lovelace_poll"
                    elif etype == "automation_triggered":
                        if _ai_installed and _is_ai_agent_ha_automation_event(ev):
                            target = "lovelace_poll"
                    elif etype == "lovelace_updated" and _ai_installed:
                        target = "lovelace_poll"
                    if target is None:
                        continue
                    if now - _last_wake.get(target, 0.0) >= _DEBOUNCE:
                        _last_wake[target] = now
                        try:
                            _sv_wd.wake(target)
                        except Exception:  # nosec B110
                            pass

        supervisor.start("ha_event_wake_dispatch", _ha_event_wake_dispatcher)

    # Known Issues reminder loop — checks hourly for suppressed issues older than
    # KNOWN_ISSUE_REMINDER_DAYS and sends a one-shot reminder card for each.
    supervisor.start(
        "known_issues_poll",
        lambda: _known_issues_poll_loop(
            cfg.DB_PATH, cfg.KNOWN_ISSUE_REMINDER_DAYS, notifier, cfg.NOTIFY_WATCH_DIR
        ),
        interval_seconds=3600,
    )

    # NetAlertX log monitor — only when addon is actually running (>= ADDON_RUNNING state).
    # Skipping when NOT_INSTALLED prevents crash-loops while the install is blocked.
    _nax_log_states = {
        "ADDON_RUNNING",
        "NETALERTX_CONFIGURED",
        "HA_MQTT_INTEGRATION_VERIFIED",
        "HA_AUTOMATION_CREATED",
        "FULLY_OPERATIONAL",
        "OPERATIONAL_NO_API",
    }
    if cfg.NETALERTX_ENABLED:
        import netalertx.installer as _nax_installer_log

        if _nax_installer_log.get_install_state(cfg.DB_PATH) in _nax_log_states:
            from netalertx.log_monitor import tail_netalertx_log_stream

            supervisor.start(
                "netalertx",
                lambda: tail_netalertx_log_stream(notifier=notifier),
            )

    # NetAlertX REST event poll (enabled + host configured + addon fully operational).
    _nax_event_poll_states = {"FULLY_OPERATIONAL", "OPERATIONAL_NO_API"}
    if cfg.NETALERTX_ENABLED and _nax_api is not None:
        import netalertx.installer as _nax_installer_ep

        _nax_ep_state = _nax_installer_ep.get_install_state(cfg.DB_PATH)
        if _nax_ep_state in _nax_event_poll_states:
            from netalertx.event_poll import run_event_poll
            from netalertx.event_router import NetAlertXEventRouter

            _nax_router = NetAlertXEventRouter(
                notifier=notifier,
                gate=AutonomyGate(cfg.AUTONOMY_LEVEL),
                db_path=cfg.DB_PATH,
                api_client=_nax_api,
            )
            _nax_poll_interval = cfg.NETALERTX_EVENT_POLL_INTERVAL_MINUTES
            _nax_fail_threshold = cfg.NETALERTX_EVENT_POLL_FAILURE_THRESHOLD
            _nax_poll_slug = cfg.NETALERTX_ADDON_SLUG
            _nax_poll_ha_ssh = AsyncSSHClient(
                cfg.HA_HOST, cfg.HA_USER, cfg.SSH_KEY_PATH
            )
            _nax_poll_notifier = notifier
            _nax_poll_gate = AutonomyGate(cfg.AUTONOMY_LEVEL)
            _nax_poll_ks = knowledge_store
            supervisor.start(
                "netalertx_event_poll",
                lambda: run_event_poll(
                    _nax_api,
                    _nax_router,
                    cfg.DB_PATH,
                    _nax_poll_interval,
                    failure_threshold=_nax_fail_threshold,
                    notifier=_nax_poll_notifier,
                    ha_ssh_client=_nax_poll_ha_ssh,
                    gate=_nax_poll_gate,
                    knowledge_store=_nax_poll_ks,
                    slug=_nax_poll_slug,
                ),
            )

    # NetAlertX deferred setup: if the user requested setup and it isn't done yet,
    # run the installer as a supervised one-shot loop so approval cards reach the dashboard.
    # Route to the docker installer when deploy_target="docker"; HA installer otherwise.
    if cfg.NETALERTX_SETUP_DESIRED:
        import netalertx.installer as _nax_installer
        from utils.agent.autonomy import AutonomyGate

        _NETALERTX_DONE_STATES = {
            "FULLY_OPERATIONAL",
            "OPERATIONAL_NO_API",
            "DOCKER_MACOS_UNSUPPORTED",
        }
        if _nax_installer.get_install_state(cfg.DB_PATH) not in _NETALERTX_DONE_STATES:
            _nax_gate = AutonomyGate(cfg.AUTONOMY_LEVEL)
            if cfg.NETALERTX_DEPLOY_TARGET == "docker":
                import netalertx.docker_installer as _nax_docker_installer

                supervisor.start(
                    "netalertx_setup",
                    lambda: _nax_docker_installer.main(
                        gate=_nax_gate, notifier=notifier
                    ),
                )
            else:
                supervisor.start(
                    "netalertx_setup",
                    lambda: _nax_installer.main(gate=_nax_gate, notifier=notifier),
                )

    # NetAlertX token refresh on startup: when the install is FULLY_OPERATIONAL or
    # OPERATIONAL_NO_API but the api_token is empty, auto-read it from app.db once so
    # all tools that need it (get_network_presence, event_poll) work without a manual step.
    if (
        cfg.NETALERTX_ENABLED
        and cfg.NETALERTX_HOST
        and not cfg.NETALERTX_API_TOKEN
        and cfg.HA_HOST
    ):
        import netalertx.installer as _nax_installer_tok

        _NETALERTX_TOKEN_STATES = {"FULLY_OPERATIONAL", "OPERATIONAL_NO_API"}
        if _nax_installer_tok.get_install_state(cfg.DB_PATH) in _NETALERTX_TOKEN_STATES:
            from utils.ha.ssh_client import AsyncSSHClient as _ASHSSHClient

            _tok_ssh = _ASHSSHClient(cfg.HA_HOST, cfg.HA_USER, cfg.SSH_KEY_PATH)

            async def _netalertx_startup_token_refresh() -> None:
                from netalertx.installer import get_install_state as _gis
                from netalertx.token import persist_api_token, read_api_token
                from utils.core.logging import get_logger as _gl
                import config as _cfg_tok

                _log_tok = _gl("main")

                if getattr(_cfg_tok, "NETALERTX_API_TOKEN", ""):
                    return  # already set (e.g. from env)
                if _gis(_cfg_tok.DB_PATH) not in {
                    "FULLY_OPERATIONAL",
                    "OPERATIONAL_NO_API",
                }:
                    return
                from netalertx.installer import resolve_addon_slug
                from utils.ha.app_configs import resolve_app_config_root

                slug = resolve_addon_slug(_cfg_tok.DB_PATH)
                if not slug:
                    _log_tok.warning(
                        "netalertx_startup_token_skipped", reason="no_addon_slug"
                    )
                    return
                try:
                    _root = await resolve_app_config_root(_tok_ssh)
                    token = await read_api_token(_tok_ssh, slug, _root)
                    if token:
                        if persist_api_token(token):
                            import importlib

                            importlib.reload(_cfg_tok)
                            if _nax_api is not None:
                                _nax_api.set_token(token)
                            _log_tok.info("netalertx_startup_token_refreshed")
                            try:
                                from netalertx.token import (
                                    on_token_confirmed as _otc,
                                )

                                _otc(_cfg_tok.DB_PATH)
                            except Exception:  # nosec B110
                                pass
                            if _nax_api is not None and _nax_ssh is not None:
                                try:
                                    from netalertx.reconcile import (
                                        reconcile_existing_install as _reconcile_tok,
                                    )

                                    await _reconcile_tok(
                                        _nax_api,
                                        _nax_ssh,
                                        notifier,
                                        AutonomyGate(_cfg_tok.AUTONOMY_LEVEL),
                                        _cfg_tok.DB_PATH,
                                        resolve_addon_slug(_cfg_tok.DB_PATH),
                                    )
                                except Exception:  # nosec B110
                                    pass
                        else:
                            _log_tok.warning("netalertx_startup_token_persist_failed")
                except Exception as _exc:  # nosec B110
                    _log_tok.warning(
                        "netalertx_startup_token_refresh_failed", error=str(_exc)
                    )

            asyncio.ensure_future(_netalertx_startup_token_refresh())

    # Case (d): token already set at startup + install in a done state → clear stale cards
    # and run reconcile (subnet drift fix + name sync).
    if (
        cfg.NETALERTX_ENABLED
        and cfg.NETALERTX_HOST
        and cfg.NETALERTX_API_TOKEN
        and cfg.HA_HOST
    ):
        import netalertx.installer as _nax_installer_d

        _NETALERTX_DONE_STATES_D = {"FULLY_OPERATIONAL", "OPERATIONAL_NO_API"}
        if _nax_installer_d.get_install_state(cfg.DB_PATH) in _NETALERTX_DONE_STATES_D:
            try:
                from netalertx.token import on_token_confirmed as _otc_d

                _otc_d(cfg.DB_PATH)
            except Exception:  # nosec B110
                pass

            if _nax_api is not None and _nax_ssh is not None:
                from netalertx.reconcile import (
                    reconcile_existing_install as _reconcile_d,
                )

                _reconcile_d_api = _nax_api
                _reconcile_d_ssh = _nax_ssh
                _reconcile_d_notifier = notifier
                _reconcile_d_gate = AutonomyGate(cfg.AUTONOMY_LEVEL)
                _reconcile_d_db = cfg.DB_PATH
                import netalertx.installer as _nax_ins_d

                _reconcile_d_slug = _nax_ins_d.resolve_addon_slug(cfg.DB_PATH)

                async def _do_reconcile_d() -> None:
                    try:
                        await _reconcile_d(
                            _reconcile_d_api,
                            _reconcile_d_ssh,
                            _reconcile_d_notifier,
                            _reconcile_d_gate,
                            _reconcile_d_db,
                            _reconcile_d_slug,
                        )
                    except Exception:  # nosec B110
                        pass

                asyncio.ensure_future(_do_reconcile_d())

    # Start the serialized work queue (must be called inside the running event loop).
    work_queue.start()

    # Recovery sweep: re-enqueue distillation for sessions that were verified but
    # whose WorkItem was lost when Pueo last restarted.  Rows with verified_at set
    # and distill_payload_json still present have been confirmed but never distilled.
    if knowledge_store is not None:
        try:
            from agents.ha_agent_advanced import (
                get_pending_distillation_recoveries as _gpdr,
            )
            from utils.knowledge.runbook_distiller import (
                enqueue_distillation_after_verification as _edav_startup,
            )

            async def _recover_pending_distillations() -> None:
                _rows = await asyncio.to_thread(_gpdr)
                for _r_ep, _r_verif in _rows:
                    try:
                        await _edav_startup(
                            episode_id=_r_ep,
                            verification=_r_verif,
                            correction=None,
                            db_path=cfg.DB_PATH,
                            knowledge_store=knowledge_store,
                            model=cfg.OLLAMA_MODEL,
                            llm_client=None,
                        )
                    except Exception:  # nosec B110
                        pass

            asyncio.ensure_future(_recover_pending_distillations())
        except Exception:  # nosec B110
            pass

    # Start the MCP server if enabled (separate port, reachable from HA over LAN).
    if cfg.MCP_ENABLED:
        from utils.mcp.pueo_mcp_server import PueoMCPServer

        _mcp_server_obj = PueoMCPServer(executor=_shared_executor)
        supervisor.start("mcp_server", _mcp_server_obj.run)

    # Yield once so loop tasks started above can begin their first iteration
    # before we block on the serve task.  In production serve_task runs until
    # _shutdown() sets server.should_exit; this yield is a no-op.
    await asyncio.sleep(0)

    # Await the serve task started at the top of supervisor_main.
    # serve_task returns when _shutdown() sets server.should_exit = True.
    await serve_task

    # serve_task returned — cancel all loops on clean exit
    if supervisor is not None:
        supervisor.cancel_all()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pueo — Home Assistant guardian agent\n\nRun with no arguments to start in supervisor mode (all loops + dashboard).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "commands (bin/pueo only — handled before Python starts):\n"
            "  start [--config FILE]   start supervisor in background; logs to pueo.log (default when no command given)\n"
            "  stop                    stop the running supervisor\n"
            "  status                  show whether Pueo is running, PID, and log path\n"
            "\n"
            "modes:\n"
            "  supervisor          all loops + dashboard in one process (default; same as no arguments)\n"
            "  monitor             live SSH log tail with AI triage (single-loop daemon)\n"
            "  diagnose            one-shot config fetch and analysis\n"
            "  advanced            diagnose + SQLite memory + backup triggering\n"
            "  repair              full sandbox-test-then-atomic-swap repair cycle\n"
            "  netalertx-setup        install and configure NetAlertX on HA\n"
            "  netalertx-uninstall    remove NetAlertX from HA and reset install state\n"
            "  netalertx-docker-setup install NetAlertX FA on a separate Docker host\n"
            "  netalertx-docker-uninstall remove NetAlertX Docker container and reset state\n"
            "  netalertx-switch       move NetAlertX between HA and Docker (reads deploy_target)\n"
            "  netalertx           monitor NetAlertX logs continuously\n"
            "  netalertx-diagnose  one-shot NetAlertX health check and optional heal\n"
            "  backup-status       print backup inventory table (slug, size, age, HA, Pueo)\n"
            "  update-check        one-shot update availability check (requires api_token)\n"
            "  notifications       one-shot: triage HA persistent notifications and send approval cards\n"
            "  rag-refresh         embed cached HA release notes and HACS changelogs into ChromaDB\n"
            "  dashboard           web dashboard for approving/rejecting pending actions\n"
            "  install-service     install Pueo as a macOS launchd service (auto-start at login)\n"
            "  start-service       load and enable the launchd service\n"
            "  stop-service        unload the launchd service (suppresses KeepAlive restart)\n"
            "  restart-service     stop the service; launchd KeepAlive restarts it immediately\n"
            "  audit               self-diagnostics: gap report saved to audits/ (deprecated)\n"
            "  export-episodes     export anonymized repair episodes as YAML (use --since DATE)\n"
            "  ha-sidebar          add Pueo owl iconset + Webpage dashboard to HA sidebar\n"
            "  companion-setup     install and configure a HACS companion integration (Spook, upgrade_advisor)\n"
        ),
    )
    parser.add_argument(
        "--config",
        default=str(_DEFAULT_CONFIG),
        metavar="FILE",
        help=f"path to config.yaml (default: {_DEFAULT_CONFIG})",
    )
    parser.add_argument(
        "--mode",
        choices=[
            "supervisor",
            "monitor",
            "diagnose",
            "advanced",
            "repair",
            "netalertx-setup",
            "netalertx-uninstall",
            "netalertx-docker-setup",
            "netalertx-docker-uninstall",
            "netalertx-switch",
            "netalertx",
            "netalertx-diagnose",
            "backup-status",
            "update-check",
            "notifications",
            "rag-refresh",
            "dashboard",
            "install-service",
            "start-service",
            "stop-service",
            "restart-service",
            "audit",
            "export-episodes",
            "replay-episode",
            "ha-sidebar",
            "companion-setup",
            "relint-entries",
        ],
        default="supervisor",
        help="agent mode (default: supervisor)",
    )
    parser.add_argument(
        "--since",
        metavar="DATE",
        default=None,
        help="ISO date (YYYY-MM-DD) — export episodes on or after this date (export-episodes mode)",
    )
    parser.add_argument(
        "--episode-id",
        metavar="UUID",
        default=None,
        help="episode UUID to replay; find IDs in ~/Library/Application Support/Pueo/debug_episodes/ (folder suffix) or the dashboard Episodes tab",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        default=False,
        help="replay-episode: re-run with live LLM/tools and store a new episode instead of using the deterministic mock",
    )
    parser.add_argument(
        "--url",
        default=None,
        metavar="URL",
        help="ha-sidebar: Pueo dashboard URL as seen from HA (default: http://<LAN-IP>:<DASHBOARD_PORT>)",
    )
    parser.add_argument(
        "--companion",
        default=None,
        metavar="DOMAIN",
        help="companion-setup: integration domain to provision (spook or upgrade_advisor)",
    )
    parser.add_argument(
        "--agent-id",
        default=None,
        metavar="AGENT_ID",
        help="companion-setup: HA conversation agent id for upgrade_advisor",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="companion-setup: print planned steps without writing anything",
    )
    parser.add_argument(
        "--list-agents",
        action="store_true",
        default=False,
        help="companion-setup: list available HA conversation agents and exit",
    )
    args = parser.parse_args()

    config_path = Path(args.config).resolve()
    if not config_path.exists():
        sys.stderr.write(f"✘  Config file not found: {args.config}\n")
        sys.stderr.write("   Run ./setup.sh to create one.\n")
        sys.exit(1)

    # Must be set before importing agent modules so config.py picks up the right path
    os.environ["PUEO_CONFIG"] = str(config_path)

    from utils.core.logging import setup_logging

    setup_logging(
        console_text=(
            args.mode
            in (
                "netalertx-setup",
                "netalertx-uninstall",
                "netalertx-docker-setup",
                "netalertx-docker-uninstall",
                "netalertx-switch",
                "netalertx-diagnose",
                "ha-sidebar",
                "companion-setup",
            )
        )
    )

    _fd_change = _raise_fd_limit()
    if _fd_change is not None:
        from utils.core.logging import get_logger

        get_logger("main").info(
            "fd_limit_raised",
            old=_fd_change[0],
            new=_fd_change[1],
            pid=os.getpid(),
            ppid=os.getppid(),
        )

    if args.mode == "supervisor":
        import config as _cfg_sleep
        from utils.system.sleep_guard import apply_sleep_policy

        apply_sleep_policy(_cfg_sleep.PREVENT_IDLE_SLEEP)
        asyncio.run(supervisor_main(config_path))
    elif args.mode == "monitor":
        from agents import ha_log_monitor

        asyncio.run(ha_log_monitor.main())
    elif args.mode == "diagnose":
        from agents import ha_agent_core

        asyncio.run(ha_agent_core.main())
    elif args.mode == "advanced":
        from agents import ha_agent_advanced

        asyncio.run(ha_agent_advanced.main())
    elif args.mode == "repair":
        from agents import ha_agent_sandbox_engine

        asyncio.run(ha_agent_sandbox_engine.main())
    elif args.mode == "netalertx-setup":
        from agents import ha_agent_advanced
        import netalertx.installer

        ha_agent_advanced.init_local_database()
        asyncio.run(netalertx.installer.main())
    elif args.mode == "netalertx-uninstall":
        from agents import ha_agent_advanced
        import netalertx.uninstaller

        ha_agent_advanced.init_local_database()
        asyncio.run(netalertx.uninstaller.main())
    elif args.mode == "netalertx-docker-setup":
        from agents import ha_agent_advanced
        import netalertx.docker_installer

        ha_agent_advanced.init_local_database()
        asyncio.run(netalertx.docker_installer.main())
    elif args.mode == "netalertx-docker-uninstall":
        from agents import ha_agent_advanced
        import netalertx.docker_uninstaller

        ha_agent_advanced.init_local_database()
        asyncio.run(netalertx.docker_uninstaller.main())
    elif args.mode == "netalertx-switch":
        from agents import ha_agent_advanced
        import netalertx.switch

        ha_agent_advanced.init_local_database()
        asyncio.run(netalertx.switch.main())
    elif args.mode == "netalertx":
        from agents import ha_agent_advanced
        import netalertx.log_monitor

        ha_agent_advanced.init_local_database()
        asyncio.run(netalertx.log_monitor.main())
    elif args.mode == "netalertx-diagnose":
        from agents import ha_agent_advanced
        import netalertx.one_shot_diagnose

        ha_agent_advanced.init_local_database()
        asyncio.run(netalertx.one_shot_diagnose.run_diagnose())
    elif args.mode == "backup-status":
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        ha_agent_advanced.print_backup_status()
    elif args.mode == "update-check":
        from agents import ha_agent_advanced
        from agents import ha_update_manager

        ha_agent_advanced.init_local_database()
        asyncio.run(ha_update_manager.run_update_check())
    elif args.mode == "notifications":
        from agents import ha_agent_advanced
        from agents import ha_notification_manager

        ha_agent_advanced.init_local_database()
        asyncio.run(ha_notification_manager.run_notifications())
    elif args.mode == "rag-refresh":  # pragma: no cover
        import config
        from agents import ha_agent_advanced
        from utils.knowledge.knowledge_store import ChromaKnowledgeStore

        ha_agent_advanced.init_local_database()
        store = ChromaKnowledgeStore(
            config.CHROMADB_PATH,
            config.RAG_EMBED_MODEL,
            config.OLLAMA_ENDPOINT,
            hybrid_weight=config.RAG_HYBRID_WEIGHT,
        )
        run_rag_refresh(store)
    elif args.mode == "relint-entries":  # pragma: no cover
        import config
        from agents import ha_agent_advanced
        from utils.knowledge.runbook_distiller import relint_runbook_entries

        ha_agent_advanced.init_local_database()
        n = relint_runbook_entries(config.DB_PATH)
        print(f"Relint complete: {n} entries retired.")
    elif args.mode == "dashboard":
        from web.dashboard import run_dashboard

        run_dashboard()
    elif args.mode == "install-service":  # pragma: no cover
        from utils.system.service import install_service

        install_service(
            pueo_dir=str(config_path.parent),
            python_path=sys.executable,
        )
        print("Pueo service installed → com.pueo.agent")
        print(f"Dashboard → http://127.0.0.1:{os.environ.get('DASHBOARD_PORT', 8080)}")
    elif args.mode == "start-service":  # pragma: no cover
        from utils.system.service import start_service

        start_service()
        print("Pueo service started → com.pueo.agent")
    elif args.mode == "stop-service":  # pragma: no cover
        from utils.system.service import stop_service

        stop_service()
        print("Pueo service stopped.")
    elif args.mode == "restart-service":  # pragma: no cover
        from utils.system.service import restart_service

        restart_service()
        print("Pueo service restarting (launchd KeepAlive will restart it).")
    elif args.mode == "audit":
        import warnings

        _AUDIT_DEPRECATION = (
            "--mode audit is deprecated and will be removed in the next major release "
            "(0.2.0). Its checks are covered live by Overview (pending actions, "
            "resources, loops), the Disk tab and the Backups tab."
        )
        warnings.warn(_AUDIT_DEPRECATION, DeprecationWarning, stacklevel=1)
        print(f"WARNING: {_AUDIT_DEPRECATION}", file=sys.stderr)
        from agents import ha_agent_advanced
        from utils.system.audit import main_audit

        ha_agent_advanced.init_local_database()
        asyncio.run(main_audit())
    elif args.mode == "export-episodes":
        from agents import ha_agent_advanced
        from utils.repair.repair_episode import export_episodes_yaml, load_episodes

        ha_agent_advanced.init_local_database()
        since_ts: Optional[float] = None
        if args.since:
            from datetime import datetime

            try:
                since_ts = datetime.fromisoformat(args.since).timestamp()
            except ValueError:
                sys.stderr.write(f"✘  Invalid --since date: {args.since!r}\n")
                sys.stderr.write("   Expected ISO format, e.g. 2026-08-01\n")
                sys.exit(1)
        episodes = load_episodes(ha_agent_advanced.DB_PATH, since=since_ts)
        if not episodes:
            sys.stderr.write("No repair episodes found.\n")
            sys.exit(0)
        print(export_episodes_yaml(episodes), end="")
    elif args.mode == "replay-episode":
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        asyncio.run(_run_replay(args))
    elif args.mode == "ha-sidebar":
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        asyncio.run(_run_ha_sidebar(args))
    elif args.mode == "companion-setup":
        from agents import ha_agent_advanced

        ha_agent_advanced.init_local_database()
        asyncio.run(_run_companion_setup(args))


async def _run_replay(args: Any) -> None:
    """Deterministic or fresh replay of a recorded agent loop episode."""
    import sqlite3

    from paths import get_dirs
    from utils.replay.episode_replayer import EpisodeReplayer

    episode_id = args.episode_id
    if not episode_id:
        import sys

        sys.stderr.write("✘  --episode-id is required for replay-episode mode\n")
        sys.exit(1)

    from agents import ha_agent_advanced

    data_dir = get_dirs().data_dir
    replayer = EpisodeReplayer()

    # Resolve episode directory (search by ID when trigger is unknown).
    episode_dir = replayer.find_episode_dir_by_id(data_dir, episode_id)
    if episode_dir is None:
        # Fall back to querying DB for debug_log_path.
        try:
            with sqlite3.connect(ha_agent_advanced.DB_PATH) as conn:
                row = conn.execute(
                    "SELECT debug_log_path FROM repair_episodes WHERE id = ?",
                    (episode_id,),
                ).fetchone()
            if row and row[0]:
                import os

                episode_dir = Path(os.path.dirname(row[0]))
        except Exception:  # nosec B110
            pass

    if episode_dir is None or not episode_dir.exists():
        import sys

        sys.stderr.write(
            f"✘  No debug episode directory found for episode {episode_id}\n"
            "   Make sure the episode was captured with capture_llm=True "
            "and episode_data.json exists.\n"
        )
        sys.exit(1)

    if args.fresh:
        await _run_fresh_replay(episode_dir, replayer)
        return

    try:
        data = replayer.load_episode_data(episode_dir)
    except FileNotFoundError as exc:
        import sys

        sys.stderr.write(f"✘  {exc}\n")
        sys.exit(1)

    print(
        f"Replaying episode {episode_id} (trigger: {data.get('trigger')}, "
        f"model: {data.get('model')}) ..."
    )
    result = await replayer.run_deterministic(data)
    _print_replay_result(result)


async def _run_fresh_replay(episode_dir: Any, replayer: Any) -> None:
    """Re-run with live LLM/tools using stored initial_context."""
    import sys

    try:
        data = replayer.load_episode_data(episode_dir)
    except FileNotFoundError as exc:
        sys.stderr.write(f"✘  {exc}\n")
        sys.exit(1)

    initial_context = data.get("initial_context", "")
    if not initial_context:
        sys.stderr.write(
            "✘  No initial_context in episode data — cannot fresh-replay\n"
        )
        sys.exit(1)

    import config as _cfg

    from utils.agent.agent_loop import AgentLoop
    from utils.agent.tool_executor import ToolExecutor
    from utils.hitl.autonomy import AutonomyGate
    from utils.hitl.notify import FakeNotifier
    from utils.llm.llm_factory import make_llm_client
    from utils.replay.episode_replayer import _registry_for_trigger
    from utils.ssh.async_ssh_client import AsyncSSHClient

    trigger = data.get("trigger", "manual")
    registry = _registry_for_trigger(trigger)
    llm_client = make_llm_client()
    executor = ToolExecutor(
        ha_ssh_client=AsyncSSHClient(_cfg.HA_HOST, _cfg.HA_USER, _cfg.SSH_KEY_PATH),
        gate=AutonomyGate(_cfg.AUTONOMY_LEVEL),
        notifier=FakeNotifier(),
        db_path=_cfg.DB_PATH,
    )

    loop = AgentLoop(
        llm_client=llm_client,
        tool_executor=executor,
        tool_registry=registry,
        trigger=trigger,
        capture_llm=True,
    )
    result = await loop.run(initial_context)
    print(f"Fresh rerun outcome: {result.outcome} ({len(result.steps)} tool calls)")
    if result.debug_log_path:
        print(f"Debug episode: {result.debug_log_path}")


def _print_replay_result(result: Any) -> None:
    status = "✓ PASS" if result.matched else "✗ FAIL"
    print(f"\n{status}")
    print(f"  Original outcome : {result.original_outcome}")
    print(f"  Replay outcome   : {result.replay_outcome}")
    if not result.matched:
        if result.diverged_at_llm_call is not None:
            print(f"  Diverged at LLM call #{result.diverged_at_llm_call}")
        if result.diverged_at_tool_call is not None:
            print(f"  Diverged at tool call #{result.diverged_at_tool_call}")
        if result.error:
            print(f"  Error: {result.error}")


async def _run_ha_sidebar(args: Any) -> None:
    """One-shot: install Pueo owl iconset + Webpage dashboard into HA."""
    import config as _config

    from utils.ha.ha_sidebar import detect_pueo_url, install_ha_sidebar, probe_pueo_url
    from utils.ha.ssh_client import AsyncSSHClient
    from utils.hitl.notify import get_notifier

    url = args.url
    if url is None:
        url = detect_pueo_url(_config.DASHBOARD_PORT)
        print(f"Using dashboard URL: {url}  (pass --url to override)")

    if probe_pueo_url(url):
        print(f"✓  Pueo is reachable at {url}")
    else:
        print(f"⚠  Could not reach {url} — install will continue but verify afterwards")

    ssh = AsyncSSHClient(_config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH)
    notifier = get_notifier(
        _config.NOTIFIER, _config.NOTIFY_URL, _config.NOTIFY_WATCH_DIR
    )

    await install_ha_sidebar(ssh, url, notifier=notifier)


async def _run_companion_setup(args: Any) -> None:
    """One-shot: install and configure a HACS companion integration."""
    import config as _config
    import sys

    from utils.ha.companion_setup import COMPANION_DOMAINS, run_companion_setup
    from utils.ha.ha_ws_client import HAWebSocketClient
    from utils.ha.ha_rest_client import HARestClient
    from utils.ha.ssh_client import AsyncSSHClient
    from utils.hitl.notify import get_notifier

    ws = HAWebSocketClient(_config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN)

    if args.list_agents:
        agents = await ws.list_conversation_agents()
        if not agents:
            print(
                "No conversation agents found (excluding the built-in one).\n"
                "Install an LLM conversation integration first, e.g. the HA Ollama integration\n"
                "pointed at Pueo's Ollama endpoint."
            )
        else:
            print("Available conversation agents:")
            for a in agents:
                print(f"  {a.get('id')}  —  {a.get('name', '')}")
        return

    domain = args.companion
    if not domain:
        sys.stderr.write(
            "✘  --companion is required. Choose one of: "
            + ", ".join(sorted(COMPANION_DOMAINS))
            + "\n"
        )
        sys.exit(1)

    if domain not in COMPANION_DOMAINS:
        sys.stderr.write(
            f"✘  Unknown companion domain: {domain!r}. "
            f"Choose one of: {', '.join(sorted(COMPANION_DOMAINS))}\n"
        )
        sys.exit(1)

    rest = HARestClient(_config.HA_HOST, _config.HA_API_PORT, _config.HA_API_TOKEN)
    ssh = AsyncSSHClient(_config.HA_HOST, _config.HA_USER, _config.SSH_KEY_PATH)
    notifier = get_notifier(
        _config.NOTIFIER, _config.NOTIFY_URL, _config.NOTIFY_WATCH_DIR
    )

    result = await run_companion_setup(
        domain,
        choice=args.agent_id,
        rest=rest,
        ws=ws,
        ssh=ssh,
        dry_run=args.dry_run,
        notifier=notifier,
    )

    if result.error:
        sys.stderr.write(f"✘  {domain} setup failed: {result.error}\n")
        sys.exit(1)
    elif not args.dry_run:
        print(
            f"✓  {domain} provisioned successfully. Steps done: {[s.name for s in result.steps_done]}"
        )


if __name__ == "__main__":
    main()
